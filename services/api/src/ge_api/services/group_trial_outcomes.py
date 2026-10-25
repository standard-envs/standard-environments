"""The trial outcomes of run-group jobs: counts per class and each void trial."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RunGroupAttemptExecution, Trial, TrialReward
from ge_api.schemas import TrialOutcomeCountsRead, VoidTrialRead
from ge_api.services.trial_policy import (
    agent_output,
    authoritative_trial,
    failed_attempt,
    missing_trial,
    outcome_class,
)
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
    session: AsyncSession, job_ids: Sequence[UUID]
) -> dict[UUID, list[VoidTrialRead]]:
    """The void or failed trials of each job, oldest first: rerun when a rerun names it,
    regraded when a completed regrade superseded it, regrade when its agent finished."""
    jobs = list(dict.fromkeys(job_ids))
    if not jobs:
        return {}
    rerun = sa.exists().where(
        RunGroupAttemptExecution.replaces_trial_id == Trial.trial_id
    )
    rows = await session.execute(
        sa.select(
            Trial.job_id,
            Trial.trial_id,
            Trial.exception_type,
            failed_attempt(Trial),
            rerun,
            agent_output(Trial),
            ~authoritative_trial(Trial),
        )
        .where(Trial.job_id.in_(jobs), missing_trial(Trial))
        .order_by(Trial.job_id, Trial.finished_at.asc().nulls_last(), Trial.trial_id)
    )
    voids: dict[UUID, list[VoidTrialRead]] = {job_id: [] for job_id in jobs}
    for job_id, trial_id, exception_type, failed, was_rerun, produced, regraded in rows:
        voids[job_id].append(
            VoidTrialRead(
                trial_id=trial_id,
                exception_type=exception_type,
                outcome="failed" if failed else "void",
                rerun=was_rerun,
                regrade=not failed and produced,
                regraded=regraded,
            )
        )
    return voids


def net_of_reruns(
    counts: TrialOutcomeCountsRead, trials: Sequence[VoidTrialRead]
) -> TrialOutcomeCountsRead:
    """*counts* less the void and failed trials a rerun replaced, with a regraded one
    counted by its new grade, so the group card shows only what is still owed."""
    rerun = [trial.outcome for trial in trials if trial.rerun]
    regraded = [trial.outcome for trial in trials if trial.regraded and not trial.rerun]
    return counts.model_copy(
        update={
            "scored": counts.scored + len(regraded),
            "void": counts.void - rerun.count("void") - regraded.count("void"),
            "failed": counts.failed - rerun.count("failed") - regraded.count("failed"),
        }
    )


async def read_job_trial_outcomes(
    session: AsyncSession, group_id: UUID, job_ids: Sequence[UUID]
) -> dict[UUID, JobTrialOutcomes]:
    """Each job's counts, void trials and slot count, as its lineage card shows them."""
    jobs = list(dict.fromkeys(job_ids))
    if not jobs:
        return {}
    in_group = RunGroupAttemptExecution.group_id == group_id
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
    voids = await void_trials_by_job(session, jobs)
    return {
        job_id: JobTrialOutcomes(
            counts=TrialOutcomeCountsRead(**counted[job_id]),
            void_trials=voids[job_id],
            slot_count=max(slots.get(job_id, 1), 1),
        )
        for job_id in jobs
    }
