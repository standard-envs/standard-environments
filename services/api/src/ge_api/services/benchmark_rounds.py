"""A custom benchmark's rounds side by side: each run group over it is a round, each
evaluation config a column, each task (by `org/name`) a row, best marked."""

from __future__ import annotations

from collections import defaultdict
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptSlot,
    RunGroupTask,
    Task,
    Trial,
    TrialReward,
)
from ge_api.schemas import (
    BenchmarkRoundCellRead,
    BenchmarkRoundColumnRead,
    BenchmarkRoundRead,
    BenchmarkRoundsRead,
    BenchmarkRoundTaskRead,
    JudgeSelectorsRead,
)
from ge_api.services.custom_benchmarks import load_owned
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_api.services.run_group_reruns import unsettled_groups
from ge_api.services.trial_policy import authoritative_trial
from ge_core.ports.identity import Principal

#: Rounds one read lines up, newest first.
MAX_ROUNDS = 20
#: Task rows one round returns, in run order; its column means still cover every task.
MAX_ROUND_TASKS = 200


async def benchmark_rounds(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    limit: int = MAX_ROUNDS,
) -> BenchmarkRoundsRead:
    """The newest *limit* run groups over the caller's benchmark that the caller may
    read, each config's cells and means aggregated in SQL, its task rows capped."""
    await load_owned(session, principal, benchmark_id)
    visible = (
        sa.true() if principal.is_admin else RunGroup.submitted_by == principal.user_id
    )
    groups = list(
        await session.scalars(
            sa.select(RunGroup)
            .where(RunGroup.custom_benchmark_id == benchmark_id, visible)
            .order_by(RunGroup.created_at.desc(), RunGroup.group_id)
            .limit(limit)
        )
    )
    group_ids = [group.group_id for group in groups]
    ranked = _ranked(group_ids)
    tasks: dict[UUID, list[BenchmarkRoundTaskRead]] = defaultdict(list)
    totals: dict[UUID, int] = {}
    for group_id, task_id, org, name, version, digest, total in await session.execute(
        sa.select(
            ranked.c.group_id,
            Task.task_id,
            Task.org,
            Task.name,
            Task.version,
            Task.digest,
            ranked.c.total,
        )
        .join(Task, Task.task_id == ranked.c.task_id)
        .where(ranked.c.position <= MAX_ROUND_TASKS)
        .order_by(ranked.c.group_id, ranked.c.position)
    ):
        totals[group_id] = total
        tasks[group_id].append(
            BenchmarkRoundTaskRead(
                key=f"{org}/{name}", task_id=task_id, version=version, digest=digest
            )
        )
    cells = _cells(group_ids)
    # Only each round's own listed tasks' cells leave the database.
    shown: dict[UUID, list[Any]] = defaultdict(list)
    for row in await session.execute(
        sa.select(cells)
        .join(
            ranked,
            sa.and_(
                ranked.c.group_id == cells.c.group_id,
                ranked.c.task_id == cells.c.task_id,
            ),
        )
        .where(ranked.c.position <= MAX_ROUND_TASKS)
    ):
        shown[row.group_id].append(row)
    # A column's mean and scored-task count span every task, summed where they live.
    summaries: dict[UUID, dict[str, tuple[float, int]]] = defaultdict(dict)
    for group_id, digest, mean, scored in await session.execute(
        sa.select(
            cells.c.group_id,
            cells.c.config_digest,
            sa.func.avg(cells.c.mean_reward),
            sa.func.count(cells.c.mean_reward),
        ).group_by(cells.c.group_id, cells.c.config_digest)
    ):
        if scored:
            summaries[group_id][digest] = (float(mean), scored)
    configs: dict[UUID, dict[str, dict[str, Any]]] = defaultdict(dict)
    for group_id, digest, config in await session.execute(_configs(group_ids)):
        configs[group_id][digest] = config or {}
    running = await unsettled_groups(session, group_ids)
    return BenchmarkRoundsRead(
        benchmark_id=benchmark_id,
        rounds=[
            _round(
                group,
                group.group_id in running,
                tasks[group.group_id],
                totals.get(group.group_id, 0),
                configs[group.group_id],
                shown[group.group_id],
                summaries[group.group_id],
            )
            for group in groups
        ],
    )


def _ranked(group_ids: list[UUID]) -> sa.Subquery:
    """Each group's tasks with their place in run order and the group's task total."""
    return (
        sa.select(
            RunGroupTask.group_id,
            RunGroupTask.task_id,
            sa.func.row_number()
            .over(partition_by=RunGroupTask.group_id, order_by=RunGroupTask.ordinal)
            .label("position"),
            sa.func.count().over(partition_by=RunGroupTask.group_id).label("total"),
        )
        .where(RunGroupTask.group_id.in_(group_ids))
        .subquery()
    )


def _trials(group_ids: list[UUID]) -> sa.Subquery:
    """Each authoritative trial a group's current executions ran, with its reward as
    `pick_reward` reads it: the primary dimension, else the highest scored one."""
    reward = (
        sa.select(
            TrialReward.trial_id,
            sa.func.coalesce(
                sa.func.max(TrialReward.value).filter(
                    TrialReward.dimension == PREFERRED_REWARD_DIMENSION
                ),
                sa.func.max(TrialReward.value),
            ).label("reward"),
        )
        .group_by(TrialReward.trial_id)
        .subquery()
    )
    return (
        sa.select(
            RunGroupAttemptSlot.group_id,
            Trial.trial_id,
            Trial.task_id,
            Trial.evaluation_config_digest.label("config_digest"),
            reward.c.reward,
        )
        .join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .join(Trial, Trial.job_id == RunGroupAttemptCurrentExecution.job_id)
        # Only the tasks the group ran, so a stray trial never makes a row.
        .join(
            RunGroupTask,
            sa.and_(
                RunGroupTask.group_id == RunGroupAttemptSlot.group_id,
                RunGroupTask.task_id == Trial.task_id,
            ),
        )
        .outerjoin(reward, reward.c.trial_id == Trial.trial_id)
        .where(
            RunGroupAttemptSlot.group_id.in_(group_ids),
            Trial.evaluation_config_digest.is_not(None),
            authoritative_trial(Trial),
        )
        .distinct()
        .subquery()
    )


def _cells(group_ids: list[UUID]) -> sa.Subquery:
    """Per group, task version and config: the mean scored reward (null when nothing
    scored), the scored trials, and the trials that scored nothing."""
    trials = _trials(group_ids)
    return (
        sa.select(
            trials.c.group_id,
            trials.c.task_id,
            trials.c.config_digest,
            sa.func.avg(trials.c.reward).label("mean_reward"),
            sa.func.count(trials.c.reward).label("trial_count"),
            (sa.func.count() - sa.func.count(trials.c.reward)).label("error_count"),
        )
        .group_by(trials.c.group_id, trials.c.task_id, trials.c.config_digest)
        .subquery()
    )


def _configs(group_ids: list[UUID]) -> sa.Select[Any]:
    """One recorded evaluation config per group and config digest, for its labels."""
    return (
        sa.select(
            RunGroupAttemptSlot.group_id,
            Trial.evaluation_config_digest,
            Trial.evaluation_config,
        )
        .join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .join(Trial, Trial.job_id == RunGroupAttemptCurrentExecution.job_id)
        .where(
            RunGroupAttemptSlot.group_id.in_(group_ids),
            Trial.evaluation_config_digest.is_not(None),
        )
        .distinct(RunGroupAttemptSlot.group_id, Trial.evaluation_config_digest)
        .order_by(RunGroupAttemptSlot.group_id, Trial.evaluation_config_digest)
    )


def _round(
    group: RunGroup,
    running: bool,
    tasks: list[BenchmarkRoundTaskRead],
    task_total: int,
    configs: dict[str, dict[str, Any]],
    shown: list[Any],
    summaries: dict[str, tuple[float, int]],
) -> BenchmarkRoundRead:
    """One group's columns and its *shown* tasks' cells, the best of each marked;
    *summaries* is each config's mean and scored-task count over every task."""
    means = {digest: mean for digest, (mean, _) in summaries.items()}
    counts = {digest: scored for digest, (_, scored) in summaries.items()}
    most = max(counts.values(), default=0)
    # A config that scored fewer tasks cannot be best: its mean skips the ones it lost.
    best_mean = max(
        (mean for digest, mean in means.items() if counts[digest] == most),
        default=None,
    )
    best_cells: dict[UUID, float] = {}
    for row in shown:
        if row.trial_count:
            best_cells[row.task_id] = max(
                best_cells.get(row.task_id, float(row.mean_reward)),
                float(row.mean_reward),
            )
    return BenchmarkRoundRead(
        group_id=group.group_id,
        created_at=group.created_at,
        running=running,
        task_count=task_total,
        tasks=tasks,
        columns=[
            _column(digest, config).model_copy(
                update={
                    "mean_reward": means.get(digest),
                    "scored_task_count": counts.get(digest, 0),
                    "best": best_mean is not None
                    and counts.get(digest) == most
                    and means.get(digest) == best_mean,
                }
            )
            for digest, config in sorted(
                configs.items(), key=lambda item: _column_order(_column(*item))
            )
        ],
        cells=[
            BenchmarkRoundCellRead(
                task_id=row.task_id,
                config_digest=row.config_digest,
                mean_reward=float(row.mean_reward) if row.trial_count else None,
                trial_count=row.trial_count,
                error_count=row.error_count,
                best=bool(row.trial_count)
                and float(row.mean_reward) == best_cells[row.task_id],
            )
            for row in sorted(
                shown, key=lambda row: (str(row.task_id), row.config_digest)
            )
        ],
    )


def _column(digest: str, config: dict[str, Any]) -> BenchmarkRoundColumnRead:
    """A column's label fields from the evaluation config its trials recorded."""
    judge = config.get("judge")
    return BenchmarkRoundColumnRead(
        config_digest=digest,
        harness=str(config.get("harness") or "unknown"),
        harness_version=config.get("harness_version"),
        model_name=config.get("model_name"),
        reasoning_effort=config.get("reasoning_effort"),
        judge=(
            JudgeSelectorsRead(
                backend=str(judge.get("backend")),
                model=judge.get("model"),
                effort=judge.get("effort"),
            )
            if isinstance(judge, dict) and judge.get("backend")
            else None
        ),
    )


def _column_order(column: BenchmarkRoundColumnRead) -> tuple[str, str, str]:
    """Columns by harness, then model, then effort, so rounds line up the same way."""
    return (
        column.harness,
        column.model_name or "",
        column.reasoning_effort or "",
    )
