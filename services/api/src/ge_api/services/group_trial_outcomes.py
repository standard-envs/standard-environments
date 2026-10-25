"""The trial outcomes of run-group jobs: counts per class and each void trial."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RunGroupAttemptExecution, Trial, TrialReward
from ge_api.schemas import TrialOutcomeCountsRead, VoidTrialRead
from ge_api.services.trial_policy import outcome_class, rerunnable_trial
from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY
from ge_core.models.trial import RewardStatus


@dataclass(frozen=True, slots=True)
class JobTrialOutcomes:
    """One job's trials by outcome, its void trials, and the slots that ran it."""

    counts: TrialOutcomeCountsRead = field(default_factory=TrialOutcomeCountsRead)
    void_trials: list[VoidTrialRead] = field(default_factory=list)
    slot_count: int = 1


def _trial_outcome() -> sa.ColumnElement[str]:
    """The outcome class of a `Trial` row, by the rule the group card shares."""

    def reward(status: RewardStatus) -> sa.ColumnElement[bool]:
        """Whether some reward of the trial has *status*."""
        return (
            sa.exists()
            .where(TrialReward.trial_id == Trial.trial_id, TrialReward.status == status)
            .correlate(Trial)
        )

    return outcome_class(
        Trial, errored=reward(RewardStatus.ERRORED), scored=reward(RewardStatus.SCORED)
    )


async def void_trials_by_job(
    session: AsyncSession, replaced: Mapping[UUID, int]
) -> dict[UUID, list[VoidTrialRead]]:
    """The void or failed trials of each job in *replaced*, oldest first; trials carry
    no slot, so the first `replaced[job]` of them are marked as already rerun."""
    if not replaced:
        return {}
    rows = await session.execute(
        sa.select(
            Trial.job_id,
            Trial.trial_id,
            Trial.exception_type,
            Trial.harbor_payload[ATTEMPT_OUTCOME_KEY].astext,
        )
        .where(Trial.job_id.in_(list(replaced)), rerunnable_trial(Trial))
        .order_by(Trial.job_id, Trial.finished_at.asc().nulls_last(), Trial.trial_id)
    )
    voids: dict[UUID, list[VoidTrialRead]] = {job_id: [] for job_id in replaced}
    for job_id, trial_id, exception_type, attempt in rows:
        listed = voids[job_id]
        listed.append(
            VoidTrialRead(
                trial_id=trial_id,
                exception_type=exception_type,
                outcome="failed" if attempt == "failed" else "void",
                rerun=len(listed) < replaced[job_id],
            )
        )
    return voids


async def read_job_trial_outcomes(
    session: AsyncSession, group_id: UUID, job_ids: Sequence[UUID]
) -> dict[UUID, JobTrialOutcomes]:
    """Each job's counts, void trials and slot count, as its lineage card shows them."""
    jobs = list(dict.fromkeys(job_ids))
    if not jobs:
        return {}
    in_group = RunGroupAttemptExecution.group_id == group_id
    replaced = {
        job_id: count
        for job_id, count in await session.execute(
            sa.select(RunGroupAttemptExecution.predecessor_job_id, sa.func.count())
            .where(
                in_group,
                RunGroupAttemptExecution.attempt_number > 0,
                RunGroupAttemptExecution.predecessor_job_id.in_(jobs),
            )
            .group_by(RunGroupAttemptExecution.predecessor_job_id)
        )
    }
    slots = {
        job_id: count
        for job_id, count in await session.execute(
            sa.select(RunGroupAttemptExecution.job_id, sa.func.count())
            .where(in_group, RunGroupAttemptExecution.job_id.in_(jobs))
            .group_by(RunGroupAttemptExecution.job_id)
        )
    }
    outcome = _trial_outcome()
    counted: dict[UUID, dict[str, int]] = {job_id: {} for job_id in jobs}
    for job_id, label, count in await session.execute(
        sa.select(Trial.job_id, outcome, sa.func.count())
        .where(Trial.job_id.in_(jobs))
        .group_by(Trial.job_id, outcome)
    ):
        counted[job_id][label] = count
    voids = await void_trials_by_job(
        session, {job: replaced.get(job, 0) for job in jobs}
    )
    return {
        job_id: JobTrialOutcomes(
            counts=TrialOutcomeCountsRead(**counted[job_id]),
            void_trials=voids[job_id],
            slot_count=max(slots.get(job_id, 1), 1),
        )
        for job_id in jobs
    }
