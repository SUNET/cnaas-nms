import datetime
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest
from apscheduler.events import EVENT_JOB_SUBMITTED
from sqlalchemy import text

from cnaas_nms.db.job import Job, JobStatus
from cnaas_nms.db.session import sqla_execute, sqla_session
from cnaas_nms.scheduler import client
from cnaas_nms.scheduler.client import cancel_job, schedule_job
from cnaas_nms.scheduler.jobresult import DictJobResult
from cnaas_nms.scheduler.scheduler import DISCOVER_DEVICE
from cnaas_nms.scheduler.thread_data import thread_data
from cnaas_nms.scheduler.wrapper import job_wrapper

job_started = threading.Event()
job_release = threading.Event()


@job_wrapper
def job_testfunc_success(text="", job_id=None, scheduled_by=None):
    print(text)
    return DictJobResult(result={"status": "success"})


@job_wrapper
def job_testfunc_exception(text="", job_id=None, scheduled_by=None):
    print(text)
    raise Exception("testfunc_exception raised exception")


@job_wrapper
def job_testfunc_blocking(job_id=None, scheduled_by=None):
    job_started.set()
    if not job_release.wait(10):
        raise TimeoutError("Blocking test job was not released")
    return DictJobResult(result={"status": "success"})


def wait_for_status(job_ids, status, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with sqla_session() as session:
            states = [state for (state,) in session.query(Job.status).filter(Job.id.in_(job_ids)).all()]
        if len(states) == len(job_ids) and all(state == status for state in states):
            return
        time.sleep(0.05)
    pytest.fail(f"Jobs {job_ids} did not reach {status.name}: {states}")


@pytest.fixture
def submitted_job(monkeypatch):
    context = MagicMock()
    session = context.return_value.__enter__.return_value
    session.add.side_effect = lambda job: setattr(job, "id", 42)
    monkeypatch.setattr(client, "sqla_session", context)
    return session


@pytest.mark.parametrize("as_reference", [False, True])
def test_submission_only_persists_request(submitted_job, monkeypatch, as_reference):
    constructor = MagicMock()
    monkeypatch.setattr("cnaas_nms.scheduler.scheduler.BackgroundScheduler", constructor)
    arguments = {"text": "queued", "dry_run": True, "job_comment": "comment", "job_ticket_ref": "ticket"}
    target = f"{__name__}:job_testfunc_success" if as_reference else job_testfunc_success

    job_id = schedule_job(target, when=60, scheduled_by="reader", kwargs=arguments)

    assert job_id == 42
    job = submitted_job.add.call_args.args[0]
    assert job.status == JobStatus.SCHEDULED
    assert job.callable_path == f"{__name__}:job_testfunc_success"
    assert job.function_name == "job_testfunc_success (dry_run)"
    assert job.start_arguments == {"text": "queued", "dry_run": True}
    assert job.scheduled_by == "reader"
    assert job.comment == "comment"
    assert job.ticket_ref == "ticket"
    assert 58 < (job.scheduled_time - datetime.datetime.now(datetime.UTC).replace(tzinfo=None)).total_seconds() <= 60
    assert arguments["job_comment"] == "comment"
    constructor.assert_not_called()


def test_submission_rejects_unwrapped_target_without_writing(submitted_job):
    with pytest.raises(ValueError, match="@job_wrapper"):
        schedule_job(time.sleep, kwargs={})
    submitted_job.add.assert_not_called()


def test_submission_rejects_non_json_arguments_without_writing(submitted_job):
    with pytest.raises(TypeError):
        schedule_job(job_testfunc_success, kwargs={"text": object()})
    submitted_job.add.assert_not_called()


@pytest.mark.integration
def test_add_schedule(postgresql, scheduler):
    job1_id = scheduler.add_onetime_job(
        job_testfunc_success, when=1, scheduled_by="test_user", kwargs={"text": "success"}
    )
    job2_id = scheduler.add_onetime_job(
        job_testfunc_exception, when=1, scheduled_by="test_user", kwargs={"text": "exception"}
    )
    assert isinstance(job1_id, int)
    assert isinstance(job2_id, int)
    print(f"Test job 1 scheduled as ID {job1_id}")
    print(f"Test job 2 scheduled as ID {job2_id}")
    time.sleep(3)
    with sqla_session() as session:  # type: ignore
        job1 = session.query(Job).filter(Job.id == job1_id).one_or_none()
        assert isinstance(job1, Job), "Test job 1 could not be found"
        assert job1.status == JobStatus.FINISHED, "Test job 1 did not finish"
        assert job1.result == {"status": "success"}, "Test job 1 returned bad status"
        job2 = session.query(Job).filter(Job.id == job2_id).one_or_none()
        assert isinstance(job2, Job), "Test job 2 could not be found"
        assert job2.status == JobStatus.EXCEPTION, "Test job 2 did not make exception"
        assert "message" in job2.exception, "Test job 2 did not contain message in exception"


@pytest.mark.integration
def test_abort_schedule(postgresql, scheduler):
    job3_id = scheduler.add_onetime_job(
        job_testfunc_success, when=600, scheduled_by="test_user", kwargs={"text": "abort"}
    )
    assert isinstance(job3_id, int)
    print(f"Test job 3 scheduled as ID {job3_id}")
    scheduler.remove_scheduled_job(job3_id)
    time.sleep(3)
    with sqla_session() as session:  # type: ignore
        job3 = session.query(Job).filter(Job.id == job3_id).one_or_none()
        assert isinstance(job3, Job), "Test job 3 could not be found"
        assert job3.status == JobStatus.ABORTED, "Test job 3 did not abort"
        assert job3.result == {"message": "removed"}, "Test job 3 returned bad status"


@pytest.mark.integration
def test_job_runs_after_database_closed_idle_connections(postgresql, scheduler):
    job_id = scheduler.add_onetime_job(
        job_testfunc_success, when=2, scheduled_by="test_user", kwargs={"text": "after reconnect"}
    )
    with sqla_execute() as connection:
        connection.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                "AND state = 'idle' AND application_name <> 'cnaas-scheduler-lock'"
            )
        )
    time.sleep(4)
    with sqla_session() as session:  # type: ignore
        job = session.query(Job).filter(Job.id == job_id).one()
        assert job.status == JobStatus.FINISHED


@pytest.mark.integration
def test_cancel_before_dispatch_never_executes(postgresql):
    job_id = schedule_job(job_testfunc_success, when=600, scheduled_by="reader", kwargs={})
    cancel_job(job_id, "cancel before handoff")
    assert job_testfunc_success(job_id, "reader", {}) is None
    with sqla_session() as session:
        job = session.get(Job, job_id)
        assert job.status == JobStatus.ABORTED
        assert job.start_time is None


@pytest.mark.integration
def test_concurrent_execution_claim_runs_once(postgresql):
    job_started.clear()
    job_release.clear()
    job_id = schedule_job(job_testfunc_blocking, when=600, scheduled_by="reader", kwargs={})
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(job_testfunc_blocking, job_id, "reader", {})
        try:
            assert job_started.wait(5)
            second = executor.submit(job_testfunc_blocking, job_id, "reader", {})
            assert second.result(timeout=5) is None
        finally:
            job_release.set()
        assert first.result(timeout=5).result == {"status": "success"}
    with sqla_session() as session:
        assert session.get(Job, job_id).status == JobStatus.FINISHED


@pytest.mark.integration
def test_cancel_after_execution_claim_requests_abort(postgresql):
    job_id = schedule_job(job_testfunc_success, when=600, scheduled_by="reader", kwargs={})
    with sqla_session() as session:
        session.get(Job, job_id).status = JobStatus.RUNNING
    cancel_job(job_id)
    with sqla_session() as session:
        assert session.get(Job, job_id).status == JobStatus.ABORTING
        session.get(Job, job_id).finish_abort("test cleanup")


@pytest.mark.integration
def test_exception_cleans_up_job_context(postgresql):
    job_id = schedule_job(job_testfunc_exception, when=600, scheduled_by="reader", kwargs={})
    with pytest.raises(Exception, match="testfunc_exception"):
        job_testfunc_exception(job_id, "reader", {})
    assert not hasattr(thread_data, "job_id")


@pytest.mark.integration
def test_discovery_duplicate_check_does_not_affect_other_jobs(postgresql, scheduler):
    with sqla_session() as session:
        first = Job(
            status=JobStatus.SCHEDULED,
            scheduled_time=datetime.datetime.now(datetime.UTC).replace(tzinfo=None) + datetime.timedelta(hours=1),
            callable_path=DISCOVER_DEVICE,
            function_name="discover_device",
            start_arguments={"dhcp_ip": "192.0.2.77", "ztp_mac": "00:00:00:00:00:77"},
        )
        session.add(first)
        session.flush()
        first_id = first.id
        duplicate = Job(
            status=JobStatus.SCHEDULED,
            callable_path=DISCOVER_DEVICE,
            function_name="discover_device",
            start_arguments=dict(first.start_arguments),
        )
        session.add(duplicate)
        session.flush()
        assert not scheduler._pre_schedule_checks(session, duplicate)
        unrelated = Job(callable_path="other:task", start_arguments={})
        assert scheduler._pre_schedule_checks(session, unrelated)
        first.finish_abort("test cleanup")
    with sqla_session() as session:
        assert session.get(Job, first_id).status == JobStatus.ABORTED


@pytest.mark.integration
def test_executor_handoff_does_not_resubmit_unclaimed_job(postgresql, scheduler):
    job_release.clear()
    submitted = []
    apscheduler = scheduler.get_scheduler()
    apscheduler.add_listener(submitted.append, EVENT_JOB_SUBMITTED)
    try:
        blockers = [
            schedule_job(job_testfunc_blocking, when=1, scheduled_by="reader", kwargs={}) for _ in range(10)
        ]
        wait_for_status(blockers, JobStatus.RUNNING)
        job_id = schedule_job(job_testfunc_success, scheduled_by="reader", kwargs={})
        deadline = time.monotonic() + 5
        while not any(event.job_id == str(job_id) for event in submitted):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert apscheduler.get_job(str(job_id)) is None
        time.sleep(1.2)
        with sqla_session() as session:
            assert session.get(Job, job_id).status == JobStatus.SCHEDULED
        assert sum(event.job_id == str(job_id) for event in submitted) == 1
    finally:
        job_release.set()
        apscheduler.remove_listener(submitted.append)
    wait_for_status([job_id], JobStatus.FINISHED)


@pytest.mark.integration
def test_restart_reconciles_pending_jobs_and_keeps_misfire_policy(postgresql, scheduler):
    scheduler.shutdown()
    try:
        future_id = schedule_job(job_testfunc_success, when=60, scheduled_by="reader", kwargs={})
        overdue_id = schedule_job(job_testfunc_success, when=-10, scheduled_by="reader", kwargs={})
        scheduler.start()
        wait_for_status([overdue_id], JobStatus.ABORTED)
        deadline = time.monotonic() + 5
        while scheduler.get_scheduler().get_job(str(future_id)) is None:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        scheduler.shutdown()
        scheduler.start()
        assert len([job for job in scheduler.get_scheduler().get_jobs() if job.id == str(future_id)]) == 1
        cancel_job(future_id)
    finally:
        scheduler.start()


@pytest.mark.integration
def test_standalone_worker_accepts_cross_process_submission(postgresql, redis, scheduler, tmp_path):
    scheduler.shutdown()
    worker = None
    plugins = tmp_path / "plugins.yml"
    plugins.write_text("plugins: []\n")
    environment = {**os.environ, "PLUGIN_FILE": str(plugins)}
    try:
        with (tmp_path / "worker.log").open("w+") as output:
            worker = subprocess.Popen(
                [sys.executable, "-m", "cnaas_nms.scheduler_mule"],
                stdout=output,
                stderr=subprocess.STDOUT,
                env=environment,
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from cnaas_nms.scheduler.client import schedule_job; "
                    "print(schedule_job("
                    "'cnaas_nms.scheduler.tests.test_scheduler:job_testfunc_success', "
                    "when=2, scheduled_by='v2', kwargs={'text': 'cross-process'}))",
                ],
                env=environment,
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )
            job_id = int(result.stdout.strip())
            wait_for_status([job_id], JobStatus.FINISHED)
            assert worker.poll() is None
            second = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from cnaas_nms.scheduler.scheduler import Scheduler; Scheduler().start()",
                ],
                env=environment,
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert second.returncode != 0
            assert "already running" in second.stderr
    finally:
        if worker is not None and worker.poll() is None:
            worker.terminate()
            try:
                worker.wait(timeout=15)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=5)
        scheduler.start()
