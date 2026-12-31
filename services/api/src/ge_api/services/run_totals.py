"""Per-configuration run totals read from stored outcomes, for one viewer, so a page
of runs shows the numbers of every run it may see rather than of the rows loaded."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    JobSubmission,
    Trial,
    TrialGrade,
    TrialOutcome,
)
from ge_api.schemas import (
    EvaluationConfigurationRead,
    RunConfigurationTotalRead,
    RunRead,
)
from ge_api.services.dataset_leaderboard import public_team_score
from ge_api.services.imported_runs import import_comparison, scored_import
from ge_api.services.leaderboard_scoring import binary_pass_at_k
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.runs import public_evaluation_configuration
from ge_api.services.score_state import family_states
from ge_api.services.visibility import public_task_trial_clause, trial_visible_to
from ge_core.ports.identity import Principal


@dataclass(frozen=True)
class TaskRunTotals:
    """What one requested task's page shows beside its runs."""

    configurations: list[RunConfigurationTotalRead]
    grade_counts: dict[UUID, int]
    scores_updating: bool
    scores_stale: bool
    individual_trials: frozenset[UUID] = frozenset()
    split_configurations: Mapping[UUID, EvaluationConfigurationRead | None] = field(
        default_factory=dict
    )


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


def _groupable(principal: Principal, public_listing: bool) -> sa.ColumnElement[bool]:
    """A public trial needs public proof outside its submitter's own task history."""
    if public_listing:
        return public_team_score()
    return sa.or_(
        Trial.submitted_by.is_not_distinct_from(principal.user_id),
        ~public_task_trial_clause(),
        public_team_score(),
    )


async def _configuration_totals(
    session: AsyncSession,
    principal: Principal,
    task_ids: Sequence[UUID],
    families: Sequence[tuple[str, str]],
    *,
    public_listing: bool = False,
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
            sa.func.count().filter(TrialOutcome.solved.is_(True)),
            sa.func.max(TrialOutcome.display_reward),
            best,
        )
        .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
        .join(JobSubmission, JobSubmission.job_id == TrialOutcome.job_id)
        .where(
            TrialOutcome.eligible,
            _groupable(principal, public_listing),
            JobSubmission.purged_at.is_(None),
            # The family names the indexed rows; the version narrows within them.
            sa.tuple_(TrialOutcome.task_org, TrialOutcome.task_name).in_(families),
            TrialOutcome.task_id == sa.any_(uuid_array(task_ids)),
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
    return _total_reads(combined)


def _total_reads(
    combined: Mapping[tuple[UUID, str], _Tally],
) -> dict[tuple[UUID, str], RunConfigurationTotalRead]:
    """Each tally as its task version and digest's total, pass@k included."""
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


def _total_keys(row: RunRead) -> list[str]:
    """The digests *row*'s totals are under: its configurations' and its import's."""
    keys = [configuration.digest for configuration in row.evaluation_configurations]
    if row.imported and row.imported.comparison:
        keys.append(row.imported.comparison)
    return keys


async def _import_totals(
    session: AsyncSession,
    principal: Principal,
    task_ids: Sequence[UUID],
    *,
    public_listing: bool,
) -> dict[tuple[UUID, str], RunConfigurationTotalRead]:
    """Totals per task version and import comparison over the viewer's scored imports,
    which `eligible` leaves out as they carry no platform attestation."""
    rows = await session.execute(
        sa.select(
            TrialOutcome.trial_id,
            TrialOutcome.task_id,
            # The trial's own digest, which the row's `comparison` is made from: the
            # outcome's copy can lag it until the next projection.
            Trial.evaluation_config_digest,
            TrialOutcome.authoritative,
            TrialOutcome.outcome_class,
            TrialOutcome.score_reward,
            TrialOutcome.solved,
            TrialOutcome.display_reward,
            JobSubmission.status,
            JobSubmission.imported_history,
        )
        .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
        .join(JobSubmission, JobSubmission.job_id == TrialOutcome.job_id)
        .where(
            JobSubmission.task_id == sa.any_(uuid_array(task_ids)),
            JobSubmission.task_id == TrialOutcome.task_id,
            JobSubmission.imported_history.is_not(None),
            _groupable(principal, public_listing),
            JobSubmission.purged_at.is_(None),
            job_visible_to(principal),
            trial_visible_to(principal),
        )
    )
    combined: dict[tuple[UUID, str], _Tally] = {}
    for row in rows:
        comparison = import_comparison(
            row.imported_history, row.evaluation_config_digest
        )
        if comparison is not None and scored_import(row):
            tally = combined.setdefault((row.task_id, comparison), _Tally())
            tally.add(1, 1, int(row.solved), row.display_reward, row.trial_id)
    return _total_reads(combined)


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
            TrialOutcome.trial_id == sa.any_(uuid_array(trial_ids)),
            job_visible_to(principal),
            trial_visible_to(principal),
        )
        .group_by(TrialOutcome.trial_id)
        .having(count > 1)
    )
    return dict(rows.tuples().all())


async def task_run_totals(
    session: AsyncSession,
    principal: Principal,
    pages: Mapping[UUID, Sequence[RunRead]],
    *,
    public_listing: bool = False,
) -> dict[UUID, TaskRunTotals]:
    """Totals, grade counts and projection state for each requested task's page."""
    rows = [row for page in pages.values() for row in page]
    # Review (gitar, PR 1137): no rows means the live run list found no completed run,
    # so there is no number an "updating" hint could qualify; empty pages read nothing.
    if not rows:
        return {task_id: TaskRunTotals([], {}, False, False) for task_id in pages}
    versions = list({row.task_id for row in rows if row.task_id is not None})
    families = list(
        {
            (row.task_org, row.task_name)
            for row in rows
            if row.task_org is not None and row.task_name is not None
        }
    )
    trial_ids = [trial_id for row in rows for trial_id in row.trial_ids]
    states = await family_states(
        session, [task_id for task_id in pages if pages[task_id]]
    )
    totals = await _configuration_totals(
        session, principal, versions, families, public_listing=public_listing
    )
    individual: frozenset[UUID] = frozenset()
    split_configs: dict[UUID, EvaluationConfigurationRead | None] = {}
    if trial_ids:
        # Keep visible history separate even when no eligible total exists.
        individual = frozenset(
            await session.scalars(
                sa.select(Trial.trial_id).where(
                    Trial.trial_id == sa.any_(uuid_array(trial_ids)),
                    ~_groupable(principal, public_listing),
                )
            )
        )
        # A run lists distinct configurations without mapping them to its trials.
        split_ids = [
            trial
            for row in rows
            if len(row.trial_ids) > 1 and not individual.isdisjoint(row.trial_ids)
            for trial in row.trial_ids
        ]
        if split_ids:
            configs = await session.execute(
                sa.select(
                    Trial.trial_id,
                    Trial.evaluation_config_digest,
                    Trial.evaluation_config,
                ).where(
                    Trial.trial_id == sa.any_(uuid_array(split_ids)),
                    trial_visible_to(principal),
                )
            )
            split_configs = {
                trial: public_evaluation_configuration(digest, document)
                for trial, digest, document in configs
            }
    compared = {
        row.task_id
        for row in rows
        if row.task_id is not None and row.imported and row.imported.comparison
    }
    if compared:
        # Review (local, STA-1077): no import key can replace a hosted one. Both are
        # SHA-256 of a document, and only an import's has `executed` and `grader`.
        totals |= await _import_totals(
            session, principal, sorted(compared), public_listing=public_listing
        )
    grades = await _grade_counts(session, principal, trial_ids) if trial_ids else {}
    result: dict[UUID, TaskRunTotals] = {}
    for task_id, page in pages.items():
        keys = dict.fromkeys(
            (row.task_id, digest)
            for row in page
            if row.task_id is not None
            for digest in _total_keys(row)
        )
        queued, stale = states.get(task_id, (False, False))
        listed = {trial for row in page for trial in row.trial_ids}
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
            individual_trials=individual.intersection(listed),
            split_configurations={
                t: split_configs[t] for t in listed if t in split_configs
            },
        )
    return result
