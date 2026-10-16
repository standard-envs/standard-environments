"""Persist task selection without changing benchmark membership or run evidence."""

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    RunGroup,
    RunGroupTaskRevision,
    Task,
)
from ge_api.leaderboard_budget import ReadBudget
from ge_api.schemas import (
    BenchmarkLeaderboardSettings,
    BenchmarkLeaderboardSettingsWrite,
    BenchmarkLeaderboardTask,
    BenchmarkLeaderboardTaskSource,
)
from ge_api.services.benchmark_access import benchmark_evaluation_access
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
)
from ge_api.services.leaderboard_sources import comparison_members, task_sources
from ge_api.services.run_groups import (
    canonical_run_group_digest,
    retain_benchmark_snapshot,
)
from ge_api.services.visibility import run_group_evidence_allowed, visible_to
from ge_core.ports.identity import Principal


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
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    budget: ReadBudget | None = None,
    source_group_id: UUID | None = None,
) -> BenchmarkLeaderboardSettings:
    """Return bounded task choices and a membership/selection concurrency token."""
    budget = budget or ReadBudget()
    records = await budget.read(
        session,
        sa.select(
            CustomBenchmarkTask.task_id, CustomBenchmarkTask.task_digest, Task.name
        )
        .join(Task, Task.task_id == CustomBenchmarkTask.task_id)
        .where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            visible_to(principal),
        )
        .order_by(CustomBenchmarkTask.ordinal),
    )
    tasks = [
        BenchmarkLeaderboardTask(task_id=r[0], task_digest=r[1], task_name=r[2])
        for r in records
    ]
    groups = await task_sources(session, benchmark, principal, budget)
    requested = {source_group_id, benchmark.leaderboard_source_group_id} - {None}
    for group in groups:
        if group.group_id in requested:
            loaded = await task_sources(
                session, benchmark, principal, budget, group.group_id
            )
            group.tasks = loaded[0].tasks if loaded else []
            group.version = loaded[0].version if loaded else None
    return settings_document(benchmark, tasks, groups)


def settings_document(
    benchmark: CustomBenchmark,
    tasks: list[BenchmarkLeaderboardTask],
    groups: list[BenchmarkLeaderboardTaskSource],
) -> BenchmarkLeaderboardSettings:
    """Project the saved selection using task choices already read under the lock."""
    source = (
        next(
            (
                g.tasks
                for g in groups
                if g.group_id == benchmark.leaderboard_source_group_id
            ),
            [],
        )
        if benchmark.leaderboard_source_group_id
        else tasks
    )
    unavailable = benchmark.leaderboard_source_group_id is not None and not source
    current_ids = {t.task_id for t in source}
    return BenchmarkLeaderboardSettings(
        version=canonical_run_group_digest(
            {
                "members": sorted((str(t.task_id), t.task_digest) for t in tasks),
                "source": str(benchmark.leaderboard_source_group_id),
                "ignore_versions": benchmark.leaderboard_ignore_task_versions,
                "source_members": sorted(
                    (str(t.task_id), t.task_digest) for t in source
                ),
                "selection": None
                if benchmark.leaderboard_task_ids is None
                else sorted(map(str, benchmark.leaderboard_task_ids)),
            }
        ),
        task_ids=[]
        if unavailable
        else None
        if benchmark.leaderboard_task_ids is None
        else [task for task in benchmark.leaderboard_task_ids if task in current_ids],
        tasks=tasks,
        run_groups=groups,
        source_group_id=None if unavailable else benchmark.leaderboard_source_group_id,
        source_unavailable=unavailable,
        ignore_task_versions=benchmark.leaderboard_ignore_task_versions,
        archived=benchmark.archived_at is not None,
    )


async def write_settings(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    body: BenchmarkLeaderboardSettingsWrite,
    principal: Principal,
) -> BenchmarkLeaderboardSettings:
    """Save under the caller's benchmark lock, preserving prior exact selections."""
    source_ids = {benchmark.leaderboard_source_group_id, body.source_group_id} - {None}
    if source_ids:
        # Task deletion takes benchmark locks before group locks; keep that order.
        locked_sources = (
            await session.scalars(
                sa.select(RunGroup.group_id)
                .where(
                    RunGroup.group_id.in_(source_ids),
                    RunGroup.custom_benchmark_id == benchmark.benchmark_id,
                    benchmark_evaluation_access(principal),
                    run_group_evidence_allowed(principal),
                )
                .order_by(RunGroup.group_id)
                .with_for_update()
            )
        ).all()
        # Unpublished draft deletion removes overrides without locking their groups.
        await session.execute(
            sa.select(RunGroupTaskRevision.group_id)
            .where(RunGroupTaskRevision.group_id.in_(locked_sources))
            .order_by(RunGroupTaskRevision.group_id, RunGroupTaskRevision.task_id)
            .with_for_update()
        )
    budget = ReadBudget()
    current = await read_settings(
        session, benchmark, principal, budget, body.source_group_id
    )
    if current.version != body.version:
        raise CustomBenchmarkConflict(
            "benchmark tasks or leaderboard settings changed; "
            "reload settings and try again"
        )
    sources = {g.group_id: g.tasks for g in current.run_groups}
    if body.source_group_id is not None and body.source_group_id not in sources:
        raise CustomBenchmarkInvalid("select a visible run group from this benchmark")
    if body.source_group_id is not None:
        source = next(
            g for g in current.run_groups if g.group_id == body.source_group_id
        )
        if not source.tasks or source.version != body.source_version:
            raise CustomBenchmarkConflict(
                "run-group tasks changed; reload settings and try again"
            )
    tasks = (
        current.tasks if body.source_group_id is None else sources[body.source_group_id]
    )
    members = {str(t.task_id): t.task_digest for t in tasks}
    if body.task_ids is not None and (
        not body.task_ids
        or len(set(body.task_ids)) != len(body.task_ids)
        or not set(map(str, body.task_ids)).issubset(members)
    ):
        raise CustomBenchmarkInvalid(
            "select at least one unique task from the selected task source"
        )
    prior_tasks = (
        []
        if current.source_unavailable
        else current.tasks
        if current.source_group_id is None
        else sources.get(current.source_group_id, [])
    )
    prior = selected_members(
        {str(t.task_id): t.task_digest for t in prior_tasks},
        benchmark.leaderboard_task_ids,
    )
    chosen = selected_members(members, body.task_ids)
    for selection, ignore, source_group_id in (
        (prior, current.ignore_task_versions, current.source_group_id),
        (chosen, body.ignore_task_versions, body.source_group_id),
    ):
        if selection:
            await retain_benchmark_snapshot(
                session,
                benchmark.benchmark_id,
                await comparison_members(session, selection, ignore, budget),
                source_group_id=source_group_id,
                independent_comparison=source_group_id is None,
            )
    benchmark.leaderboard_task_ids = body.task_ids
    benchmark.leaderboard_source_group_id = body.source_group_id
    benchmark.leaderboard_ignore_task_versions = body.ignore_task_versions
    benchmark.updated_at = datetime.now(UTC)
    await session.flush()
    return settings_document(benchmark, current.tasks, current.run_groups)
