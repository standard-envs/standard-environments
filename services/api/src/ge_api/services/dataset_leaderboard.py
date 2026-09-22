"""Complete benchmark rounds assembled from comparable community trials."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CLI_TASK_RUN,
    CanonicalDatasetTask,
    CliJobImport,
    Job,
    JobSubmission,
    Trial,
    TrialReward,
)
from ge_api.schemas import DatasetLeaderboardRow, EvaluationConfigurationRead
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.trial_policy import authoritative_trial, completed_graded_run
from ge_api.services.visibility import public_task_trial_clause
from ge_core.models.trial import RewardStatus


@dataclass(frozen=True, slots=True)
class DatasetLeaderboard:
    rows: list[DatasetLeaderboardRow]
    total: int
    task_count: int


async def dataset_leaderboard(
    session: AsyncSession,
    dataset_id: UUID,
    *,
    limit: int,
    offset: int,
) -> DatasetLeaderboard:
    """Rank complete rounds; unknown cost/runtime reduce coverage, not eligibility."""
    task_count = int(
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == dataset_id)
        )
        or 0
    )
    if task_count == 0:
        return DatasetLeaderboard([], 0, 0)

    duration = sa.extract("epoch", Trial.finished_at - Trial.started_at)
    dataset_trials = (
        sa.select(
            Trial.trial_id,
            JobSubmission.retry_of_trial_id.label("parent_trial_id"),
        )
        .select_from(Trial)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .join(
            CanonicalDatasetTask,
            sa.and_(
                CanonicalDatasetTask.dataset_id == dataset_id,
                CanonicalDatasetTask.task_id == Trial.task_id,
                CanonicalDatasetTask.task_digest == Trial.task_digest,
            ),
        )
        .where(JobSubmission.kind == HARBOR_RUN_KIND)
        .cte("dataset_trials")
    )
    lineage = sa.select(
        dataset_trials.c.trial_id.label("leaf_trial_id"),
        dataset_trials.c.trial_id.label("lineage_trial_id"),
        dataset_trials.c.parent_trial_id,
    ).cte("regrade_lineage", recursive=True)
    parent = dataset_trials.alias("lineage_parent")
    # UNION (rather than UNION ALL) makes malformed historical cycles converge.
    lineage = lineage.union(
        sa.select(
            lineage.c.leaf_trial_id,
            parent.c.trial_id,
            parent.c.parent_trial_id,
        )
        .join(parent, parent.c.trial_id == lineage.c.parent_trial_id)
    )
    roots = (
        sa.select(
            lineage.c.leaf_trial_id,
            lineage.c.lineage_trial_id.label("root_trial_id"),
        )
        .where(lineage.c.parent_trial_id.is_(None))
        .cte("regrade_roots")
    )
    attempt_counts = (
        sa.select(
            roots.c.root_trial_id,
            sa.func.count().label("attempt_count"),
        )
        .group_by(roots.c.root_trial_id)
        .cte("regrade_attempt_counts")
    )
    imported = sa.exists().where(
        CliJobImport.job_id == Trial.job_id,
        CliJobImport.source_trial_id == Trial.trial_id,
        CliJobImport.canonical_task_id == Trial.task_id,
        CliJobImport.projection_kind == CLI_TASK_RUN,
    )
    ordinal = sa.func.row_number().over(
        partition_by=(Trial.evaluation_config_digest, Trial.task_id),
        order_by=(Trial.finished_at, Trial.trial_id),
    )
    numbered = (
        sa.select(
            Trial.trial_id,
            Trial.evaluation_config_digest.label("config_digest"),
            Trial.evaluation_config.label("config"),
            Trial.task_id.label("task_id"),
            ordinal.label("round_number"),
        )
        .select_from(Trial)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .join(
            CanonicalDatasetTask,
            sa.and_(
                CanonicalDatasetTask.dataset_id == dataset_id,
                CanonicalDatasetTask.task_id == Trial.task_id,
                CanonicalDatasetTask.task_digest == Trial.task_digest,
            ),
        )
        .where(
            authoritative_trial(Trial),
            public_task_trial_clause(),
            JobSubmission.kind == HARBOR_RUN_KIND,
            Trial.evaluation_config.is_not(None),
            Trial.evaluation_config_digest.is_not(None),
        )
        .cte("numbered_community_trials")
    )
    eligible = (
        sa.select(
            numbered.c.config_digest,
            numbered.c.config,
            numbered.c.task_id,
            Trial.finished_at.label("finished_at"),
            Trial.cost_usd.label("cost_usd"),
            duration.label("runtime_seconds"),
            TrialReward.value.label("reward"),
            attempt_counts.c.attempt_count,
            sa.cast(imported, sa.Integer).label("is_imported"),
            numbered.c.round_number,
        )
        .select_from(numbered)
        .join(Trial, Trial.trial_id == numbered.c.trial_id)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .join(Job, Job.job_id == Trial.job_id)
        .join(roots, roots.c.leaf_trial_id == Trial.trial_id)
        .join(attempt_counts, attempt_counts.c.root_trial_id == roots.c.root_trial_id)
        .join(
            TrialReward,
            sa.and_(
                TrialReward.trial_id == Trial.trial_id,
                TrialReward.dimension == PREFERRED_REWARD_DIMENSION,
                TrialReward.status == RewardStatus.SCORED,
            ),
        )
        .where(
            completed_graded_run(),
        )
        .cte("eligible_community_trials")
    )
    rounds = (
        sa.select(
            eligible.c.config_digest,
            eligible.c.config,
            eligible.c.round_number,
            sa.func.avg(eligible.c.reward).label("score"),
            sa.func.max(eligible.c.finished_at).label("completed_at"),
            sa.func.count().label("covered_tasks"),
            sa.func.sum(eligible.c.cost_usd).label("cost_usd"),
            sa.func.count(eligible.c.cost_usd).label("cost_covered_tasks"),
            sa.func.sum(eligible.c.runtime_seconds).label("runtime_seconds"),
            sa.func.count(eligible.c.runtime_seconds).label("runtime_covered_tasks"),
            sa.func.sum(eligible.c.attempt_count).label("attempt_count"),
            sa.func.sum(eligible.c.is_imported).label("imported_task_count"),
        )
        .group_by(
            eligible.c.config_digest,
            eligible.c.config,
            eligible.c.round_number,
        )
        .having(sa.func.count() == task_count)
        .cte("complete_community_rounds")
    )
    result = await session.execute(
        sa.select(rounds)
        .order_by(
            rounds.c.score.desc(),
            rounds.c.completed_at.desc(),
            rounds.c.config_digest,
            rounds.c.round_number,
        )
    )
    valid_rows: list[tuple[RowMapping, EvaluationConfigurationRead]] = []
    for row in result.mappings():
        try:
            configuration = EvaluationConfigurationRead.model_validate(
                {"digest": row["config_digest"], **row["config"]}
            )
        except (TypeError, ValueError):
            continue
        valid_rows.append((row, configuration))

    rows = []
    for row, configuration in valid_rows[offset : offset + limit]:
        rows.append(
            DatasetLeaderboardRow(
                configuration=configuration,
                round_number=row["round_number"],
                score=float(row["score"]),
                completed_at=row["completed_at"],
                task_count=task_count,
                cost_usd=(
                    float(row["cost_usd"]) if row["cost_covered_tasks"] else None
                ),
                cost_covered_tasks=row["cost_covered_tasks"],
                runtime_seconds=(
                    float(row["runtime_seconds"])
                    if row["runtime_covered_tasks"]
                    else None
                ),
                runtime_covered_tasks=row["runtime_covered_tasks"],
                attempt_count=row["attempt_count"],
                imported_task_count=row["imported_task_count"],
            )
        )
    return DatasetLeaderboard(rows, len(valid_rows), task_count)
