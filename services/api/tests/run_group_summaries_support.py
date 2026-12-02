"""Stored run group rows: a stored read equals the calculator, every write that moves a
group asks for it, and a pass that changes nothing writes nothing."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    STRANGER,
    _slot_revision,
)
from group_void_rerun_support import (
    _RECORD_DIGEST,
    _RECORD_DOCUMENT,
    _api_trial,
    _group_with_voids,
    _rerun,
)
from run_group_summary_support import (
    ASK_COLUMN_CHANGES,
    VISIBILITY_MIGRATION,
    _asked,
    _migration,
    _row,
)
from run_groups_api_support import USER, _benchmark, _request
from statement_columns import statement_columns

from ge_api.db.tables import (
    GcpZoneStockout,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupPlacementDecision,
    RunGroupSummary,
    RunGroupSummaryAsk,
    Task,
    TaskDraft,
    Trial,
    TrialReward,
)
from ge_api.schemas import RunGroupRead
from ge_api.services import draft_deletion
from ge_api.services import run_group_summaries as summaries
from ge_api.services.results import _ingest_rewards
from ge_api.services.run_groups import (
    _run_group_reads,
    canonical_run_group_digest,
)
from ge_api.testing import (
    as_user,
    drain_group_asks,
    worker_sessions,
)
from ge_core.gcp_batch.placement import STOCKOUT_TTL_SECONDS
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

PRINCIPAL = Principal(user_id=USER, role=Role.CONTRIBUTOR)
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

#: Tables whose rows the launch or submit transaction writes once with the group or job
#: that names them, so that row's own ask already covers them.
WRITTEN_WITH_THE_LAUNCH = {
    "tasks",
    "draft_revisions",
    "run_group_tasks",
    "run_group_targets",
    "job_env",
}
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


def _set_state(job: JobSubmission, state: RunStatus) -> None:
    """Put a finished fixture job back in *state*, as its lifecycle would have."""
    job.status = state
    terminal = state in (RunStatus.SUCCEEDED, RunStatus.CANCELLED)
    job.terminal_status = state if terminal else None
    job.finished_at = job.finished_at if terminal else None


















def _regrade(row: RunGroupSummary, trial: Trial) -> bool:
    """Whether the stored row lists *trial* for regrade."""
    (listed,) = (
        void["regrade"]
        for child in row.detail["children"]
        for void in child["void_trials"]
        if void["trial_id"] == str(trial.trial_id)
    )
    return bool(listed)






async def _open_group_with_marks(
    client, session, key: str, ages: dict[str, timedelta]
) -> UUID:
    """A queued group decided on one region and shape, with one mark per zone."""
    group_id, _job = await _launched(client, session, key)
    session.add(
        RunGroupPlacementDecision(
            group_id=group_id,
            candidate_index=0,
            region="us-central1",
            zone="us-central1-a",
            machine_type="n2-standard-4",
        )
    )
    now = datetime.now(UTC)
    for zone, age in ages.items():
        session.add(
            GcpZoneStockout(
                zone=zone,
                machine_type="n2-standard-4",
                reason_code="ZONE_RESOURCE_POOL_EXHAUSTED",
                observed_at=now - age,
            )
        )
    await session.flush()
    return group_id














































