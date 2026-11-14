"""The trial outcomes of run-group jobs: counts per class and each void trial."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, RunGroupAttemptExecution, Trial, TrialReward
from ge_api.schemas import TrialOutcomeCountsRead, VoidTrialRead
from ge_api.services.trial_policy import (
    agent_output,
    authoritative_trial,
    complete_grade,
    failed_attempt,
    missing_trial,
    outcome_class,
)
from ge_core.harbor.attempt_outcome import NO_ANSWER, SCORE_REASON_KEY
from ge_core.models.trial import RewardStatus
from ge_core.ports.runner import RunStatus


@dataclass(frozen=True, slots=True)
class JobTrialOutcomes:
    """One job's trials by outcome, its void trials, and the slots that ran it."""

    counts: TrialOutcomeCountsRead = field(default_factory=TrialOutcomeCountsRead)
    void_trials: list[VoidTrialRead] = field(default_factory=list)
    slot_count: int = 1


def trial_outcome() -> sa.ColumnElement[str]:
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


async def authoritative_scored_trial_ids(
    session: AsyncSession, trial_ids: Sequence[UUID]
) -> set[UUID]:
    """Those of *trial_ids* a leaderboard counts but for their record: scored by
    `trial_outcome`, and no completed regrade replaced (`authoritative_trial`)."""
    if not trial_ids:
        return set()
    return set(
        await session.scalars(
            sa.select(Trial.trial_id).where(
                Trial.trial_id.in_(trial_ids),
                trial_outcome() == "scored",
                authoritative_trial(Trial),
            )
        )
    )


async def regraded_unrecorded(
    session: AsyncSession, trial_ids: Sequence[UUID]
) -> dict[UUID, str | None]:
    """For each of *trial_ids* a counted regrade replaced, that regrade's stored reason
    when it is scored with no leaderboard record, keyed by the trial it replaced."""
    if not trial_ids:
        return {}
    replacement = sa.orm.aliased(JobSubmission)
    rows = await session.execute(
        sa.select(replacement.retry_of_trial_id, Trial.evaluation_config_unrecorded)
        .join(Trial, Trial.job_id == replacement.job_id)
        .where(
            replacement.retry_of_trial_id.in_(list(trial_ids)),
            replacement.replaces_grade,
            replacement.status == RunStatus.SUCCEEDED,
            replacement.purged_at.is_(None),
            complete_grade(Trial),
            authoritative_trial(Trial),
            trial_outcome() == "scored",
            Trial.evaluation_config_digest.is_(None),
        )
    )
    return {original: reason for original, reason in rows.all() if original}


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


async def regraded_no_answers(
    session: AsyncSession, trial_ids: Sequence[UUID]
) -> set[UUID]:
    """The trials among *trial_ids* whose counted regrade (succeeded, unpurged and
    completely graded, as `authoritative_trial` counts one) scored no answer."""
    if not trial_ids:
        return set()
    replacement = sa.orm.aliased(JobSubmission)
    return set(
        await session.scalars(
            sa.select(replacement.retry_of_trial_id)
            .join(Trial, Trial.job_id == replacement.job_id)
            .where(
                replacement.retry_of_trial_id.in_(list(trial_ids)),
                replacement.replaces_grade,
                replacement.status == RunStatus.SUCCEEDED,
                replacement.purged_at.is_(None),
                complete_grade(Trial),
                authoritative_trial(Trial),
                Trial.harbor_payload[SCORE_REASON_KEY].astext == NO_ANSWER,
            )
        )
    )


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
    outcome = trial_outcome()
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
