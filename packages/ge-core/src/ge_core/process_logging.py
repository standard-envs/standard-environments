"""One log line shape for every service process, which the production alerts read."""

from __future__ import annotations

import logging
import threading
import time

#: The level is the third token; `infra/control-plane/dev/alerting.tf` matches it.
PROCESS_LOG_FORMAT = "%(asctime)s %(levelname)-5s [%(name)s] %(message)s"


#: The handler this module installed; None when someone else configured the root.
_installed: logging.Handler | None = None


def info_line(name: str) -> logging.Logger:
    """The logger of a line production reads, kept at INFO under any root level, so it
    still reaches the log under the API's WARNING root."""
    line = logging.getLogger(name)
    line.setLevel(logging.INFO)
    return line


#: `dashboard.tf` in infra reads this line.
_cpu_line = info_line("ge_core.process_cpu")


def configure_process_logging(level: int | str = logging.INFO) -> None:
    """Send root-logger records to stderr in `PROCESS_LOG_FORMAT` at `level`.

    Leaves a root someone else configured (pytest, uvicorn); a later call re-levels."""
    global _installed
    root = logging.getLogger()
    if _installed is None and not root.handlers:
        logging.basicConfig(format=PROCESS_LOG_FORMAT)
        _installed = root.handlers[0]
    if _installed is not None and _installed in root.handlers:
        root.setLevel(level)


def configure_api_logging() -> None:
    """The API's setup: a WARNING root keeps libraries quiet and gives alerts a level
    token, while both our packages print INFO, the telemetry production reads."""
    configure_process_logging(logging.WARNING)
    info_line("ge_api")
    info_line("ge_core")


def start_cpu_line(period_seconds: float = 60.0) -> threading.Event:
    """Log this process's CPU share each period, where 100 is one full core; set the
    returned event to stop. A thread, so a stalled event loop still reports."""
    stop = threading.Event()

    def report() -> None:
        """Log one line per period until stopped."""
        cpu, wall = time.process_time(), time.monotonic()
        while not stop.wait(period_seconds):
            now_cpu, now_wall = time.process_time(), time.monotonic()
            share = 100 * (now_cpu - cpu) / (now_wall - wall)
            _cpu_line.info("process_cpu percent=%.1f", share)
            cpu, wall = now_cpu, now_wall

    threading.Thread(target=report, name="ge-process-cpu", daemon=True).start()
    return stop
