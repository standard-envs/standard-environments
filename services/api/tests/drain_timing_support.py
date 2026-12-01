"""Each process's root log level, shared by the launch-stage and rebuild-timing tests."""

from __future__ import annotations

import inspect
import logging

from ge_core.process_logging import configure_process_logging
from ge_worker.settings import WorkerSettings

#: Each process's root level: `ge_api/main.py` sets WARNING, the worker its settings'
#: level, the orchestrator `configure_process_logging`'s default.
PROCESS_ROOT_LEVELS = {
    "api": logging.WARNING,
    "worker": WorkerSettings.model_fields["log_level"].default,
    "orchestrator": inspect.signature(configure_process_logging)
    .parameters["level"]
    .default,
}
