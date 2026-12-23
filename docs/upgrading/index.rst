Upgrading
=========

Versioning schema based on Python PEP 440, <major>.<minor>.<micro> (ex 1.0.0)

When upgrading to a new major version the API will change and expose new URLs using /api/v2.0/
and so on.

When upgrading between minor versions the database schemas might change, use alembic to upgrade.
Also settings options/template variables might change between minor versions.

Micro releases should only contain bug fixes and no changes in features or database schemas.

Standalone scheduler
--------------------

Stop the old uWSGI scheduler mule before deploying the standalone scheduler.
Run ``alembic upgrade head`` to add the nullable ``job.callable_path`` column,
then restart both API versions and start exactly one scheduler process with
``python -m cnaas_nms.scheduler_mule``. The updated Docker Supervisor
configuration performs migration preparation and starts the separate scheduler
automatically; the uWSGI configuration must no longer contain a ``mule`` entry.

Existing history needs no backfill. Future jobs already in APScheduler's
persistent store are restored, while new requests are read from the application
jobs table. The existing five-second overdue-job policy still applies on startup.
Do not run an old mule and the standalone scheduler against the same APScheduler
store: old versions do not participate in the new scheduler ownership lock.
