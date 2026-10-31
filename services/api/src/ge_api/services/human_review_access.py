"""Shared review authorization, evidence invariants and collection inventory."""

from __future__ import annotations

import hashlib
import json
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupTarget,
    RunGroupTask,
    Task,
    Trial,
    User,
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
)
from ge_api.services.benchmark_access import benchmark_grant
from ge_api.services.run_groups import can_see_run_group
from ge_api.services.visibility import visible_to, visible_trial_ids
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore

MAX_REVIEW_CANDIDATES = 32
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


def _display_policy() -> dict[str, str]:
    """Name the renderer and scrubber that jointly define served display bytes."""
    from ge_api.services.human_review_artifacts import (
        POLICY_VERSION,
        scrub_policy_version,
    )

    return {"renderer": POLICY_VERSION, "scrub": scrub_policy_version()}


def renderer_policy_version() -> str:
    """Address both policies so scrubber changes also create a new collection."""
    return _digest(_display_policy())


def _current_collections(
    group_id: UUID | None = None, task_id: UUID | None = None
) -> Any:
    """Select one latest code-compatible display per task without credential reads."""
    policy = renderer_policy_version()
    query = sa.select(
        HumanReviewCollection.collection_id,
        HumanReviewCollection.group_id,
        HumanReviewCollection.task_id,
        sa.func.row_number()
        .over(
            partition_by=(
                HumanReviewCollection.group_id,
                HumanReviewCollection.task_id,
            ),
            order_by=(
                HumanReviewCollection.created_at.desc(),
                HumanReviewCollection.collection_id.desc(),
            ),
        )
        .label("position"),
    ).where(
        sa.or_(
            HumanReviewCollection.renderer_policy_version == policy,
            HumanReviewCollection.renderer_policy_version.startswith(
                policy + ":context:"
            ),
        ),
    )
    if group_id is not None:
        query = query.where(HumanReviewCollection.group_id == group_id)
    if task_id is not None:
        query = query.where(HumanReviewCollection.task_id == task_id)
    ranked = query.subquery()
    return (
        sa.select(ranked.c.collection_id, ranked.c.group_id, ranked.c.task_id)
        .where(ranked.c.position == 1)
        .subquery()
    )


def _effective_policy_version(
    parent_id: UUID | None,
    samples: list[HumanReviewSample],
    contexts: dict[UUID, Any],
) -> str:
    """Address a context revision by its parent and stable frozen execution inputs."""
    bindings = sorted(
        (
            {
                "trial_id": str(sample.trial_id),
                "job_id": str(sample.job_id),
                "context": contexts[sample.sample_id].binding(),
            }
            for sample in samples
        ),
        key=lambda item: (item["trial_id"], item["job_id"]),
    )
    revision = _digest(
        {"parent_id": str(parent_id) if parent_id else None, "bindings": bindings}
    )
    return renderer_policy_version() + ":context:" + revision.removeprefix("sha256:")


def _matches_display_policy(renderer: str | None, scrubber: str | None) -> bool:
    """Refuse cached bytes prepared under either obsolete display policy."""
    return _display_policy() == {"renderer": renderer, "scrub": scrubber}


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
    """Serialize benchmark/task revocation before group and presentation row locks."""
    group = await session.get(RunGroup, group_id)
    if group is None:
        raise HumanReviewNotFound("no human review group")
    can_write = group.submitted_by == principal.user_id
    if group.custom_benchmark_id is not None:
        statement = sa.select(CustomBenchmark).where(
            CustomBenchmark.benchmark_id == group.custom_benchmark_id
        )
        if lock:
            statement = statement.with_for_update().execution_options(
                populate_existing=True
            )
        benchmark = await session.scalar(statement)
        grant = await session.scalar(
            sa.select(benchmark_grant(principal, group.custom_benchmark_id))
        )
        if benchmark is None or not (benchmark.owner_id == principal.user_id or grant):
            raise HumanReviewNotFound("no human review benchmark")
        can_write = benchmark.owner_id == principal.user_id or bool(
            await session.scalar(
                sa.select(benchmark_grant(principal, benchmark.benchmark_id, edit=True))
            )
        )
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
    if lock:
        task_query = task_query.with_for_update(of=Task, read=True).execution_options(
            populate_existing=True
        )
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
    if lock:
        group = await session.scalar(
            sa.select(RunGroup)
            .where(RunGroup.group_id == group_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if group is None:
            raise HumanReviewNotFound("no human review group")
    if write and not can_write:
        raise HumanReviewReadOnly(
            "benchmark Edit access is required to record your review"
        )
    return group, can_write


async def _samples_allowed(
    session: AsyncSession,
    principal: Principal,
    samples: list[HumanReviewSample],
    *,
    lock: bool = False,
) -> None:
    """Require the intersection of every frozen sample's current evidence grants."""
    ids = {sample.trial_id for sample in samples}
    if not ids:
        return
    if lock:
        await session.execute(
            sa.select(JobSubmission.job_id)
            .where(JobSubmission.job_id.in_({sample.job_id for sample in samples}))
            .order_by(JobSubmission.job_id)
            .with_for_update(read=True)
        )
        await session.execute(
            sa.select(Trial.trial_id)
            .where(Trial.trial_id.in_(ids))
            .order_by(Trial.trial_id)
            .with_for_update(read=True)
        )
    allowed = await visible_trial_ids(session, principal, ids)
    if allowed != ids:
        raise HumanReviewNotFound("review evidence is unavailable")


async def _sample_scrub_contexts(
    session: AsyncSession,
    secrets: SecretStore | None,
    samples: list[HumanReviewSample],
    *,
    principal: Principal,
    prepared: dict[UUID, Any] | None = None,
    require_binding: bool = True,
) -> dict[UUID, Any]:
    """Recertify every frozen sample before exposing cached evidence or identity."""
    from ge_api.services.human_review_contract import ReviewArtifactError
    from ge_api.services.human_review_credentials import (
        ReviewScrubContext,
        load_review_scrub_context,
        review_scrub_reservation,
        validate_review_scrub_context,
    )

    reservation: AbstractAsyncContextManager[None] = nullcontext()
    if prepared is None and samples:
        reservation = review_scrub_reservation(session, principal)
    try:
        async with reservation:
            contexts = {}
            for sample in samples:
                try:
                    context: ReviewScrubContext | None
                    if prepared is None:
                        if require_binding:
                            context = await validate_review_scrub_context(
                                session,
                                secrets,
                                sample.job_id,
                                sample.trial_id,
                                sample.evidence.get("scrub_context"),
                                principal=principal,
                            )
                        else:
                            context = await load_review_scrub_context(
                                session,
                                secrets,
                                sample.job_id,
                                trial_id=sample.trial_id,
                                principal=principal,
                            )
                    else:
                        context = prepared.get(sample.sample_id)
                        if context is None:
                            context = next(
                                (
                                    value
                                    for value in prepared.values()
                                    if value.matches_trial(
                                        sample.trial_id, sample.job_id
                                    )
                                ),
                                None,
                            )
                        if (
                            context is None
                            or not context.matches_trial(sample.trial_id, sample.job_id)
                            or context.binding() != sample.evidence.get("scrub_context")
                        ):
                            raise HumanReviewConflict(
                                "review credential binding changed"
                            )
                    contexts[sample.sample_id] = context
                except ReviewArtifactError as exc:
                    raise HumanReviewConflict(str(exc)) from None
            return contexts

    except ReviewArtifactError as exc:
        raise HumanReviewConflict(str(exc)) from None


async def _check_scrub_revisions(
    session: AsyncSession,
    samples: list[HumanReviewSample],
    contexts: dict[UUID, Any],
) -> None:
    """Check certificates under final authorization locks using metadata only."""
    from ge_api.services.human_review_contract import ReviewArtifactError
    from ge_api.services.human_review_credentials import validate_review_scrub_revision

    jobs = {
        item.job_id
        for context in contexts.values()
        for item in context.contributors or (context,)
    }
    if jobs:
        await session.execute(
            sa.select(JobSubmission.job_id)
            .where(JobSubmission.job_id.in_(jobs))
            .order_by(JobSubmission.job_id)
            .with_for_update(read=True)
        )
    owners = {
        item.owner_id
        for context in contexts.values()
        for item in context.contributors or (context,)
        if item.owner_id is not None
    }
    if owners:
        await session.execute(
            sa.select(User.user_id)
            .where(User.user_id.in_(owners))
            .order_by(User.user_id)
            .with_for_update(read=True)
        )
    for sample in samples:
        try:
            await validate_review_scrub_revision(
                session, contexts[sample.sample_id], sample.trial_id
            )
        except ReviewArtifactError as exc:
            raise HumanReviewConflict(str(exc)) from None


async def _collection(
    session: AsyncSession,
    group_id: UUID,
    task_id: UUID,
    *,
    collection_id: UUID | None = None,
    policy_version: str | None = None,
) -> HumanReviewCollection | None:
    """Find the frozen review child without introducing a second group hierarchy."""
    query = sa.select(HumanReviewCollection).where(
        HumanReviewCollection.group_id == group_id,
        HumanReviewCollection.task_id == task_id,
    )
    if collection_id is not None:
        query = query.where(HumanReviewCollection.collection_id == collection_id)
    elif policy_version is not None:
        query = query.where(
            HumanReviewCollection.renderer_policy_version == policy_version
        )
    else:
        current = _current_collections(group_id, task_id)
        query = query.where(
            HumanReviewCollection.collection_id.in_(sa.select(current.c.collection_id))
        )
    return await session.scalar(query)


async def _require_current_collection(
    session: AsyncSession, group_id: UUID, task_id: UUID, collection_id: UUID
) -> None:
    """Reject a handle superseded before the final authorized operation."""
    current = await _collection(session, group_id, task_id)
    if current is None or current.collection_id != collection_id:
        raise HumanReviewConflict(
            "this saved display is obsolete; prepare the current review"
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
    if group.n_attempts != 1 or not 1 <= group.target_count <= MAX_REVIEW_CANDIDATES:
        raise HumanReviewConflict(
            "human review requires one attempt and 1 to 32 configurations"
        )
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
    return len(rows) == group.target_count and all(
        row.job.status in _TERMINAL
        and row.execution.next_attempt_at is None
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
