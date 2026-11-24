"""Whether a run group's current executions are settled. This module imports only
leaf modules, so any service can import it without an import cycle."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.batch_handle_sql import batch_handle_parked, durable_batch_handle
from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
)
from ge_api.services.sandbox_stage import job_started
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


def awaiting_automatic_retry() -> sa.ColumnElement[bool]:
    """A failed, uncancelled current execution with a registry reason the automatic
    scheduler has not decided on: it may yet be replaced."""
    return sa.and_(
        JobSubmission.status == RunStatus.FAILED,
        JobSubmission.cancel_requested_at.is_(None),
        _retained_retryable_clause(),
        RunGroupAttemptExecution.automatic_retry_decision.is_(None),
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


def _unsettled(
    of: sa.ColumnElement[bool], *, paused: bool = True
) -> sa.Select[tuple[bool]]:
    """One row when a current execution of the run groups *of* names is still going,
    or failed with its automatic retry undecided; *paused* False skips paused queues."""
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
        sa.select(sa.literal(True))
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
        # One row answers it, so a wide group is never read whole.
        .limit(1)
    )


async def unsettled(
    session: AsyncSession, group_ids: list[UUID], *, paused: bool = True
) -> bool:
    """Whether any current execution of *group_ids* is unsettled (`_unsettled`)."""
    # One array bind: a task family's runs can outnumber asyncpg's binds.
    named = RunGroupAttemptSlot.group_id == sa.any_(uuid_array(group_ids))
    return bool(await session.scalar(_unsettled(named, paused=paused)))


def started_job(job: JobSubmission) -> bool:
    """Whether *job*'s agent container runs, or it moved on to grading."""
    return job_started(job.environment, job.status, job.external_ref)


async def started_jobs(
    session: AsyncSession, jobs: Sequence[JobSubmission]
) -> set[UUID]:
    """The ids of *jobs* whose work has started; a running Batch job's durable handle
    decides when one is stored, even ahead of its projected reference."""
    running_batch = [
        job.job_id
        for job in jobs
        if job.status is RunStatus.RUNNING
        and job.environment == RunnerEnvironment.GCPBATCH.value
    ]
    durable: dict[UUID, str] = {}
    if running_batch:
        rows = await session.execute(
            sa.select(
                JobSubmission.job_id,
                sa.cast(durable_batch_handle(), sa.Text),
            ).where(JobSubmission.job_id.in_(running_batch))
        )
        durable = {job_id: handle for job_id, handle in rows.all()}
    started: set[UUID] = set()
    for job in jobs:
        handle = durable.get(job.job_id)
        running = (
            job_started(RunnerEnvironment.GCPBATCH.value, RunStatus.RUNNING, handle)
            if handle is not None
            else started_job(job)
        )
        if running:
            started.add(job.job_id)
    return started
