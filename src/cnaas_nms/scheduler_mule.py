import atexit
import os
import signal

from cnaas_nms.plugins.pluginmanager import PluginManagerHandler
from cnaas_nms.scheduler.scheduler import Scheduler
from cnaas_nms.tools.log import get_logger
from cnaas_nms.tools.sentry import sentry_init

logger = get_logger()


def is_coverage_enabled():
    return os.getenv("COVERAGE", "0").strip() not in ("0", "off", "false", "no")


logger.info("Code coverage collection for scheduler in pid {}: {}".format(os.getpid(), is_coverage_enabled()))

if is_coverage_enabled():
    import coverage

    cov = coverage.coverage(data_file=".coverage-{}".format(os.getpid()))
    cov.start()

    def save_coverage() -> None:
        cov.stop()
        try:
            cov.save()
        except Exception as e:
            print("Failed to save coverage: {}".format(e))

    def save_coverage_signal(signum, frame) -> None:
        cov.stop()
        try:
            cov.save()
        except Exception as e:
            print("Failed to save coverage: {}".format(e))

    atexit.register(save_coverage)
    signal.signal(signal.SIGTERM, save_coverage_signal)  # type: ignore
    signal.signal(signal.SIGINT, save_coverage_signal)  # type: ignore


def main_loop() -> None:
    sentry_init("scheduler")
    scheduler = Scheduler()
    stop_requested = False

    def request_shutdown(signum, frame):
        nonlocal stop_requested
        stop_requested = True
        scheduler.request_shutdown()

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)

    try:
        pmh = PluginManagerHandler()
        pmh.load_plugins()
        scheduler.start()
        if stop_requested:
            scheduler.request_shutdown()
        scheduler.wait()
    finally:
        scheduler.shutdown()


if __name__ == "__main__":
    main_loop()
