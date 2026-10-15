"""Persist task selection without changing benchmark membership or run evidence."""

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, Task
from ge_api.leaderboard_budget import ReadBudget
from ge_api.schemas import (
    BenchmarkLeaderboardSettings,
    BenchmarkLeaderboardSettingsWrite,
    BenchmarkLeaderboardTask,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
)
from ge_api.services.run_groups import (
    canonical_run_group_digest,
    retain_benchmark_snapshot,
)


def selected_members(
    members: dict[str, str], task_ids: list[UUID] | None
) -> dict[str, str]:
    """Apply explicit membership without treating an empty intersection as all tasks."""
    selected = None if task_ids is None else {str(task) for task in task_ids}
    return {
        task: digest
        for task, digest in members.items()
        if selected is None or task in selected
    }


async def read_settings(
    session: AsyncSession, benchmark: CustomBenchmark
) -> BenchmarkLeaderboardSettings:
    """Return bounded task choices and a membership/selection concurrency token."""
    records = await ReadBudget().read(
        session,
        sa.select(
            CustomBenchmarkTask.task_id, CustomBenchmarkTask.task_digest, Task.name
        )
        .join(Task, Task.task_id == CustomBenchmarkTask.task_id)
        .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
        .order_by(CustomBenchmarkTask.ordinal),
    )
    tasks = [
        BenchmarkLeaderboardTask(task_id=r[0], task_digest=r[1], task_name=r[2])
        for r in records
    ]
    return settings_document(benchmark, tasks)


def settings_document(
    benchmark: CustomBenchmark, tasks: list[BenchmarkLeaderboardTask]
) -> BenchmarkLeaderboardSettings:
    """Project the saved selection using task choices already read under the lock."""
    current_ids = {t.task_id for t in tasks}
    return BenchmarkLeaderboardSettings(
        version=canonical_run_group_digest(
            {
                "members": sorted((str(t.task_id), t.task_digest) for t in tasks),
                "selection": None
                if benchmark.leaderboard_task_ids is None
                else sorted(map(str, benchmark.leaderboard_task_ids)),
            }
        ),
        task_ids=None
        if benchmark.leaderboard_task_ids is None
        else [task for task in benchmark.leaderboard_task_ids if task in current_ids],
        tasks=tasks,
        archived=benchmark.archived_at is not None,
    )


async def write_settings(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    body: BenchmarkLeaderboardSettingsWrite,
) -> BenchmarkLeaderboardSettings:
    """Save under the caller's benchmark lock, preserving prior exact selections."""
    current = await read_settings(session, benchmark)
    if current.version != body.version:
        raise CustomBenchmarkConflict(
            "benchmark tasks or leaderboard settings changed; "
            "reload settings and try again"
        )
    members = {str(t.task_id): t.task_digest for t in current.tasks}
    if body.task_ids is not None and (
        not body.task_ids
        or len(set(body.task_ids)) != len(body.task_ids)
        or not set(map(str, body.task_ids)).issubset(members)
    ):
        raise CustomBenchmarkInvalid(
            "select at least one unique task from the current benchmark"
        )
    for selection in (benchmark.leaderboard_task_ids, body.task_ids):
        chosen = selected_members(members, selection)
        if chosen:
            await retain_benchmark_snapshot(session, benchmark.benchmark_id, chosen)
    benchmark.leaderboard_task_ids = body.task_ids
    benchmark.updated_at = datetime.now(UTC)
    await session.flush()
    return settings_document(benchmark, current.tasks)
