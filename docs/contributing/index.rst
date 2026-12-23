Contributing
============

CNaaS-NMS is open source and everything including source code, documentation etc is available
to the public on Github. Please send pull requests using Github for any contributions.

Coding style
------------

CNaaS-NMS is developed for python 3.7 and uses type hinting and dataclasses.

PEP8 is used for style guidelines and black for formatting, we try to follow it as long as it
makes things more readable, and we use a locally defined maximum line length of 120 characters.

Pre-commit hooks for black, isort and flake8 are used. Run ``uv sync --group dev`` and run
"pre-commit install" to get the hooks installed.

PEP440 is used for versioning using the style 0.1.0dev1, 0.1.0b1, 0.1.0rc1, 0.1.0 etc.

Unit tests should be written for all parts that can be tested individually, but since the
project heavily relies on physical lab equipment some tests has to be performed only as
integration tests instead. The suite of unit tests should ideally complete within 5 minutes
and be run on all check-ins to any branch. Integration tests should run nightly on the master
branch. The combined code coverage for unit tests plus integration tests should be around 80%.

Core components of CNaaS-NMS should use type-hinting to help prevent bugs and increase
maintainability of the code. MyPy should pass without errors on the main code base (everything
except possibly tests?).

Alembic is used to handle SQL schema updates/versioning.

Scheduling background jobs
--------------------------

Both API versions submit jobs using the same synchronous helper::

    from cnaas_nms.scheduler.client import schedule_job

    job_id = schedule_job(
        "cnaas_nms.devicehandler.sync_devices:sync_devices",
        when=1,
        scheduled_by=username,
        kwargs={"hostnames": ["switch1"], "dry_run": True},
    )

Call the helper from a synchronous FastAPI route. Async routes can instead use
``schedule_job_async(db, func, kwargs={...})`` with an
``Annotated[AsyncSession, Depends(async_sqla_session)]`` dependency from
``cnaas_nms.db.session``. The async helper adds and flushes the request in the
caller's transaction; explicitly ``await db.commit()`` before returning an
accepted response. To schedule multiple jobs, iterate in the caller and commit
once after all submissions to keep the batch atomic.
The dependency rolls back on errors and the FastAPI lifespan disposes its async
connection pool on shutdown. Both submission helpers share the same validation
and job construction logic.

Apply the endpoint's usual authorization and input validation before submission.
There is deliberately no public endpoint accepting arbitrary Python function
references.

The helper only commits a request to the existing PostgreSQL ``job`` table and
returns its ID. It does not initialize APScheduler or require uWSGI. Arguments
must be JSON-serializable and the target must be an importable function decorated
with ``@job_wrapper``. Existing ``Scheduler().add_onetime_job(...)`` calls delegate
to this helper for compatibility.

Run the scheduler as a separate process alongside the API processes::

    python -m cnaas_nms.scheduler_mule

The module retains its historical name, but no longer runs as a uWSGI mule.
Supervisor starts it automatically in the API image after database preparation.
For local development, run ``alembic upgrade head`` first and start this command
separately from either API server. All processes must use the same PostgreSQL,
Redis, repository settings, credentials and plugins.

Only the scheduler process performs startup job/lock cleanup. It acquires a
PostgreSQL advisory lock to prevent multiple active scheduler owners, then polls
``SCHEDULED`` jobs every half second. A nullable internal ``callable_path`` column
stores the executable reference independently of the human-readable
``function_name``. Existing job statuses and API response fields are unchanged.
APScheduler's persistent store is retained for existing scheduled jobs.

Submitted job IDs remain tracked until execution completes, including the gap
between APScheduler removing a one-time trigger and a worker starting it.
``@job_wrapper`` atomically claims the job by locking its row and transitioning
``SCHEDULED`` to ``RUNNING`` before calling the function. Duplicate or cancelled
executions are skipped. Existing discovery duplicate checks and device job locks
remain in effect.

Use ``cnaas_nms.scheduler.client.cancel_job(job_id, abort_message)`` to cancel a
pending job. If it has already started, cancellation requests cooperative abort
instead. The scheduler removes cancelled triggers on its next poll.

The existing recovery policy is preserved: at scheduler startup, unfinished
``RUNNING``/``ABORTING`` jobs and ``SCHEDULED`` jobs more than five seconds overdue
are marked ``ABORTED``. Execution also retains the five-second misfire grace
period. These jobs are not automatically replayed. A committed request is not a
guarantee that its function will execute after a long outage, nor an exactly-once
guarantee for external device side effects.

SIGTERM/SIGINT stop dispatching and wait for active jobs. Supervisor allows up to
one hour for scheduler shutdown. Manage this process with
``supervisorctl stop scheduler`` / ``supervisorctl start scheduler``; the v1
system shutdown endpoint no longer controls the independent scheduler.
