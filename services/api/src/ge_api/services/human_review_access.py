"""Shared review authorization, evidence invariants and collection inventory."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupJob,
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
from ge_api.services.benchmark_access import benchmark_access, private_group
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
    write: bool = False,
) -> tuple[RunGroup, bool]:
    """Resolve the entry group's, benchmark's and task's access for the caller."""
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
    return group, can_write


@dataclass(frozen=True)
class _Scope:
    """Run groups compared together: a benchmark's shared groups, or one owner's own,
    launched by one deployment, whose worker can read their runs' files."""

    benchmark_id: UUID | None
    owner_id: str | None
    deployment: str

    @property
    def key(self) -> str:
        """Name the scope; `scope_key` computes the same string in SQL."""
        parts = []
        if self.benchmark_id is not None:
            parts.append(f"benchmark:{self.benchmark_id}")
        if self.owner_id is not None:
            parts.append(f"owner:{self.owner_id}")
        parts.append(f"deployment:{self.deployment}")
        return ":".join(parts)


def launch_deployment(group: Any = RunGroup) -> sa.ColumnElement[str]:
    """The stack that launched *group*: its own column, or its first job's stack when
    an API older than the column wrote it (the migration's backfill picks the same)."""
    first_job = (
        sa.select(JobSubmission.deployment)
        .join(RunGroupJob, RunGroupJob.job_id == JobSubmission.job_id)
        .where(RunGroupJob.group_id == group.group_id)
        .order_by(RunGroupJob.job_id)
        .limit(1)
        .correlate_except(JobSubmission, RunGroupJob)
        .scalar_subquery()
    )
    return sa.func.coalesce(group.deployment, first_job)


def scope_key(group: Any = RunGroup) -> sa.ColumnElement[str]:
    """Compute a group's review scope key in SQL, matching `_Scope.key`."""
    benchmark = sa.literal("benchmark:") + sa.cast(group.custom_benchmark_id, sa.Text)
    owner = sa.literal("owner:") + group.submitted_by
    deployment = sa.literal(":deployment:") + launch_deployment(group)
    return (
        sa.case(
            (group.custom_benchmark_id.is_(None), owner),
            (private_group(group), benchmark + sa.literal(":") + owner),
            else_=benchmark,
        )
        + deployment
    )


async def _scope(session: AsyncSession, group: RunGroup) -> _Scope:
    """Shared groups compare across the benchmark; private ones with the owner's."""
    private, deployment = (
        await session.execute(
            sa.select(private_group(), launch_deployment()).where(
                RunGroup.group_id == group.group_id
            )
        )
    ).one()
    if group.custom_benchmark_id is None:
        return _Scope(None, group.submitted_by, deployment)
    return _Scope(
        group.custom_benchmark_id,
        group.submitted_by if private else None,
        deployment,
    )


def _groups_in(scope: _Scope) -> sa.ColumnElement[bool]:
    """Filter run groups to *scope*."""
    # One worker reads one deployment's buckets, so groups across two never compare.
    same_deployment = launch_deployment() == scope.deployment
    if scope.benchmark_id is None:
        return sa.and_(
            RunGroup.custom_benchmark_id.is_(None),
            RunGroup.submitted_by == scope.owner_id,
            same_deployment,
        )
    on_benchmark = sa.and_(
        RunGroup.custom_benchmark_id == scope.benchmark_id, same_deployment
    )
    if scope.owner_id is None:
        # An unapproved generated task stays out of private_group: approval would move
        # its group to another scope and strand its rounds, and until approval a
        # grantee's read of a round with that run refuses in _samples_allowed.
        return sa.and_(on_benchmark, ~private_group())
    return sa.and_(
        on_benchmark, RunGroup.submitted_by == scope.owner_id, private_group()
    )


def _rounds_in(scope: _Scope) -> sa.ColumnElement[bool]:
    """Filter collection rounds to *scope*."""
    return HumanReviewCollection.scope_key == scope.key


async def _lock_scope(session: AsyncSession, scope: _Scope, task_id: UUID) -> None:
    """Serialize preparation and opens of one task's comparison until commit."""
    key = f"human-review:{scope.key}:{task_id}"
    await session.execute(
        sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtextextended(key, 0)))
    )


async def _touch_review_events(
    session: AsyncSession, scope: _Scope, task_id: UUID
) -> None:
    """Tell every open panel listing this task that it moved; reads stay the truth."""
    groups = (
        sa.select(RunGroup.group_id, sa.literal(1))
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .where(
            _groups_in(scope),
            RunGroupTask.task_id == task_id,
            RunGroupTask.review_snapshot.is_not(None),
        )
        # One row order for every bump, so two tasks' bumps cannot deadlock.
        .order_by(RunGroup.group_id)
    )
    statement = insert(RunGroupReviewEvent).from_select(
        ["group_id", "revision"], groups
    )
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
    session: AsyncSession, scope: _Scope, task_id: UUID
) -> HumanReviewCollection | None:
    """Find the task's newest round; only a task's first round is ever not ready."""
    return await session.scalar(
        sa.select(HumanReviewCollection)
        .where(_rounds_in(scope), HumanReviewCollection.task_id == task_id)
        .order_by(HumanReviewCollection.round_number.desc())
        .limit(1)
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
    """Keep a slot's group, task, current execution, job and target named together."""

    group: RunGroup
    task: RunGroupTask
    slot: RunGroupAttemptSlot
    current_execution: RunGroupAttemptCurrentExecution
    execution: RunGroupAttemptExecution
    job: JobSubmission
    target: RunGroupTarget


async def _inventory_rows(
    session: AsyncSession, scope: _Scope, task_ids: Collection[UUID]
) -> list[_InventoryRow]:
    """Read every review-declared group's current slots for *task_ids* in one query."""
    # Uncapped on purpose: this repo adds a limit only for a measured problem, and a
    # scope's slots have none.
    statement = (
        sa.select(
            RunGroup,
            RunGroupTask,
            RunGroupAttemptSlot,
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptExecution,
            JobSubmission,
            RunGroupTarget,
        )
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .join(
            RunGroupAttemptSlot,
            sa.and_(
                RunGroupAttemptSlot.group_id == RunGroupTask.group_id,
                RunGroupAttemptSlot.task_id == RunGroupTask.task_id,
            ),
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
        .where(
            _groups_in(scope),
            RunGroup.n_attempts == 1,
            RunGroupTask.task_id.in_(list(task_ids)),
            RunGroupTask.review_snapshot.is_not(None),
        )
        .order_by(
            RunGroupTask.task_id,
            RunGroup.created_at,
            RunGroup.group_id,
            RunGroupAttemptSlot.target_ordinal,
        )
        .execution_options(populate_existing=True)
    )
    return [
        _InventoryRow(*columns) for columns in (await session.execute(statement)).all()
    ]


def _final(row: _InventoryRow) -> bool:
    """A slot is done once its job is terminal and no automatic retry is pending."""
    # A replacement keeps `next_attempt_at` after it runs; only its job shows pending.
    return row.job.status in _TERMINAL and not (
        row.job.status == RunStatus.FAILED
        and row.group.retry_max_retries > 0
        and row.execution.automatic_retry_decision is None
        and row.group.cancel_requested_at is None
    )


def _contract_task(rows: list[_InventoryRow]) -> RunGroupTask:
    """The newest launch's captured contract; older launches must match its digest."""
    return max(rows, key=lambda row: row.group.created_at).task


def _executed_digest(task: RunGroupTask) -> str:
    """The task version a launch ran: its draft revision's digest, or the task's own."""
    return str(
        (task.review_snapshot or {}).get("executed_task_digest", task.task_digest)
    )


def _waiting_state(rows: list[_InventoryRow]) -> str:
    """Name an unprepared task's state from its slots, without reading any output."""
    final = [row for row in rows if _final(row)]
    succeeded = sum(row.job.status == RunStatus.SUCCEEDED for row in final)
    # Rows are every slot: launch writes each slot with its current execution in one
    # transaction, and nothing deletes one.
    done = bool(rows) and len(final) == len(rows)
    return "awaiting_preparation" if succeeded >= 2 or done else "collecting_runs"


def _intended(rows: list[_InventoryRow]) -> int:
    """Count every target the scope's groups launched for the task."""
    groups = {row.group.group_id: row.group.target_count for row in rows}
    return sum(groups.values())


async def _inventory(
    session: AsyncSession,
    group: RunGroup,
    task_id: UUID,
) -> tuple[_Scope, RunGroupTask, list[_InventoryRow], str]:
    """Resolve the task's slots across its scope, keyed by what finished runs hold."""
    task = await session.scalar(
        sa.select(RunGroupTask)
        .where(RunGroupTask.group_id == group.group_id, RunGroupTask.task_id == task_id)
        .execution_options(populate_existing=True)
    )
    if task is None or task.review_snapshot is None:
        raise HumanReviewConflict("this launch has no captured human-review contract")
    if group.n_attempts != 1:
        raise HumanReviewConflict("human review requires one attempt per model")
    scope = await _scope(session, group)
    rows = await _inventory_rows(session, scope, [task_id])
    final = [row for row in rows if _final(row)]
    trials = (
        await session.execute(
            sa.select(Trial.trial_id, Trial.task_digest, Trial.artifacts_digest)
            .where(Trial.job_id.in_({row.job.job_id for row in final}))
            .order_by(Trial.trial_id)
        )
    ).all()
    contract = _contract_task(rows) if rows else task
    # Running slots stay out, so a sweep pass while they run changes nothing; the
    # newest launch's contract stays in, so a launch that changes it is seen at once.
    identity = _digest(
        [[(contract.review_snapshot or {}).get("digest"), _executed_digest(contract)]]
        + [
            [
                str(row.slot.slot_id),
                str(row.current_execution.job_id),
                row.current_execution.attempt_number,
                row.job.status.value,
                str(row.job.purged_at),
                (row.task.review_snapshot or {}).get("digest"),
            ]
            for row in final
        ]
        + [
            [str(trial.trial_id), trial.task_digest, trial.artifacts_digest]
            for trial in trials
        ]
    )
    return scope, contract, rows, identity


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
