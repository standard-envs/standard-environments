"""A custom benchmark's rounds side by side: each run group over it is a round, each
evaluation config a column, each task (by `org/name`) a row, best marked."""

from __future__ import annotations

from collections import Counter, defaultdict
from statistics import fmean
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
from ge_api.services.runs import trial_reward_summaries
from ge_api.services.trial_policy import authoritative_trial
from ge_core.ports.identity import Principal

#: Rounds one read lines up, newest first.
MAX_ROUNDS = 20


async def benchmark_rounds(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    limit: int = MAX_ROUNDS,
) -> BenchmarkRoundsRead:
    """The newest *limit* run groups over the caller's benchmark, each with one column
    per evaluation config its scored trials carry, and each task's mean reward."""
    await load_owned(session, principal, benchmark_id)
    groups = list(
        await session.scalars(
            sa.select(RunGroup)
            .where(RunGroup.custom_benchmark_id == benchmark_id)
            .order_by(RunGroup.created_at.desc(), RunGroup.group_id)
            .limit(limit)
        )
    )
    group_ids = [group.group_id for group in groups]
    tasks: dict[UUID, list[BenchmarkRoundTaskRead]] = defaultdict(list)
    for group_id, task_id, org, name, version, digest in await session.execute(
        sa.select(
            RunGroupTask.group_id,
            Task.task_id,
            Task.org,
            Task.name,
            Task.version,
            Task.digest,
        )
        .join(Task, Task.task_id == RunGroupTask.task_id)
        .where(RunGroupTask.group_id.in_(group_ids))
        .order_by(RunGroupTask.group_id, RunGroupTask.ordinal)
    ):
        tasks[group_id].append(
            BenchmarkRoundTaskRead(
                key=f"{org}/{name}", task_id=task_id, version=version, digest=digest
            )
        )
    trials = (
        await session.execute(
            sa.select(
                RunGroupAttemptSlot.group_id,
                Trial.trial_id,
                Trial.task_id,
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
                authoritative_trial(Trial),
            )
            .distinct()
        )
    ).all()
    rewards = await trial_reward_summaries(session, [row.trial_id for row in trials])
    by_group: dict[UUID, list[Any]] = defaultdict(list)
    for row in trials:
        by_group[row.group_id].append(row)
    return BenchmarkRoundsRead(
        benchmark_id=benchmark_id,
        rounds=[
            _round(group, tasks[group.group_id], by_group[group.group_id], rewards)
            for group in groups
        ],
    )


def _round(
    group: RunGroup,
    tasks: list[BenchmarkRoundTaskRead],
    trials: list[Any],
    rewards: dict[UUID, tuple[str | None, float | None]],
) -> BenchmarkRoundRead:
    """One group's columns, cells and column means, the best of each marked."""
    keys = {task.task_id: task.key for task in tasks}
    columns: dict[str, BenchmarkRoundColumnRead] = {}
    scores: dict[tuple[str, str], list[float]] = defaultdict(list)
    for row in trials:
        digest = row.evaluation_config_digest
        columns.setdefault(digest, _column(digest, row.evaluation_config or {}))
        reward = rewards.get(row.trial_id, (None, None))[1]
        key = keys.get(row.task_id)
        if reward is not None and key is not None:
            scores[(key, digest)].append(reward)
    cells = [
        BenchmarkRoundCellRead(
            task_key=key,
            config_digest=digest,
            mean_reward=fmean(values),
            trial_count=len(values),
        )
        for (key, digest), values in sorted(scores.items())
    ]
    best_cells: dict[str, float] = {}
    for cell in cells:
        best_cells[cell.task_key] = max(
            best_cells.get(cell.task_key, cell.mean_reward), cell.mean_reward
        )
    means = {
        digest: fmean(
            cell.mean_reward for cell in cells if cell.config_digest == digest
        )
        for digest in {cell.config_digest for cell in cells}
    }
    scored = Counter(cell.config_digest for cell in cells)
    most = max(scored.values(), default=0)
    # A config that scored fewer tasks cannot be best: its mean skips the ones it lost.
    best_mean = max(
        (mean for digest, mean in means.items() if scored[digest] == most),
        default=None,
    )
    return BenchmarkRoundRead(
        group_id=group.group_id,
        created_at=group.created_at,
        tasks=tasks,
        columns=[
            column.model_copy(
                update={
                    "mean_reward": means.get(digest),
                    "scored_task_count": scored[digest],
                    "best": best_mean is not None
                    and scored[digest] == most
                    and means.get(digest) == best_mean,
                }
            )
            for digest, column in sorted(
                columns.items(), key=lambda item: _column_order(item[1])
            )
        ],
        cells=[
            cell.model_copy(
                update={"best": cell.mean_reward == best_cells[cell.task_key]}
            )
            for cell in cells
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
