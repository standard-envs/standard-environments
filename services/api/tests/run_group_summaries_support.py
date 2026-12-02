"""Stored run group rows: a stored read equals the calculator, every write that moves a
group asks for it, and a pass that changes nothing writes nothing."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from run_group_summary_support import (
    ASK_COLUMN_CHANGES,
    VISIBILITY_MIGRATION,
    _migration,
)
from run_groups_api_support import USER, _benchmark, _request

from ge_api.db.tables import (
    RunGroupSummary,
    Task,
    Trial,
)
from ge_api.testing import (
    as_user,
)

MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261106_run_group_summaries.py"
)
#: Later revisions that add tables to the ask registry (`ASK_TABLES`), in order.
ASK_TABLE_ADDITIONS = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261114_summary_ask_provider_phases.py",
    VISIBILITY_MIGRATION,
)

#: Key columns, which a row keeps for life.
KEYS = {
    "run_groups": {"group_id", "created_at"},
    "run_group_attempt_executions": {"group_id", "task_id", "slot_id"},
    "run_group_attempt_current_executions": {"slot_id"},
    "run_group_placement_decisions": {"group_id"},
    "gcp_zone_stockouts": {"zone", "machine_type"},
    "job_submissions": {"job_id"},
    "jobs": {"job_id"},
    "trials": {"trial_id"},
    "trial_rewards": {"trial_id"},
    "job_provider_phases": {"job_id", "phase"},
}


def _ask_tables() -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """The migration's ask registry, as installed, with later column changes applied."""
    changed: dict[str, tuple[str, ...]] = {}
    for path in ASK_COLUMN_CHANGES:
        changed.update(_migration(path).ASK_COLUMNS)
    tables = list(_migration(MIGRATION).ASK_TABLES)
    for path in ASK_TABLE_ADDITIONS:
        tables.extend(_migration(path).ASK_TABLES)
    return tuple(
        (table, groups, changed.get(table, columns))
        for table, groups, columns in tables
    )


async def _version(session, group_id: UUID) -> str:
    """The row's physical version, which only a write moves."""
    await session.flush()
    return await session.scalar(
        sa.select(sa.text("xmin::text"))
        .select_from(RunGroupSummary)
        .where(RunGroupSummary.group_id == group_id)
    )


async def _launched(
    client, session, key: str, benchmark: tuple[UUID, list[Task]] | None = None
) -> tuple[UUID, UUID]:
    """A group launched through the API with its first child job, still queued; pass
    *benchmark* to launch a second group on the same one."""
    dataset_id, tasks = benchmark or await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups", json=_request(dataset_id, tasks, key=key), headers=as_user(USER)
    )
    assert created.status_code == 202, created.text
    body = created.json()
    return UUID(body["group_id"]), UUID(body["children"][0]["job_id"])


def _regrade(row: RunGroupSummary, trial: Trial) -> bool:
    """Whether the stored row lists *trial* for regrade."""
    (listed,) = (
        void["regrade"]
        for child in row.detail["children"]
        for void in child["void_trials"]
        if void["trial_id"] == str(trial.trial_id)
    )
    return bool(listed)
