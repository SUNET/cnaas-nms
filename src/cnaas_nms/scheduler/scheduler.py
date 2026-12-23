import datetime
import threading
import traceback
from queue import Empty, SimpleQueue

from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_MISSED, JobExecutionEvent
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.jobstores.base import JobLookupError
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import Connection, Engine, create_engine, or_, text
from sqlalchemy.pool import NullPool

from cnaas_nms.app_settings import app_settings
from cnaas_nms.db.job import Job, JobStatus
from cnaas_nms.db.joblock import Joblock
from cnaas_nms.db.session import CONNECT_TIMEOUT, sqla_session
from cnaas_nms.scheduler.client import cancel_job, schedule_job
from cnaas_nms.tools.log import get_logger

logger = get_logger()
POLL_INTERVAL = 0.5
MISFIRE_GRACE_TIME = 5
SCHEDULER_LOCK_ID = 1129202003
DISCOVER_DEVICE = "cnaas_nms.devicehandler.init_device:discover_device"


class SingletonType(type):
    _instances = {}

    def __call__(cls, *args, **kwargs):
        if cls not in cls._instances:
            cls._instances[cls] = super().__call__(*args, **kwargs)
        return cls._instances[cls]


class Scheduler(metaclass=SingletonType):
    """Explicitly started worker; constructing this compatibility facade performs no I/O."""

    def __init__(self):
        self._scheduler: BackgroundScheduler | None = None
        self._thread: threading.Thread | None = None
        self._lock_engine: Engine | None = None
        self._lock_connection: Connection | None = None
        self._stop = threading.Event()
        self._failure: Exception | None = None
        self._submitted: set[int] = set()
        self._completed: SimpleQueue[JobExecutionEvent] = SimpleQueue()

    def get_scheduler(self):
        if self._scheduler is None:
            raise RuntimeError("The scheduler worker has not been started")
        return self._scheduler

    def add_onetime_job(self, func, when=None, scheduled_by="", **kwargs) -> int:
        return schedule_job(func, when=when, scheduled_by=scheduled_by, **kwargs)

    def remove_scheduled_job(self, job_id, abort_message="removed"):
        cancel_job(job_id, abort_message)

    def start(self):
        if self._scheduler is not None:
            return
        self._stop.clear()
        self._failure = None
        try:
            # A dedicated connection holds the session-level lock across transactions.
            self._lock_engine = create_engine(
                app_settings.POSTGRES_DSN,
                poolclass=NullPool,
                connect_args={"connect_timeout": CONNECT_TIMEOUT, "application_name": "cnaas-scheduler-lock"},
            )
            self._lock_connection = self._lock_engine.connect()
            acquired = self._lock_connection.execute(
                text("SELECT pg_try_advisory_lock(:lock_id)"), {"lock_id": SCHEDULER_LOCK_ID}
            ).scalar_one()
            self._lock_connection.commit()
            if not acquired:
                raise RuntimeError("Another CNaaS scheduler process is already running")

            with sqla_session() as session:
                Job.clear_jobs(session)
                Joblock.clear_locks(session)

            self._scheduler = BackgroundScheduler(
                executors={"default": ThreadPoolExecutor(10)},
                jobstores={
                    "default": SQLAlchemyJobStore(
                        url=app_settings.POSTGRES_DSN,
                        engine_options={
                            "pool_pre_ping": True,
                            "connect_args": {"connect_timeout": CONNECT_TIMEOUT},
                        },
                    )
                },
                timezone=datetime.UTC,
            )
            self._scheduler.add_listener(self._completed.put, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR | EVENT_JOB_MISSED)
            self._scheduler.start(paused=True)
            self._reconcile()
            self._submitted = {int(job.id) for job in self._scheduler.get_jobs()}
            self._thread = threading.Thread(target=self._poll_loop, name="scheduler-inbox")
            self._thread.start()
            self._scheduler.resume()
            logger.info("Standalone scheduler started")
        except Exception:
            self.shutdown()
            raise

    def request_shutdown(self):
        self._stop.set()

    def wait(self):
        self._stop.wait()
        if self._failure is not None:
            raise RuntimeError("Scheduler inbox worker failed") from self._failure

    def shutdown(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        try:
            if self._scheduler is not None and self._scheduler.running:
                self._scheduler.shutdown(wait=True)
        finally:
            self._scheduler = None
            if self._lock_connection is not None:
                # Closing a NullPool connection releases its PostgreSQL advisory lock.
                self._lock_connection.close()
                self._lock_connection = None
            if self._lock_engine is not None:
                self._lock_engine.dispose()
                self._lock_engine = None
            self._submitted.clear()
            self._completed = SimpleQueue()

    def _poll_loop(self):
        try:
            connection = self._lock_connection
            if connection is None:
                raise RuntimeError("Scheduler ownership connection has not been established")
            while not self._stop.is_set():
                # Losing this connection means ownership was lost: stop, do not reconnect.
                connection.execute(text("SELECT 1"))
                connection.commit()
                self._handle_completions()
                self._reconcile()
                self._dispatch_pending()
                self._stop.wait(POLL_INTERVAL)
        except Exception as exc:
            logger.exception("Scheduler inbox worker stopped unexpectedly")
            self._failure = exc
            self._stop.set()

    def _handle_completions(self):
        while True:
            try:
                event = self._completed.get_nowait()
            except Empty:
                return
            job_id = int(event.job_id)
            with sqla_session() as session:
                job = session.query(Job).filter(Job.id == job_id).with_for_update().one_or_none()
                if job is not None and job.status == JobStatus.SCHEDULED:
                    if event.code == EVENT_JOB_MISSED:
                        job.finish_abort("Scheduled job missed its five-second execution window")
                    elif event.code == EVENT_JOB_ERROR:
                        job.finish_exception(event.exception, event.traceback)
            self._submitted.discard(job_id)

    def _reconcile(self):
        scheduler = self.get_scheduler()
        scheduled = scheduler.get_jobs()
        if not scheduled:
            return
        with sqla_session() as session:
            states = dict(
                session.query(Job.id, Job.status).filter(Job.id.in_([int(job.id) for job in scheduled])).all()
            )
        for job in scheduled:
            job_id = int(job.id)
            if states.get(job_id) != JobStatus.SCHEDULED:
                try:
                    scheduler.remove_job(job.id)
                except JobLookupError:
                    logger.debug("Job %s was already submitted or removed", job.id)
                self._submitted.discard(job_id)

    def _dispatch_pending(self):
        scheduler = self.get_scheduler()
        with sqla_session() as session:
            jobs = (
                session.query(Job)
                .filter(
                    Job.status == JobStatus.SCHEDULED,
                    Job.callable_path.is_not(None),
                    ~Job.id.in_(self._submitted),
                )
                .order_by(Job.scheduled_time, Job.id)
                .with_for_update(skip_locked=True)
                .limit(100)
                .all()
            )
            for job in jobs:
                if not self._pre_schedule_checks(session, job):
                    continue
                arguments = dict(job.start_arguments)
                arguments["scheduled_by"] = job.scheduled_by
                try:
                    scheduler.add_job(
                        job.callable_path,
                        trigger="date",
                        run_date=job.scheduled_time,
                        id=str(job.id),
                        name=job.callable_path,
                        kwargs={"job_id": job.id, "scheduled_by": job.scheduled_by, "kwargs": arguments},
                        misfire_grace_time=MISFIRE_GRACE_TIME,
                    )
                except (LookupError, TypeError, ValueError) as exc:
                    logger.exception("Unable to schedule job %s", job.id)
                    job.finish_exception(exc, traceback.format_exc())
                else:
                    # Keep IDs until execution finishes, not merely until APScheduler removes its date trigger.
                    self._submitted.add(job.id)

    def _pre_schedule_checks(self, session, job) -> bool:
        if job.callable_path != DISCOVER_DEVICE:
            return True
        duplicate = (
            session.query(Job)
            .filter(
                Job.id != job.id,
                Job.function_name == "discover_device",
                Job.status.in_([JobStatus.SCHEDULED, JobStatus.RUNNING]),
                or_(Job.id < job.id, Job.status == JobStatus.RUNNING),
                Job.start_arguments["dhcp_ip"].astext == job.start_arguments["dhcp_ip"],
            )
            .first()
        )
        if duplicate is None:
            return True
        job.finish_abort(
            "There is already another scheduled or running job to discover {} {}, skipping".format(
                job.start_arguments["ztp_mac"], job.start_arguments["dhcp_ip"]
            )
        )
        return False
