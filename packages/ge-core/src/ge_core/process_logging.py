"""One log line shape for every service process, which the production alerts read."""

from __future__ import annotations

import logging

#: The level is the third token; `infra/control-plane/dev/alerting.tf` matches it.
PROCESS_LOG_FORMAT = "%(asctime)s %(levelname)-5s [%(name)s] %(message)s"


#: The handler this module installed; None when someone else configured the root.
_installed: logging.Handler | None = None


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
