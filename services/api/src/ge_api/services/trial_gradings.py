"""Every grading of one run: the original, replacing regrades and other judges'
gradings, the counted one first, for the trial page's Grades panel."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobSubmission,
    Trial,
    TrialCriterionResult,
    TrialReward,
)
from ge_api.schemas import JudgeSelectorsRead
from ge_api.services.jobs import judge_selectors_for_jobs, regrade_root_trial
from ge_api.services.reward_rules import display_reward, reward_rows, row_of
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.trial_policy import (
    agent_worked,
    authoritative_trial,
    complete_grade,
)
from ge_api.services.visibility import trial_visible_to
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

#: `original`, `replace` (a regrade) or `additional` (another judge, never counted).
GradingPurpose = Literal["original", "replace", "additional"]


@dataclass(frozen=True)
class TrialGrading:
    """One grading of a run: its trial, job, purpose, judge, reward and criteria."""

    #: None while the grading is queued or running, or when it failed before a trial.
    trial_id: UUID | None
    job_id: UUID | None
    purpose: GradingPurpose
    #: Whether this grade is the run's counted score.
    counted: bool
    job_status: str | None
    submitted_at: datetime | None
    judge: JudgeSelectorsRead | None
    reward_dimension: str | None
    reward: float | None
    rewards: list[TrialReward]
    criteria: list[TrialCriterionResult]


async def trial_gradings(
    session: AsyncSession, principal: Principal, trial: Trial
) -> list[TrialGrading]:
    """The run *trial* stands for and every grading of it the viewer may see, the
    counted one first, then the original, then regrades oldest first."""
    root = await regrade_root_trial(session, trial)
    # A replacing regrade counts only once its job succeeded, as `authoritative_trial`
    # keeps the original counted until then.
    settled = sa.or_(
        JobSubmission.retry_of_trial_id.is_(None),
        sa.func.coalesce(JobSubmission.replaces_grade, False).is_(False),
        sa.and_(
            JobSubmission.status == RunStatus.SUCCEEDED,
            JobSubmission.purged_at.is_(None),
        ),
    )
    counted = sa.and_(authoritative_trial(Trial), complete_grade(Trial), settled).label(
        "counted"
    )
    rows = (
        await session.execute(
            sa.select(Trial, JobSubmission, counted)
            .outerjoin(JobSubmission, JobSubmission.job_id == Trial.job_id)
            .where(
                sa.or_(
                    Trial.trial_id == root.trial_id,
                    JobSubmission.retry_of_trial_id == root.trial_id,
                ),
                trial_visible_to(principal),
            )
        )
    ).all()
    # A grading with no trial yet (queued, running, or failed before Harbor) shows by
    # its job's status to whoever may see the job and to the run's owner.
    trialless = list(
        await session.scalars(
            sa.select(JobSubmission)
            .where(
                JobSubmission.retry_of_trial_id == root.trial_id,
                ~sa.exists().where(Trial.job_id == JobSubmission.job_id),
                JobSubmission.purged_at.is_(None),
                sa.or_(
                    job_visible_to(principal),
                    sa.true() if root.submitted_by == principal.user_id else sa.false(),
                ),
            )
            .order_by(JobSubmission.submitted_at, JobSubmission.job_id)
        )
    )
    trial_ids = [row[0].trial_id for row in rows]
    rewards: dict[UUID, list[TrialReward]] = {trial_id: [] for trial_id in trial_ids}
    for reward in await session.scalars(
        sa.select(TrialReward)
        .where(TrialReward.trial_id.in_(trial_ids))
        .order_by(TrialReward.dimension)
    ):
        rewards[reward.trial_id].append(reward)
    criteria: dict[UUID, list[TrialCriterionResult]] = {i: [] for i in trial_ids}
    for criterion in await session.scalars(
        sa.select(TrialCriterionResult)
        .where(TrialCriterionResult.trial_id.in_(trial_ids))
        .order_by(TrialCriterionResult.dimension, TrialCriterionResult.criterion_id)
    ):
        criteria[criterion.trial_id].append(criterion)
    judges = await judge_selectors_for_jobs(
        session,
        [row[1].job_id for row in rows if row[1] is not None]
        + [job.job_id for job in trialless],
    )
    gradings = []
    rules = await reward_rows(session, {row[0].task_id for row in rows})
    for graded, job, is_counted in rows:
        dimension, value = display_reward(
            ((reward.dimension, reward.value) for reward in rewards[graded.trial_id]),
            row_of(rules, graded.task_id),
            agent_name=graded.agent_name,
            worked=agent_worked(graded.harbor_payload, graded.n_output_tokens),
        )
        gradings.append(
            TrialGrading(
                trial_id=graded.trial_id,
                job_id=job.job_id if job is not None else None,
                purpose=(
                    "original"
                    if graded.trial_id == root.trial_id or job is None
                    else cast(GradingPurpose, job.grading_purpose)
                ),
                counted=bool(is_counted),
                job_status=str(job.status) if job is not None else None,
                submitted_at=job.submitted_at if job is not None else None,
                judge=judges.get(job.job_id) if job is not None else None,
                reward_dimension=dimension,
                reward=value,
                rewards=rewards[graded.trial_id],
                criteria=criteria[graded.trial_id],
            )
        )
    gradings.extend(
        TrialGrading(
            trial_id=None,
            job_id=job.job_id,
            purpose=cast(GradingPurpose, job.grading_purpose),
            counted=False,
            job_status=str(job.status),
            submitted_at=job.submitted_at,
            judge=judges.get(job.job_id),
            reward_dimension=None,
            reward=None,
            rewards=[],
            criteria=[],
        )
        for job in trialless
    )
    gradings.sort(
        key=lambda g: (
            not g.counted,
            g.purpose != "original",
            g.submitted_at.timestamp() if g.submitted_at else 0.0,
            str(g.trial_id),
        )
    )
    return gradings
