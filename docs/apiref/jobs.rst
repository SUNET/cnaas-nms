Jobs
====

The jobs API can retreive information about jobs in CNaaS-NMS, any task that takes more
than a few seconds to complete or needs specific scheduling requirements will be executed
as a job in CNaaS-NMS. A job will always be in one of these states:

- SCHEDULED: The job has been scheduled to run at a later time
- RUNNING: The job is currently running
- FINISHED: The job has completed, all parts were executed but some parts might have errors
- EXCEPTION: The job has stopped with an error/exception, all parts might not have been executed

Jobs can only be retreived using this API, they can not be
started. Jobs will automatically be started when using for example the
device_syncto API.

List jobs
---------

To fetch information about all jobs:

::

   curl http://hostname/api/v1.0/jobs

The number of jobs to be retreived can be limited by using the
pagination system, like this:

::

   curl http://hostname/api/v1.0/jobs?per_page=50&page=2

The result will look like this:

::

  {
    "status": "success",
    "data": {
      "jobs": [
        {
          "id": 101,
          "status": "FINISHED",
          "scheduled_time": "2019-12-05T13:06:03.319761",
          "start_time": "2019-12-05T13:06:03.375200",
          "finish_time": "2019-12-05T13:06:05.775562",
          "function_name": "sync_devices",
          "scheduled_by": null,
          "comment": null,
          "ticket_ref": null,
          "next_job_id": null,
          "result": {
            "devices": {
              "eosdist": {
                "failed": false,
                "job_tasks": [
                  {
                    "diff": "",
                    "failed": false,
                    "result": null,
                    "task_name": "push_sync_device"
                  },
                  {
                    "diff": "",
                    "failed": false,
                    "result": "hostname eosdist\n...",
                    "task_name": "Generate device config"
                  },
                  {
                    "diff": "@@ -16,8 +16,6 @@\n +hostname eosdist\n...",
                    "failed": false,
                    "result": null,
                    "task_name": "Sync device config"
                  }
                ]
              }
            }
          },
          "exception": null,
          "finished_devices": [
            "eosdist"
          ],
          "change_score": 21
        }
      ]
    }
  }

It is possible to filter out specific jobs by using query parameters in the
same way as the devices API. In addition to filtering out entries you can also
filter out parts of the job result for "syncto" type jobs, if you are only
interested in the diffs and don't want to see the full generated config for
example:

::

   curl "http://hostname/api/v1.0/jobs?filter\[function.name\]\[contains\]=sync&filter_jobresult=config"

The finished_devices attribute will be populated as devices are finishing.
This value will only be updated for every other second to not keep
the database too busy.

It's also possible to query a single job by job ID:

::

   curl http://hostname/api/v1.0/job/5


Stream job logs (API v2)
-----------------------

The FastAPI sidecar exposes ``GET /api/v2/jobs/{job_id}/logs`` as an
authenticated Server-Sent Events (SSE) stream. It uses the same authentication
and endpoint permission checks as the other v2 endpoints.

::

   curl -N -H "Authorization: Bearer $TOKEN" https://hostname/api/v2/jobs/5/logs

The stream first replays cached records for the job, then follows new records.
Each event has a Redis stream ID and JSON data:

::

   id: 1797955200000-0
   event: log
   data: {"job_id": "5", "level": "INFO", "module": "sync_devices", "timestamp": "1797955200.0", "message": "Starting sync"}

To resume after the last received record, send its ID in the ``Last-Event-ID``
header. Multiline messages and tracebacks are JSON-escaped within a single event.
Idle connections receive keep-alive comments every 15 seconds. Clients should
close the stream when no longer needed; it stays open even if the job is finished
or has no cached logs.

Abort scheduled job
-------------------

To abort a scheduled job send a request like this:

::

   curl http://hostname/api/v1.0/job/5 -X PUT -d '{"action": "ABORT"}' -H "Content-Type: application/json"

You can also send the request to a running job, but currently only firmware
upgrade will listen for aborts while running and devices that already passed
the check will continue with their upgrades.

Locks
-----

Some jobs running in CNaaS will require a lock to make sure that jobs are not
interfering with each other. For example, only a single syncto job should be
running at the same time or things might break in unexpected ways.
To keep track of who is currently holding the lock for a particular feature
a record is kept in the database. If something unexpected happens this
lock might need to be manually cleared.

List current locks:

::

   curl http://hostname/api/v1.0/joblocks

Manually clear/delete a lock (make sure that no jobs are running first):

::

   curl http://hostname/api/v1.0/joblocks -X DELETE -d '{"name": "devices"}' -H "Content-Type: application/json"
