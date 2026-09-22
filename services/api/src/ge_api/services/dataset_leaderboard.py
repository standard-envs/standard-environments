"""Complete benchmark rounds assembled from comparable community trials."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetTask,
    Job,
    JobSubmission,
    Trial,
    TrialReward,
)
from ge_api.schemas import DatasetLeaderboardRow, EvaluationConfigurationRead
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.trial_policy import authoritative_trial, completed_graded_run
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal


@dataclass(frozen=True, slots=True)
class DatasetLeaderboard:
    rows: list[DatasetLeaderboardRow]
    total: int
    task_count: int


async def dataset_leaderboard(
    session: AsyncSession,
    principal: Principal,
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
    ordinal = sa.func.row_number().over(
        partition_by=(Trial.evaluation_config_digest, Trial.task_id),
        order_by=(Trial.finished_at, Trial.trial_id),
    )
    eligible = (
        sa.select(
            Trial.evaluation_config_digest.label("config_digest"),
            Trial.evaluation_config.label("config"),
            Trial.task_id.label("task_id"),
            Trial.finished_at.label("finished_at"),
            Trial.cost_usd.label("cost_usd"),
            duration.label("runtime_seconds"),
            TrialReward.value.label("reward"),
            ordinal.label("round_number"),
        )
        .select_from(Trial)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .join(Job, Job.job_id == Trial.job_id)
        .join(
            CanonicalDatasetTask,
            sa.and_(
                CanonicalDatasetTask.dataset_id == dataset_id,
                CanonicalDatasetTask.task_id == Trial.task_id,
                CanonicalDatasetTask.task_digest == Trial.task_digest,
            ),
        )
        .join(
            TrialReward,
            sa.and_(
                TrialReward.trial_id == Trial.trial_id,
                TrialReward.dimension == PREFERRED_REWARD_DIMENSION,
                TrialReward.status == RewardStatus.SCORED,
            ),
        )
        .where(
            authoritative_trial(Trial),
            job_visible_to(principal),
            completed_graded_run(),
            Trial.evaluation_config.is_not(None),
            Trial.evaluation_config_digest.is_not(None),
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
        sa.select(rounds, sa.func.count().over().label("total"))
        .order_by(
            rounds.c.score.desc(),
            rounds.c.completed_at.desc(),
            rounds.c.config_digest,
            rounds.c.round_number,
        )
        .limit(limit)
        .offset(offset)
    )
    rows = []
    mappings = list(result.mappings())
    total = int(mappings[0]["total"]) if mappings else 0
    for row in mappings:
        rows.append(
            DatasetLeaderboardRow(
                configuration=EvaluationConfigurationRead.model_validate(
                    {"digest": row["config_digest"], **row["config"]}
                ),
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
            )
        )
    return DatasetLeaderboard(rows, total, task_count)
