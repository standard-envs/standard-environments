"""A campaign's live cells: each claimed task follows its job and score inside the
commit that changed them, and the campaign's counts are recounted once per drain."""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    Trial,
    TrialOutcome,
)
from ge_api.services.machine_measure_roles import (
    quality_mean,
    task_score_clause,
    trial_machine_role_expression,
)
from ge_api.services.run_group_retries import awaiting_automatic_retry
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

#: A cell's fields, read with the attempts its group owes, for one recompute.
CELL_COLUMNS = (
    CampaignTask.campaign_id,
    CampaignTask.task_id,
    CampaignTask.group_id,
    CampaignTask.state,
    CampaignTask.job_id,
    CampaignTask.trial_id,
    CampaignTask.reward,
    CampaignTask.finished_at,
    CampaignTask.last_failure,
    RunGroup.n_attempts,
)


@dataclass(slots=True)
class _Attempts:
    """What the claiming group has done for one task so far."""

    active: bool = False
    started: bool = False
    cancelled: bool = False
    job_id: UUID | None = None
    #: (finished_at, trial_id, job_id, reward) of each attempt the leaderboard counts.
    scores: list[tuple[datetime, UUID, UUID, float]] = field(default_factory=list)
    #: Why the first uncounted attempt failed, as a fixed label, never error text.
    failure: str | None = None


def _pairs_clause(pairs: Sequence[tuple[UUID, UUID]]) -> sa.ColumnElement[bool]:
    """Executions of these (group, task) pairs, as two array binds of any size."""
    groups = uuid_array(group for group, _ in pairs)
    tasks = uuid_array(task for _, task in pairs)
    return sa.tuple_(
        RunGroupAttemptExecution.group_id, RunGroupAttemptExecution.task_id
    ).in_(sa.select(sa.func.unnest(groups), sa.func.unnest(tasks)))


def _attempt_outcomes(pairs: sa.ColumnElement[bool]) -> sa.Subquery:
    """Authoritative outcomes of these execution pairs, excluding replaced outputs."""
    jobs = (
        sa.select(
            RunGroupAttemptExecution.group_id,
            RunGroupAttemptExecution.task_id,
            RunGroupAttemptExecution.job_id,
        )
        .where(pairs)
        .distinct()
        .subquery()
    )
    replaced = sa.select(RunGroupAttemptExecution.replaces_trial_id).where(
        pairs,
        RunGroupAttemptExecution.replaces_trial_id.is_not(None),
    )
    return (
        sa.select(
            jobs.c.group_id,
            jobs.c.task_id,
            TrialOutcome.trial_id,
            TrialOutcome.job_id,
            TrialOutcome.eligible,
            TrialOutcome.score_reward,
            TrialOutcome.outcome_class,
            TrialOutcome.finished_at,
            TrialOutcome.root_agent_job_id,
            TrialOutcome.root_trial_id,
            Trial.task_id.label("output_task_id"),
            Trial.task_digest,
        )
        .select_from(jobs)
        .join(Trial, Trial.job_id == jobs.c.job_id)
        .join(TrialOutcome, TrialOutcome.root_trial_id == Trial.trial_id)
        .where(TrialOutcome.authoritative, Trial.trial_id.not_in(replaced))
        .subquery()
    )


async def _attempts(
    session: AsyncSession, pairs: Sequence[tuple[UUID, UUID]]
) -> dict[tuple[UUID, UUID], _Attempts]:
    """Each pair's current jobs and its authoritative outcomes, in two reads: a retry
    replaces a slot's job, and a replaced trial never counts."""
    seen: dict[tuple[UUID, UUID], _Attempts] = {}
    current = await session.execute(
        sa.select(
            RunGroupAttemptSlot.group_id,
            RunGroupAttemptSlot.task_id,
            JobSubmission.job_id,
            JobSubmission.status,
            awaiting_automatic_retry().label("awaiting"),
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
        .where(_pairs_clause(pairs))
    )
    for group_id, task_id, job_id, status, awaiting in current:
        attempts = seen.setdefault((group_id, task_id), _Attempts())
        running = status in (RunStatus.PENDING, RunStatus.RUNNING)
        attempts.active = attempts.active or running or bool(awaiting)
        attempts.started = attempts.started or status is not RunStatus.PENDING
        attempts.cancelled = attempts.cancelled or status is RunStatus.CANCELLED
        if attempts.job_id is None or running:
            attempts.job_id = job_id
    counted = _attempt_outcomes(_pairs_clause(pairs))
    outcomes = await session.execute(
        sa.select(
            counted.c.group_id,
            counted.c.task_id,
            counted.c.trial_id,
            counted.c.job_id,
            counted.c.eligible,
            counted.c.score_reward,
            counted.c.outcome_class,
            counted.c.finished_at,
        ).order_by(counted.c.finished_at, counted.c.trial_id)
    )
    for (
        group_id,
        task_id,
        trial_id,
        job_id,
        eligible,
        reward,
        kind,
        finished,
    ) in outcomes:
        attempts = seen.setdefault((group_id, task_id), _Attempts())
        if eligible and reward is not None:
            attempts.scores.append((finished, trial_id, job_id, reward))
        elif attempts.failure is None:
            # A graded trial outside the round cannot fill it, whatever it scored.
            attempts.failure = "not_comparable" if reward is not None else kind
    return seen


def open_cell(now: datetime) -> dict[str, Any]:
    """The columns that put a task back in the pool with nothing of its last holder."""
    return {
        "state": "open",
        "contributor_user_id": None,
        "contributor_ref": None,
        "contributor_label": None,
        "group_id": None,
        "join_key": None,
        "job_id": None,
        "trial_id": None,
        "reward": None,
        "claimed_at": None,
        "finished_at": None,
        "updated_at": now,
    }


def _returned(attempts: _Attempts, now: datetime) -> dict[str, Any]:
    """An open cell with why the task came back."""
    return {
        **open_cell(now),
        "return_count": CampaignTask.return_count + 1,
        "last_failure": attempts.failure
        or ("cancelled" if attempts.cancelled else "failed"),
    }


def _next_cell(cell: Any, attempts: _Attempts, now: datetime) -> dict[str, Any]:
    """What changes on a cell, nothing when it already says so; a recomputation from
    the rows, so a redelivery, a retry or a void all land on the same answer."""
    if attempts.scores and len(attempts.scores) >= cell.n_attempts:
        rewards = [score[3] for score in attempts.scores]
        target: dict[str, Any] = {
            "state": "finished",
            "reward": sum(rewards) / len(rewards),
            "trial_id": attempts.scores[0][1],
            "job_id": attempts.scores[0][2],
            "finished_at": attempts.scores[-1][0],
            "last_failure": None,
        }
    elif attempts.active:
        target = {
            "state": "running"
            if attempts.started or cell.state == "running"
            else "claimed",
            "job_id": attempts.job_id,
        }
    else:
        return _returned(attempts, now)
    changes = {k: v for k, v in target.items() if getattr(cell, k, None) != v}
    return {**changes, "updated_at": now} if changes else {}


async def recompute_cells(session: AsyncSession, cells: Sequence[Any]) -> set[UUID]:
    """Bring *cells* (rows of `CELL_COLUMNS`) up to date, writing only what moved, and
    return their campaigns."""
    pairs = [(cell.group_id, cell.task_id) for cell in cells]
    seen = await _attempts(session, pairs)
    now = datetime.now(UTC)
    for cell in cells:
        attempts = seen.get((cell.group_id, cell.task_id), _Attempts())
        changes = _next_cell(cell, attempts, now)
        if changes:
            await session.execute(
                sa.update(CampaignTask)
                .where(
                    CampaignTask.campaign_id == cell.campaign_id,
                    CampaignTask.task_id == cell.task_id,
                )
                .values(**changes)
            )
    return {cell.campaign_id for cell in cells}


async def follow_jobs(session: AsyncSession, job_ids: Collection[UUID]) -> set[UUID]:
    """Recompute the cells these jobs touch, through a slot's execution, which covers
    retries, or a regrade's agent job; a group that lost the cell finds no row."""
    jobs = uuid_array(job_ids)
    executed = sa.union(
        sa.select(
            RunGroupAttemptExecution.group_id, RunGroupAttemptExecution.task_id
        ).where(RunGroupAttemptExecution.job_id == sa.any_(jobs)),
        sa.select(RunGroupAttemptExecution.group_id, RunGroupAttemptExecution.task_id)
        .join(
            JobSubmission,
            JobSubmission.source_agent_job_id == RunGroupAttemptExecution.job_id,
        )
        .where(JobSubmission.job_id == sa.any_(jobs)),
    ).subquery()
    cells = (
        await session.execute(
            sa.select(*CELL_COLUMNS)
            .join(RunGroup, RunGroup.group_id == CampaignTask.group_id)
            .join(
                executed,
                sa.and_(
                    executed.c.group_id == CampaignTask.group_id,
                    executed.c.task_id == CampaignTask.task_id,
                ),
            )
            .order_by(CampaignTask.campaign_id, CampaignTask.ordinal)
            .with_for_update(of=CampaignTask)
        )
    ).all()
    return await recompute_cells(session, cells) if cells else set()


def _quality_scores(ids: Any) -> sa.Subquery:
    """One raw mean per finished task, usable as quality only when all attempts are."""
    pairs = (
        sa.select(CampaignTask.group_id, CampaignTask.task_id)
        .where(
            CampaignTask.campaign_id == sa.any_(ids), CampaignTask.state == "finished"
        )
        .correlate(None)
    )
    outcomes = _attempt_outcomes(
        sa.tuple_(
            RunGroupAttemptExecution.group_id, RunGroupAttemptExecution.task_id
        ).in_(pairs)
    )
    attempts = (
        sa.select(
            outcomes.c.group_id,
            outcomes.c.task_id,
            trial_machine_role_expression(
                outcomes.c.root_agent_job_id,
                outcomes.c.output_task_id,
                outcomes.c.task_digest,
                root_trial_id=outcomes.c.root_trial_id,
                group_id=outcomes.c.group_id,
            ).label("machine_result_role"),
        )
        .where(outcomes.c.eligible, outcomes.c.score_reward.is_not(None))
        .subquery()
    )
    roles = (
        sa.select(
            attempts.c.group_id,
            attempts.c.task_id,
            sa.func.bool_and(task_score_clause(attempts)).label("task_score"),
        )
        .group_by(attempts.c.group_id, attempts.c.task_id)
        .subquery()
    )
    samples = (
        sa.select(
            CampaignTask.campaign_id,
            CampaignTask.reward,
            sa.case(
                (roles.c.task_score, "task_score"), else_="execution_integrity"
            ).label("machine_result_role"),
        )
        .outerjoin(
            roles,
            sa.and_(
                roles.c.group_id == CampaignTask.group_id,
                roles.c.task_id == CampaignTask.task_id,
            ),
        )
        .where(
            CampaignTask.campaign_id == sa.any_(ids), CampaignTask.state == "finished"
        )
        .subquery()
    )
    return (
        sa.select(samples.c.campaign_id, quality_mean(samples).label("score"))
        .group_by(samples.c.campaign_id)
        .subquery()
    )


async def recount_campaigns(
    session: AsyncSession, campaign_ids: Collection[UUID]
) -> None:
    """Recount *campaign_ids* in one statement, record the first scored digest and
    complete a campaign with no task left; a racing miss is the sweep's to repair."""
    ids = uuid_array(campaign_ids)
    finished = CampaignTask.state == "finished"
    scores = _quality_scores(ids)
    tally = (
        sa.select(
            CampaignTask.campaign_id,
            sa.func.count().filter(finished).label("finished"),
            sa.func.count().filter(CampaignTask.state == "running").label("running"),
            sa.func.count().filter(CampaignTask.state == "claimed").label("claimed"),
            sa.func.count(CampaignTask.contributor_ref.distinct()).label("team"),
            scores.c.score,
        )
        .outerjoin(scores, scores.c.campaign_id == CampaignTask.campaign_id)
        .where(CampaignTask.campaign_id == sa.any_(ids))
        .group_by(CampaignTask.campaign_id, scores.c.score)
        .subquery()
    )
    first_digest = (
        sa.select(TrialOutcome.evaluation_config_digest)
        .join(CampaignTask, CampaignTask.trial_id == TrialOutcome.trial_id)
        .where(CampaignTask.campaign_id == Campaign.campaign_id, finished)
        .order_by(CampaignTask.finished_at, CampaignTask.ordinal)
        .limit(1)
        .scalar_subquery()
    )
    # Review finding shown invalid: a complete campaign stays complete when a regrade
    # reopens a cell. The approved plan keeps it that way, and publishing only adds the
    # model to a group that reads live trials, so the lost score still shows there.
    done = sa.and_(Campaign.status == "open", tally.c.finished >= Campaign.task_total)
    now = datetime.now(UTC)
    await session.execute(
        sa.update(Campaign)
        .where(
            Campaign.campaign_id == tally.c.campaign_id,
            sa.or_(
                done,
                Campaign.finished_count != tally.c.finished,
                Campaign.running_count != tally.c.running,
                Campaign.claimed_count != tally.c.claimed,
                Campaign.contributor_count != tally.c.team,
                Campaign.score_so_far.is_distinct_from(tally.c.score),
                sa.and_(Campaign.config_digest.is_(None), tally.c.finished > 0),
            ),
        )
        .values(
            finished_count=tally.c.finished,
            running_count=tally.c.running,
            claimed_count=tally.c.claimed,
            contributor_count=tally.c.team,
            score_so_far=tally.c.score,
            config_digest=sa.func.coalesce(Campaign.config_digest, first_digest),
            status=sa.case((done, "complete"), else_=Campaign.status),
            completed_at=sa.case((done, now), else_=Campaign.completed_at),
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )


async def follow_queued_jobs(session: AsyncSession, job_ids: Collection[UUID]) -> None:
    """The step `drain` runs after its loop, each half in a savepoint of its own: a
    campaign failure leaves the scores written, and the sweep picks a live cell up."""
    if not job_ids:
        return
    try:
        async with session.begin_nested():
            campaigns = await follow_jobs(session, job_ids)
        if campaigns:
            async with session.begin_nested():
                await recount_campaigns(session, campaigns)
    except Exception as exc:
        logger.warning(
            "campaign cells failed for %d jobs type=%s",
            len(job_ids),
            type(exc).__name__,
        )
