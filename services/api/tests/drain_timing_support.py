"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

import inspect
import logging
import re

from ge_core.process_logging import configure_process_logging
from ge_worker.settings import WorkerSettings

#: The drain's one line, every field present.
DRAIN_LINE = re.compile(
    r"score drain families=(\d+) jobs=(\d+) statements=(\d+) skip_ms=\d+"
    r" projection_ms=\d+ run_lock_ms=\d+ marks_ms=\d+ campaign_ms=\d+"
    r" comparisons_ms=\d+ total_ms=\d+ family_lock_ms=\d+ turn_lock_ms=\d+"
    r" owner_lock_ms=\d+"
    r" holdings_ms=\d+ mark_select_ms=\d+ mark_write_ms=\d+ owners=\d+"
    r" setup_rows=\d+ db_ms=\d+ projection_to_commit_ms=\d+"
)

#: Each process's root level: `ge_api/main.py` sets WARNING, the worker its settings'
#: level, the orchestrator `configure_process_logging`'s default.
PROCESS_ROOT_LEVELS = {
    "api": logging.WARNING,
    "worker": WorkerSettings.model_fields["log_level"].default,
    "orchestrator": inspect.signature(configure_process_logging)
    .parameters["level"]
    .default,
}
