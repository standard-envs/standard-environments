"""A drain given rows logs one line of its size and the milliseconds of each step, the
only record production has of where a job end's seconds go."""

from __future__ import annotations

import inspect
import logging
import re

from custom_benchmark_rounds_api_support import (
    OWNER,
)
from custom_benchmark_rounds_api_support import (
    _benchmark as _score_benchmark,
)
from custom_benchmark_rounds_api_support import (
    _group as _score_group,
)
from test_campaign_cells import _trial
from test_leaderboard_model_refresh import _settings as _model_settings

from ge_api.db.tables import User
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus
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


class _SerializationFailure(Exception):
    """A driver error with a transient SQLSTATE, which the drain retries."""

    sqlstate = "40001"


async def _end_a_job(session, job, caplog) -> list[str]:
    """Land a trial and end *job* in one commit; returns the drain lines it logged."""
    caplog.clear()
    await _trial(session, job, reward=0.5)
    job.status = job.terminal_status = RunStatus.SUCCEEDED
    await session.commit()
    return _drain_lines(caplog)


def _drain_lines(caplog) -> list[str]:
    """The drain lines *caplog* holds."""
    messages = [record.getMessage() for record in caplog.records]
    return [line for line in messages if DRAIN_LINE.fullmatch(line)]


def _fields(line: str) -> dict[str, int]:
    """The line's named numbers."""
    return {k: int(v) for k, v in (part.split("=") for part in line.split()[2:])}


async def _benchmark_with_a_model_setup(session):
    """A committed benchmark run and setup that a later score drain marks."""
    session.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
    await session.flush()
    benchmark, tasks = await _score_benchmark(session, count=1)
    group = await _score_group(session, benchmark, tasks)
    await session.commit()
    await _model_settings(session, benchmark, tasks)
    await session.commit()
    return group, tasks[0]
