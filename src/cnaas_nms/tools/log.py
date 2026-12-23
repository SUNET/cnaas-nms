import logging

from flask import current_app

from cnaas_nms.app_settings import app_settings
from cnaas_nms.scheduler.thread_data import thread_data
from cnaas_nms.tools.event import add_event
from cnaas_nms.tools.redis_handler import RedisHandler


class CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord):
        self.records.append(record)


class WebsocketHandler(logging.StreamHandler):
    def emit(self, record: logging.LogRecord):
        # Override module if module_override is set
        record.module = getattr(record, "module_override", record.module)

        msg = self.format(record)
        add_event(msg, level=record.levelname)


class StdoutHandler(logging.StreamHandler):
    def emit(self, record: logging.LogRecord):
        # Override module if module_override is set
        record.module = getattr(record, "module_override", record.module)

        super().emit(record)


def sanitize_log_value(value: object) -> str:
    """Strip newlines from externally-supplied data to prevent log injection/forgery."""
    return str(value).replace("\r", "").replace("\n", "")


def get_logger():
    if hasattr(thread_data, "job_id") and type(thread_data.job_id) is int:
        logger = logging.getLogger("cnaas-nms-{}".format(thread_data.job_id))
        if not logger.handlers:
            formatter = logging.Formatter(
                "[%(asctime)s] %(levelname)s in %(module)s job #{}: %(message)s".format(thread_data.job_id)
            )
            # stdout logging
            stdout_handler = StdoutHandler()
            stdout_handler.setFormatter(formatter)
            logger.addHandler(stdout_handler)
            # websocket logging
            websocket_handler = WebsocketHandler()
            websocket_handler.setFormatter(formatter)
            logger.addHandler(websocket_handler)
    elif current_app:
        logger = current_app.logger
    else:
        logger = logging.getLogger("cnaas-nms")
        if not logger.handlers:
            formatter = logging.Formatter("[%(asctime)s] %(levelname)s in %(module)s: %(message)s")
            # stdout logging
            stdout_handler = StdoutHandler()
            stdout_handler.setFormatter(formatter)
            logger.addHandler(stdout_handler)
            # websocket logging
            websocket_handler = WebsocketHandler()
            websocket_handler.setFormatter(formatter)
            logger.addHandler(websocket_handler)

    if not any(isinstance(handler, RedisHandler) for handler in logger.handlers):
        job_id = getattr(thread_data, "job_id", None)
        redis_handler = RedisHandler(job_id if type(job_id) is int else None)
        redis_handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s in %(module)s: %(message)s"))
        logger.addHandler(redis_handler)

    # Only apply the configured default level the first time this logger is set up,
    # so runtime overrides (e.g. caplog.at_level) aren't clobbered on subsequent calls.
    if logger.level == logging.NOTSET:
        logger.setLevel(app_settings.LOG_LEVEL)
    return logger
