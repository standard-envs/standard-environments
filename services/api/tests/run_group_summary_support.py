"""Ask-table helpers shared by the run-group summary and visibility tests."""

import importlib.util
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa

from ge_api.db.tables import RunGroupSummary, RunGroupSummaryAsk


async def _asked(session, group_id: UUID) -> int:
    """How many asks wait for the group, after what the test has written."""
    await session.flush()
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RunGroupSummaryAsk)
        .where(RunGroupSummaryAsk.group_id == group_id)
    )
    return count or 0


async def _row(session, group_id: UUID) -> RunGroupSummary:
    """The group's stored row, reloaded after pending writes are flushed."""
    await session.flush()
    row = await session.get(RunGroupSummary, group_id, populate_existing=True)
    assert row is not None
    return row


def _migration(path: Path) -> Any:
    """One migration file, loaded as a module."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: The revision that added the trial-visibility asks and their `_TASK_GROUPS` query.
VISIBILITY_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261127_run_group_trial_visibility.py"
)
#: Later revisions that replaced a table's asked columns, in order (`ASK_COLUMNS`).
ASK_COLUMN_CHANGES = (
    (
        Path(__file__).resolve().parents[3]
        / "services/api/migrations/versions"
        / "20261113_trial_evaluation_config_unrecorded.py"
    ),
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261114_summary_ask_provider_phases.py",
    VISIBILITY_MIGRATION,
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261127_slot_regrade_newer_version.py",
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261201_run_group_failure_trace_asks.py",
)
