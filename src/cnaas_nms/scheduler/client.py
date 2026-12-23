import datetime
import json
from collections.abc import Callable
from typing import Any

from apscheduler.util import obj_to_ref, ref_to_obj

from cnaas_nms.db.job import InvalidJobError, Job, JobNotFoundError, JobStatus
from cnaas_nms.db.session import sqla_session
from cnaas_nms.tools.log import get_logger


def schedule_job(
    func: str | Callable[..., Any],
    when: int | None = None,
    scheduled_by: str = "",
    *,
    kwargs: dict[str, Any],
) -> int:
    """Persist a job request for the standalone scheduler; never start a scheduler here."""
    target = ref_to_obj(func) if isinstance(func, str) else func
    if not getattr(target, "_cnaas_job_wrapper", False):
        raise ValueError("Scheduled functions must use @job_wrapper")
    callable_path = obj_to_ref(target)
    if ref_to_obj(callable_path) is not target:
        raise ValueError("Scheduled functions must be importable module-level functions")
    if when is not None and type(when) is not int:
        raise TypeError("when must be an integer number of seconds or None")

    arguments = dict(kwargs)
    json.dumps(arguments)
    comment = arguments.pop("job_comment", None)
    ticket_ref = arguments.pop("job_ticket_ref", None)
    function_name = target.__name__
    if arguments.get("dry_run"):
        function_name += " (dry_run)"
    run_date = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    if when:
        run_date += datetime.timedelta(seconds=when)

    with sqla_session() as session:
        job = Job(
            status=JobStatus.SCHEDULED,
            callable_path=callable_path,
            function_name=function_name,
            scheduled_time=run_date,
            scheduled_by=scheduled_by if scheduled_by is not None else "unknown",
            start_arguments=arguments,
            comment=comment[:255] if isinstance(comment, str) else None,
            ticket_ref=ticket_ref[:32] if isinstance(ticket_ref, str) else None,
        )
        session.add(job)
        session.flush()
        job_id = job.id
    return job_id


def cancel_job(job_id: int, abort_message: str = "removed") -> None:
    """Cancel a queued job, or request cooperative abort if execution has already started."""
    with sqla_session() as session:
        job = session.query(Job).filter(Job.id == job_id).with_for_update().one_or_none()
        if job is None:
            raise JobNotFoundError(f"No job with ID {job_id}")
        if job.status == JobStatus.SCHEDULED:
            job.finish_abort(abort_message)
        elif job.status == JobStatus.RUNNING:
            job.status = JobStatus.ABORTING
            get_logger().info("Job %s started before cancellation; requesting abort", job_id)
        else:
            raise InvalidJobError(f"Job {job_id} cannot be cancelled in state {job.status.name}")
