"""Per-configuration run totals read from stored outcomes, for one viewer, so a page
of runs shows the numbers of every run it may see rather than of the rows loaded."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobSubmission,
    ScoreRefreshQueue,
    ScoreRefreshState,
    Task,
    Trial,
    TrialGrade,
    TrialOutcome,
)
from ge_api.schemas import RunConfigurationTotalRead
from ge_api.services.leaderboard_scoring import binary_pass_at_k
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.runs import RunRow, public_evaluation_configuration
from ge_api.services.visibility import trial_visible_to
from ge_core.ports.identity import Principal


@dataclass(frozen=True)
class TaskRunTotals:
    """What one requested task's page shows beside its runs."""

    configurations: list[RunConfigurationTotalRead]
    grade_counts: dict[UUID, int]
    scores_updating: bool
    scores_stale: bool


@dataclass
class _Tally:
    """Running totals of the stored digests that share one public digest."""

    trials: int = 0
    graded: int = 0
    successes: int = 0
    best_reward: float | None = None
    best_trial_id: UUID | None = None

    def add(
        self,
        trials: int,
        graded: int,
        successes: int,
        top: float | None,
        top_id: UUID | None,
    ) -> None:
        """Fold one stored digest in; a tie on the best grade goes to the lower id."""
        self.trials += trials
        self.graded += graded
        self.successes += successes
        if top is not None and (
            self.best_reward is None
            or top > self.best_reward
            or (top == self.best_reward and str(top_id) < str(self.best_trial_id))
        ):
            self.best_reward, self.best_trial_id = top, top_id


def _uuids(ids: Sequence[UUID]) -> sa.BindParameter[list[UUID]]:
    """One array bind, so a large page never nears asyncpg's parameter limit."""
    return sa.literal(list(ids), sa.ARRAY(sa.Uuid))


async def _configuration_totals(
    session: AsyncSession,
    principal: Principal,
    task_ids: Sequence[UUID],
    families: Sequence[tuple[str, str]],
) -> dict[tuple[UUID, str], RunConfigurationTotalRead]:
    """Totals per task version and public digest over eligible visible outcomes."""
    best = sa.func.array_agg(
        aggregate_order_by(
            TrialOutcome.trial_id,
            TrialOutcome.display_reward.desc().nullslast(),
            sa.cast(TrialOutcome.trial_id, sa.Text),
        )
    )[1]
    rows = await session.execute(
        sa.select(
            TrialOutcome.task_id,
            TrialOutcome.evaluation_config_digest,
            Trial.evaluation_config,
            sa.func.count(),
            sa.func.count(TrialOutcome.score_reward),
            sa.func.count().filter(TrialOutcome.score_reward >= 1),
            sa.func.max(TrialOutcome.display_reward),
            best,
        )
        .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
        .join(JobSubmission, JobSubmission.job_id == TrialOutcome.job_id)
        .where(
            TrialOutcome.eligible,
            # The family names the indexed rows; the version narrows within them.
            sa.tuple_(TrialOutcome.task_org, TrialOutcome.task_name).in_(families),
            TrialOutcome.task_id == sa.any_(_uuids(task_ids)),
            # The run list files a run under its job's task, so only those runs count.
            JobSubmission.task_id == TrialOutcome.task_id,
            TrialOutcome.evaluation_config_digest.is_not(None),
            job_visible_to(principal),
            trial_visible_to(principal),
        )
        .group_by(
            TrialOutcome.task_id,
            TrialOutcome.evaluation_config_digest,
            Trial.evaluation_config,
        )
    )
    # Several stored digests can share one public digest; their counts add up.
    combined: dict[tuple[UUID, str], _Tally] = {}
    for task_id, digest, document, trials, graded, successes, top, top_id in rows:
        configuration = public_evaluation_configuration(digest, document)
        if configuration is not None:
            tally = combined.setdefault((task_id, configuration.digest), _Tally())
            tally.add(trials, graded, successes, top, top_id)
    return {
        key: RunConfigurationTotalRead(
            task_id=key[0],
            configuration_digest=key[1],
            trial_count=tally.trials,
            graded_count=tally.graded,
            success_count=tally.successes,
            best_reward=tally.best_reward,
            best_trial_id=tally.best_trial_id,
            pass_at_k=binary_pass_at_k(
                [[True] * tally.successes + [False] * (tally.graded - tally.successes)],
                include_pass_at_1=True,
            )
            if tally.graded
            else {},
        )
        for key, tally in combined.items()
    }


async def _grade_counts(
    session: AsyncSession, principal: Principal, trial_ids: Sequence[UUID]
) -> dict[UUID, int]:
    """How many grades the viewer may see on each listed trial's run, where more
    than one; a grade from a job the viewer cannot read is not counted."""
    count = sa.func.count(TrialGrade.grade_trial_id)
    rows = await session.execute(
        sa.select(TrialOutcome.trial_id, count)
        .join(TrialGrade, TrialGrade.run_trial_id == TrialOutcome.root_trial_id)
        .join(Trial, Trial.trial_id == TrialGrade.grade_trial_id)
        .join(JobSubmission, JobSubmission.job_id == TrialGrade.grading_job_id)
        .where(
            TrialOutcome.trial_id == sa.any_(_uuids(trial_ids)),
            job_visible_to(principal),
            trial_visible_to(principal),
        )
        .group_by(TrialOutcome.trial_id)
        .having(count > 1)
    )
    return dict(rows.tuples().all())


async def _family_states(
    session: AsyncSession, task_ids: Sequence[UUID]
) -> dict[UUID, tuple[bool, bool]]:
    """Per requested task, whether its family is queued and whether it last failed."""
    family = sa.and_(
        ScoreRefreshQueue.task_org == Task.org,
        ScoreRefreshQueue.task_name == Task.name,
    )
    failed = sa.and_(
        ScoreRefreshState.task_org == Task.org,
        ScoreRefreshState.task_name == Task.name,
        ScoreRefreshState.failed_at.is_not(None),
    )
    rows = await session.execute(
        sa.select(
            Task.task_id,
            sa.exists().where(family),
            sa.exists().where(failed),
        ).where(Task.task_id == sa.any_(_uuids(task_ids)))
    )
    return {task_id: (queued, stale) for task_id, queued, stale in rows}


async def task_run_totals(
    session: AsyncSession,
    principal: Principal,
    pages: Mapping[UUID, Sequence[RunRow]],
) -> dict[UUID, TaskRunTotals]:
    """Totals, grade counts and projection state for each requested task's page."""
    rows = [row for page in pages.values() for row in page]
    # Review (gitar, PR 1137): no rows means the live run list found no completed run,
    # so there is no number an "updating" hint could qualify; empty pages read nothing.
    if not rows:
        return {task_id: TaskRunTotals([], {}, False, False) for task_id in pages}
    versions = list({row.task.task_id for row in rows if row.task is not None})
    families = list({(row.task.org, row.task.name) for row in rows if row.task})
    trial_ids = [trial_id for row in rows for trial_id in row.trial_ids]
    totals = await _configuration_totals(session, principal, versions, families)
    grades = await _grade_counts(session, principal, trial_ids) if trial_ids else {}
    states = await _family_states(
        session, [task_id for task_id in pages if pages[task_id]]
    )
    result: dict[UUID, TaskRunTotals] = {}
    for task_id, page in pages.items():
        keys = dict.fromkeys(
            (row.task.task_id, configuration.digest)
            for row in page
            if row.task is not None
            for configuration in row.evaluation_configurations
        )
        queued, stale = states.get(task_id, (False, False))
        result[task_id] = TaskRunTotals(
            configurations=[totals[key] for key in keys if key in totals],
            grade_counts={
                trial_id: grades[trial_id]
                for row in page
                for trial_id in row.trial_ids
                if trial_id in grades
            },
            scores_updating=queued,
            scores_stale=stale,
        )
    return result
