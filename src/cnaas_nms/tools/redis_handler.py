import logging

from redis.exceptions import RedisError
from redis.typing import EncodableT, FieldT

from cnaas_nms.db.session import redis_client
from cnaas_nms.scheduler.thread_data import thread_data

JOB_LOG_TTL = 120
JOB_LOG_MAX_RECORDS = 10000


def job_log_key(job_id: int) -> str:
    return f"job_logs:{job_id}"


class RedisHandler(logging.Handler):
    def __init__(self, job_id: int | None = None) -> None:
        super().__init__()
        self.job_id = job_id

    def emit(self, record: logging.LogRecord) -> None:
        job_id = self.job_id if self.job_id is not None else getattr(thread_data, "job_id", None)
        if type(job_id) is not int:
            return

        record.module = getattr(record, "module_override", record.module)
        fields: dict[FieldT, EncodableT] = {
            "job_id": str(job_id),
            "level": record.levelname,
            "module": record.module,
            "timestamp": str(record.created),
            "message": self.format(record),
        }
        try:
            # Append and expire atomically so a crash cannot leave an immortal stream.
            with redis_client.pipeline(transaction=True) as pipeline:
                pipeline.xadd(job_log_key(job_id), fields, maxlen=JOB_LOG_MAX_RECORDS, approximate=False)
                pipeline.expire(job_log_key(job_id), JOB_LOG_TTL)
                pipeline.execute()
        except RedisError:
            self.handleError(record)
