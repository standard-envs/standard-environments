"""Whether a run group's current executions are settled. This module imports no
service but the leaf `trial_policy`, so any service can import it without a cycle."""

from __future__ import annotations

from collections.abc import Callable, Collection
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.batch_handle_sql import batch_handle_parked
from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    Trial,
)
from ge_api.services.trial_policy import (
    GRADING_REPLACEMENT_ACTIVE,
    authoritative_trial,
)
from ge_core.config import RunnerEnvironment
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import RETRY_POLICY_REGISTRY, SystemErrorKind

# Review (other modules import this module's private names) does not hold: only
# `run_group_reruns` and `run_group_retries` import them, and this package already
# imports private names across its modules (`bundles._write_gate`).
_FINAL = {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}

#: 182: retryable (failure_reason, failure_stage) pairs for both the group scheduler
#: and the operator endpoint, derived from the single registry (ge_core.retry_policy).
_RETAINED_SYSTEM_FAILURES: dict[tuple[str, str], SystemErrorKind] = {
    (reason, stage): row.kind
    for reason, row in RETRY_POLICY_REGISTRY.items()
    for stage in row.stages
    if row.automatic
}


def _retained_retryable_clause() -> sa.ColumnElement[bool]:
    """A failure marked retryable, on a (reason, stage) pair the shared registry
    retries automatically."""
    return sa.and_(
        JobSubmission.failure_retryable.is_(True),
        sa.tuple_(JobSubmission.failure_reason, JobSubmission.failure_stage).in_(
            tuple(_RETAINED_SYSTEM_FAILURES)
        ),
    )


# Review (a job that ran several slots holds none of them) stands: a trial names no
# slot, and such a job gets no hold, as before this rule (production, 2026-11-27: 388 of
# 17,606 jobs ran several slots, 4 of them failed at the grader).
def _ran_for_one_slot() -> sa.ColumnElement[bool]:
    """Whether the current job ran for exactly one slot, counting slots it was since
    replaced on, so every trial it kept is that slot's."""
    sibling = aliased(RunGroupAttemptExecution)
    return (
        sa.select(sa.func.count())
        .select_from(sibling)
        .where(sibling.job_id == JobSubmission.job_id)
        .scalar_subquery()
        == 1
    )


def _slot_trial(
    rule: Callable[[type[Trial]], sa.ColumnElement[bool]],
) -> sa.ColumnElement[bool]:
    """Whether *rule* holds for a trial the current job ran or regraded (its lineage
    root), when that job ran for one slot."""
    kept = aliased(Trial)
    return sa.and_(
        _ran_for_one_slot(),
        sa.exists().where(
            sa.or_(
                kept.job_id == JobSubmission.job_id,
                kept.trial_id == JobSubmission.retry_of_trial_id,
            ),
            rule(kept),
        ),
    )


def _regraded(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """A regrade grades *trial*: one is queued or running (`replacement_gradings`), or
    one replaced its grade (`authoritative_trial`)."""
    regrade = aliased(JobSubmission)
    in_flight = sa.exists().where(
        regrade.retry_of_trial_id == trial.trial_id,
        regrade.replaces_grade,
        regrade.status.in_(GRADING_REPLACEMENT_ACTIVE),
    )
    return sa.or_(in_flight, ~authoritative_trial(trial))


def _regrade_holds_slot() -> sa.ColumnElement[bool]:
    """A regrade off the slot, such as the trial page's, grades the slot's trial, so
    the slot is neither failed nor retried while it runs or once it scored."""
    return _slot_trial(_regraded)


def awaiting_automatic_retry() -> sa.ColumnElement[bool]:
    """A failed, uncancelled current execution with a registry reason the automatic
    scheduler has not decided on and no regrade holds: it may yet be replaced."""
    return sa.and_(
        JobSubmission.status == RunStatus.FAILED,
        JobSubmission.cancel_requested_at.is_(None),
        _retained_retryable_clause(),
        RunGroupAttemptExecution.automatic_retry_decision.is_(None),
        ~_regrade_holds_slot(),
    )


def parked_batch_trial() -> sa.ColumnElement[bool]:
    """The Batch handle confirms the trial is parked and its hold is gone."""
    return sa.case(
        (
            JobSubmission.environment == RunnerEnvironment.GCPBATCH.value,
            sa.and_(
                JobSubmission.terminal_status.is_(None),
                batch_handle_parked(sa.cast(JobSubmission.external_ref, JSONB)),
            ),
        ),
        else_=sa.false(),
    )


def _unsettled_query(
    of: sa.ColumnElement[bool], *, paused: bool
) -> sa.Select[tuple[UUID]]:
    """Select groups with current work still going or awaiting a retry decision."""
    current = RunGroupAttemptCurrentExecution
    # The status alone: the runner's terminal status lands before results are ingested.
    going: sa.ColumnElement[bool] = JobSubmission.status.not_in(_FINAL)
    if not paused:
        going = sa.or_(
            sa.and_(RunGroup.paused_at.is_(None), going),
            sa.and_(JobSubmission.status == RunStatus.RUNNING, ~parked_batch_trial()),
        )
    # Reviewed: a trial's standalone regrade in flight is not awaited. It regrades one
    # trial and runs no agent, so a rerun neither repeats its work nor replaces it.
    return (
        sa.select(RunGroupAttemptSlot.group_id)
        .select_from(RunGroupAttemptSlot)
        .join(current, current.slot_id == RunGroupAttemptSlot.slot_id)
        .join(
            RunGroupAttemptExecution,
            sa.and_(
                RunGroupAttemptExecution.slot_id == current.slot_id,
                RunGroupAttemptExecution.attempt_number == current.attempt_number,
                RunGroupAttemptExecution.job_id == current.job_id,
            ),
        )
        .join(JobSubmission, JobSubmission.job_id == current.job_id)
        .join(RunGroup, RunGroup.group_id == RunGroupAttemptSlot.group_id)
        .where(
            of,
            sa.or_(
                going,
                # A cancelled group retries nothing, so nothing of it is awaited.
                sa.and_(
                    RunGroup.cancel_requested_at.is_(None),
                    awaiting_automatic_retry(),
                ),
            ),
        )
    )


def _unsettled(
    of: sa.ColumnElement[bool], *, paused: bool = True
) -> sa.Select[tuple[bool]]:
    """Return one row if a selected group is unsettled.
    Set *paused* to False to skip paused queues."""
    return (
        _unsettled_query(of, paused=paused).with_only_columns(sa.literal(True)).limit(1)
    )


async def unsettled_group_ids(
    session: AsyncSession, group_ids: Collection[UUID], *, paused: bool = True
) -> set[UUID]:
    """Return the requested groups with at least one unsettled current execution."""
    named = RunGroupAttemptSlot.group_id == sa.any_(uuid_array(group_ids))
    return set(await session.scalars(_unsettled_query(named, paused=paused).distinct()))


async def unsettled(
    session: AsyncSession, group_ids: list[UUID], *, paused: bool = True
) -> bool:
    """Whether any current execution of *group_ids* is unsettled (`_unsettled`)."""
    # One array bind: a task family's runs can outnumber asyncpg's binds.
    named = RunGroupAttemptSlot.group_id == sa.any_(uuid_array(group_ids))
    return bool(await session.scalar(_unsettled(named, paused=paused)))
