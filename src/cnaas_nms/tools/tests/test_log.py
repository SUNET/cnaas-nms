import logging
import time
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from redis.exceptions import ConnectionError

from cnaas_nms.app_settings import app_settings
from cnaas_nms.db.session import redis_session
from cnaas_nms.scheduler.thread_data import thread_data
from cnaas_nms.tools import redis_handler
from cnaas_nms.tools.log import get_logger
from cnaas_nms.tools.redis_handler import RedisHandler


def test_get_logger_default_level():
    """get_logger() should apply the configured LOG_LEVEL the first time it sets up a logger."""
    logger = logging.getLogger("cnaas-nms")
    logger.handlers.clear()
    logger.setLevel(logging.NOTSET)

    logger = get_logger()

    assert logger.name.startswith("cnaas-nms")
    assert logger.level == logging.getLevelName(app_settings.LOG_LEVEL)


def test_get_logger_does_not_reset_level_on_repeated_calls():
    """Regression test: get_logger() must not clobber a level set after initial configuration
    (e.g. by caplog.at_level or other runtime overrides) on subsequent calls."""
    logger = logging.getLogger("cnaas-nms")
    logger.handlers.clear()
    logger.setLevel(logging.NOTSET)

    get_logger()  # first call configures handlers + default level
    logger.setLevel(logging.DEBUG)  # simulate an external override

    get_logger()  # second call must not reset the level back to the default

    assert logger.level == logging.DEBUG


@pytest.fixture
def log_cache(monkeypatch):
    redis = MagicMock()
    pipeline = redis.pipeline.return_value.__enter__.return_value
    monkeypatch.setattr(redis_handler, "redis_client", redis)
    return redis, pipeline


def test_redis_handler_stores_separate_jobs_with_expiry(log_cache, monkeypatch):
    redis, pipeline = log_cache
    handler = RedisHandler()
    handler.setFormatter(logging.Formatter("%(module)s: %(message)s"))
    record = logging.LogRecord("test", logging.WARNING, __file__, 1, "line one\nline two", (), None)
    record.module_override = "device"

    for job_id in (41, 42):
        monkeypatch.setattr(thread_data, "job_id", job_id, raising=False)
        handler.emit(record)

    assert [call.args[0] for call in pipeline.xadd.call_args_list] == ["job_logs:41", "job_logs:42"]
    assert pipeline.xadd.call_args.args[1] == {
        "job_id": "42",
        "level": "WARNING",
        "module": "device",
        "timestamp": str(record.created),
        "message": "device: line one\nline two",
    }
    assert pipeline.xadd.call_args.kwargs == {"maxlen": 10000, "approximate": False}
    assert [call.args for call in pipeline.expire.call_args_list] == [
        ("job_logs:41", 120),
        ("job_logs:42", 120),
    ]
    assert pipeline.execute.call_count == 2
    redis.pipeline.assert_called_with(transaction=True)


def test_redis_handler_uses_bound_job_id(log_cache, monkeypatch):
    _, pipeline = log_cache
    monkeypatch.setattr(thread_data, "job_id", 99, raising=False)
    handler = RedisHandler(job_id=42)
    handler.emit(logging.makeLogRecord({"msg": "job log"}))
    assert pipeline.xadd.call_args.args[0] == "job_logs:42"


def test_redis_handlers_reuse_client_across_writes(log_cache, monkeypatch):
    redis, pipeline = log_cache
    constructor = Mock()
    monkeypatch.setattr("cnaas_nms.db.session.StrictRedis", constructor)
    handlers = [RedisHandler(job_id=41), RedisHandler(job_id=42)]
    record = logging.makeLogRecord({"msg": "job log"})

    for handler in handlers:
        handler.emit(record)
        handler.emit(record)
        handler.close()

    constructor.assert_not_called()
    assert redis.pipeline.call_count == 4
    assert pipeline.execute.call_count == 4
    redis.close.assert_not_called()


@pytest.mark.parametrize("job_id", [None, "42", True])
def test_redis_handler_skips_logs_without_integer_job(log_cache, monkeypatch, job_id):
    redis, _ = log_cache
    monkeypatch.setattr(thread_data, "job_id", job_id, raising=False)
    RedisHandler().emit(logging.makeLogRecord({"msg": "not a job log"}))
    redis.pipeline.assert_not_called()


def test_redis_handler_reports_cache_failure(log_cache, monkeypatch):
    _, pipeline = log_cache
    pipeline.execute.side_effect = ConnectionError("Redis unavailable")
    handler = RedisHandler(job_id=42)
    report_error = Mock()
    monkeypatch.setattr(handler, "handleError", report_error)
    record = logging.makeLogRecord({"msg": "job log"})

    handler.emit(record)

    report_error.assert_called_once_with(record)


def test_module_logger_captures_current_job_once(log_cache, monkeypatch):
    _, pipeline = log_cache
    monkeypatch.delattr(thread_data, "job_id", raising=False)
    monkeypatch.setattr(logging.getLogger("cnaas-nms"), "handlers", [])
    monkeypatch.setattr("cnaas_nms.tools.log.add_event", Mock())
    logger = get_logger()
    get_logger()
    monkeypatch.setattr(thread_data, "job_id", 42, raising=False)

    logger.warning("module-level job log")

    assert pipeline.xadd.call_count == 1
    assert pipeline.xadd.call_args.args[0] == "job_logs:42"


@pytest.mark.integration
def test_redis_handler_cache_lifecycle_and_connection_reuse(redis, monkeypatch):
    job_id = uuid4().int
    key = redis_handler.job_log_key(job_id)
    handler = RedisHandler(job_id=job_id)
    with redis_session() as first:
        connection_id = first.client_id()
        pool = first.connection_pool
    try:
        handler.emit(logging.makeLogRecord({"msg": "first log"}))
        with redis_session() as second:
            assert second.connection_pool is pool
            assert second.client_id() == connection_id
            assert 0 < second.ttl(key) <= 120
            assert second.xrange(key)[0][1]["message"] == "first log"
            with second.pipeline() as pipeline:
                for _ in range(10000):
                    pipeline.xadd(key, {"message": "older log"})
                pipeline.execute()
            second.expire(key, 1)

        handler.emit(logging.makeLogRecord({"msg": "latest log"}))
        with redis_session() as conn:
            assert conn.xlen(key) == 10000
            assert conn.xrevrange(key, count=1)[0][1]["message"] == "latest log"
            assert 1 < conn.ttl(key) <= 120

        monkeypatch.setattr(redis_handler, "JOB_LOG_TTL", 1)
        handler.emit(logging.makeLogRecord({"msg": "short-lived log"}))
        time.sleep(1.1)
        with redis_session() as conn:
            assert not conn.exists(key)
    finally:
        with redis_session() as conn:
            conn.delete(key)
