"""Shared review authorization, evidence invariants and collection inventory."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupTarget,
    RunGroupTask,
    Task,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmark
from ge_api.db.tables.human_reviews import (
    HumanReviewCollection,
    HumanReviewSample,
)
from ge_api.db.tables.run_groups import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupReviewEvent,
)
from ge_api.services.benchmark_access import benchmark_access
from ge_api.services.run_groups import can_see_run_group
from ge_api.services.visibility import trial_visible_to, visible_to
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

PRESENTATION_POLICY = "ge-blind-html-v1"
_TERMINAL = {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}

_WAITING_ARTIFACT_CODES = frozenset(
    {
        "missing_artifacts",
        "incomplete_execution",
        "waiting_for_artifacts",
        "unavailable",
        "unavailable_artifacts",
    }
)


class HumanReviewNotFound(LookupError):
    """A review or any of its evidence is outside the caller's current access."""


class HumanReviewConflict(ValueError):
    """Readiness, frozen identity or expected revision prevents the command."""


class HumanReviewReadOnly(PermissionError):
    """A View recipient may inspect but cannot record a personal outcome."""


def _digest(value: Any) -> str:
    """Hash canonical public snapshots without depending on object insertion order."""
    return "sha256:" + hashlib.sha256(_json(value)).hexdigest()


def _json(value: Any) -> bytes:
    """Serialize one immutable snapshot deterministically."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def _label(ordinal: int) -> str:
    """Name arbitrary candidate counts with spreadsheet-style opaque letters."""
    result = ""
    while ordinal >= 0:
        result = chr(65 + ordinal % 26) + result
        ordinal = ordinal // 26 - 1
    return result


async def _authorize(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID | None,
    *,
    lock: bool = False,
    write: bool = False,
) -> tuple[RunGroup, bool]:
    """Resolve group, benchmark and task access; *lock* serializes on the group."""
    group = await session.get(RunGroup, group_id)
    if group is None:
        raise HumanReviewNotFound("no human review group")
    can_write = group.submitted_by == principal.user_id
    if group.custom_benchmark_id is not None:
        found = (
            await session.execute(
                sa.select(
                    CustomBenchmark, benchmark_access(principal, edit=True)
                ).where(
                    CustomBenchmark.benchmark_id == group.custom_benchmark_id,
                    benchmark_access(principal),
                )
            )
        ).first()
        if found is None:
            raise HumanReviewNotFound("no human review benchmark")
        benchmark, can_write = found
        if (
            benchmark.archived_at is not None
            or benchmark.deletion_started_at is not None
        ):
            can_write = False
            if write:
                raise HumanReviewReadOnly("this benchmark is read-only")
    task_query = (
        sa.select(Task)
        .join(RunGroupTask, RunGroupTask.task_id == Task.task_id)
        .where(RunGroupTask.group_id == group_id)
        .order_by(Task.task_id)
    )
    if task_id is not None:
        task_query = task_query.where(Task.task_id == task_id)
    tasks = list(await session.scalars(task_query))
    if not tasks or not await can_see_run_group(session, group, principal):
        raise HumanReviewNotFound("no human review group")
    visible = set(
        await session.scalars(
            sa.select(Task.task_id).where(
                Task.task_id.in_([task.task_id for task in tasks]),
                visible_to(principal),
            )
        )
    )
    if len(visible) != len(tasks):
        raise HumanReviewNotFound("no human review task")
    if write and not can_write:
        raise HumanReviewReadOnly(
            "benchmark Edit access is required to record your review"
        )
    if lock:
        group = await session.scalar(
            sa.select(RunGroup)
            .where(RunGroup.group_id == group_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if group is None:
            raise HumanReviewNotFound("no human review group")
    return group, can_write


async def _touch_review_events(session: AsyncSession, group_id: UUID) -> None:
    """Tell open review pages this group moved; the next read stays authoritative."""
    statement = insert(RunGroupReviewEvent).values(group_id=group_id, revision=1)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[RunGroupReviewEvent.group_id],
            set_={"revision": RunGroupReviewEvent.revision + 1},
        )
    )


async def _visible_trial_ids(
    session: AsyncSession, principal: Principal, trial_ids: Iterable[UUID]
) -> set[UUID]:
    """Read which of *trial_ids* the caller may see now, in one query; a purge closes
    a run to operators too, which `trial_visible_to` alone does not."""
    return set(
        await session.scalars(
            sa.select(Trial.trial_id)
            .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
            .where(
                Trial.trial_id.in_(set(trial_ids)),
                JobSubmission.purged_at.is_(None),
                trial_visible_to(principal),
            )
        )
    )


async def _samples_allowed(
    session: AsyncSession, principal: Principal, samples: list[HumanReviewSample]
) -> None:
    """Require the intersection of every frozen sample's current evidence grants."""
    ids = {sample.trial_id for sample in samples}
    if ids and await _visible_trial_ids(session, principal, ids) != ids:
        raise HumanReviewNotFound("review evidence is unavailable")


async def _collection(
    session: AsyncSession, group_id: UUID, task_id: UUID
) -> HumanReviewCollection | None:
    """Find the one frozen review child without a second group hierarchy."""
    return await session.scalar(
        sa.select(HumanReviewCollection).where(
            HumanReviewCollection.group_id == group_id,
            HumanReviewCollection.task_id == task_id,
        )
    )


async def _samples(
    session: AsyncSession, collection_id: UUID
) -> list[HumanReviewSample]:
    """Read the immutable eligible membership in a stable internal order."""
    return list(
        await session.scalars(
            sa.select(HumanReviewSample)
            .where(HumanReviewSample.collection_id == collection_id)
            .order_by(HumanReviewSample.sample_id)
        )
    )


@dataclass(frozen=True)
class _InventoryRow:
    """Keep the physical slot's current execution, job and target named together."""

    slot: RunGroupAttemptSlot
    current_execution: RunGroupAttemptCurrentExecution
    execution: RunGroupAttemptExecution
    job: JobSubmission
    target: RunGroupTarget


async def _inventory_rows(
    session: AsyncSession,
    group: RunGroup,
    task_id: UUID | None = None,
) -> list[_InventoryRow]:
    """Read current physical slots together for task and batched group readiness."""
    statement = (
        sa.select(
            RunGroupAttemptSlot,
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptExecution,
            JobSubmission,
            RunGroupTarget,
        )
        .join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .join(
            RunGroupAttemptExecution,
            sa.and_(
                RunGroupAttemptExecution.slot_id
                == RunGroupAttemptCurrentExecution.slot_id,
                RunGroupAttemptExecution.attempt_number
                == RunGroupAttemptCurrentExecution.attempt_number,
            ),
        )
        .join(
            JobSubmission,
            JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .join(
            RunGroupTarget,
            sa.and_(
                RunGroupTarget.group_id == RunGroupAttemptSlot.group_id,
                RunGroupTarget.ordinal == RunGroupAttemptSlot.target_ordinal,
            ),
        )
        .where(RunGroupAttemptSlot.group_id == group.group_id)
        .order_by(RunGroupAttemptSlot.task_id, RunGroupAttemptSlot.target_ordinal)
        .execution_options(populate_existing=True)
    )
    if task_id is not None:
        statement = statement.where(RunGroupAttemptSlot.task_id == task_id)
    return [
        _InventoryRow(slot, current, execution, job, target)
        for slot, current, execution, job, target in (
            await session.execute(statement)
        ).all()
    ]


async def _inventory(
    session: AsyncSession,
    group: RunGroup,
    task_id: UUID,
) -> tuple[RunGroupTask, list[_InventoryRow], list[Trial], str]:
    """Resolve current physical slots once, keeping retries separate from regrades."""
    task = await session.scalar(
        sa.select(RunGroupTask)
        .where(RunGroupTask.group_id == group.group_id, RunGroupTask.task_id == task_id)
        .execution_options(populate_existing=True)
    )
    if task is None or task.review_snapshot is None:
        raise HumanReviewConflict("this launch has no captured human-review contract")
    if group.n_attempts != 1:
        raise HumanReviewConflict("human review requires one attempt per model")
    rows = await _inventory_rows(session, group, task_id)
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(Trial.job_id.in_({row.job.job_id for row in rows}))
            .order_by(Trial.trial_id)
            .execution_options(populate_existing=True)
        )
    )
    identity = _digest(
        [
            [
                str(row.slot.slot_id),
                str(row.current_execution.job_id),
                row.current_execution.attempt_number,
                row.job.status.value,
                row.execution.automatic_retry_decision,
                str(row.execution.next_attempt_at),
            ]
            for row in rows
        ]
        + [
            [str(trial.trial_id), trial.task_digest, trial.artifacts_digest]
            for trial in trials
        ]
    )
    return task, rows, trials, identity


def _settled(group: RunGroup, rows: list[_InventoryRow]) -> bool:
    """Wait for every intended slot and any pending automatic replacement decision."""
    # A replacement keeps `next_attempt_at` after it runs; only its job shows pending.
    return len(rows) == group.target_count and all(
        row.job.status in _TERMINAL
        and not (
            row.job.status == RunStatus.FAILED
            and group.retry_max_retries > 0
            and row.execution.automatic_retry_decision is None
            and group.cancel_requested_at is None
        )
        for row in rows
    )


def _blind_coverage(coverage: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Count availability without correlating labels with target positions."""
    counts: dict[tuple[str, str | None], int] = {}
    for item in coverage:
        key = item["state"], item.get("reason")
        counts[key] = counts.get(key, 0) + 1
    return [
        {"state": state, "reason": reason, "count": count}
        for (state, reason), count in sorted(
            counts.items(), key=lambda pair: str(pair[0])
        )
    ]


def _unavailable_count(coverage: list[dict[str, Any]]) -> int:
    """Count failed coverage separately from outputs still awaiting publication."""
    return sum(
        item["state"] == "unavailable"
        and item.get("reason") not in _WAITING_ARTIFACT_CODES
        for item in coverage
    )
