"""One log line shape for every service process, which the production alerts read."""

from __future__ import annotations

import logging

#: The level is the third token; `infra/control-plane/dev/alerting.tf` matches it.
PROCESS_LOG_FORMAT = "%(asctime)s %(levelname)-5s [%(name)s] %(message)s"


def configure_process_logging(level: int | str = logging.INFO) -> None:
    """Send root-logger records to stderr in `PROCESS_LOG_FORMAT`.

    A no-op when the root logger already has a handler, as `basicConfig` is."""
    logging.basicConfig(level=level, format=PROCESS_LOG_FORMAT)
