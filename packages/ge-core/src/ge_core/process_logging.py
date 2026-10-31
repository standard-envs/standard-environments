"""One log line shape for every service process, which the production alerts read."""

from __future__ import annotations

import logging
import threading
import time

#: The level is the third token; `infra/control-plane/dev/alerting.tf` matches it.
PROCESS_LOG_FORMAT = "%(asctime)s %(levelname)-5s [%(name)s] %(message)s"


#: The handler this module installed; None when someone else configured the root.
_installed: logging.Handler | None = None
#: INFO even under the API's WARNING root: `dashboard.tf` in infra reads this line.
_cpu_line = logging.getLogger("ge_core.process_cpu")
_cpu_line.setLevel(logging.INFO)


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
