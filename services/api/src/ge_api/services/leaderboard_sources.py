"""Read visible run-group task sets without depending on current membership."""

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CustomBenchmark,
    RunGroup,
    RunGroupTask,
    RunGroupTaskRevision,
    Task,
)
from ge_api.leaderboard_budget import ReadBudget
from ge_api.schemas import BenchmarkLeaderboardTask, BenchmarkLeaderboardTaskSource
from ge_api.services.visibility import run_group_evidence_allowed
from ge_core.ports.identity import Principal


async def task_sources(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    budget: ReadBudget,
    group_id: UUID | None = None,
) -> list[BenchmarkLeaderboardTaskSource]:
    """Read bounded launched slots with executed draft overrides."""
    statement = (
        sa.select(
            RunGroup.group_id,
            RunGroup.created_at,
            RunGroupTask.task_id,
            sa.func.coalesce(
                RunGroupTaskRevision.revision_digest, RunGroupTask.task_digest
            ),
            Task.name,
        )
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .join(
            Task,
            sa.and_(
                Task.task_id == RunGroupTask.task_id,
                Task.digest == RunGroupTask.task_digest,
            ),
        )
        .outerjoin(
            RunGroupTaskRevision,
            sa.and_(
                RunGroupTaskRevision.group_id == RunGroup.group_id,
                RunGroupTaskRevision.task_id == RunGroupTask.task_id,
            ),
        )
        .where(
            RunGroup.custom_benchmark_id == benchmark.benchmark_id,
            RunGroup.submitted_by == benchmark.owner_id,
            run_group_evidence_allowed(principal),
        )
        .order_by(RunGroup.created_at.desc(), RunGroup.group_id, RunGroupTask.ordinal)
    )
    if group_id is not None:
        statement = statement.where(RunGroup.group_id == group_id)
    sources: dict[UUID, BenchmarkLeaderboardTaskSource] = {}
    for record in await budget.read(session, statement):
        gid, created, tid, digest, name = record[:5]
        if gid not in sources:
            sources[gid] = BenchmarkLeaderboardTaskSource(
                group_id=gid, created_at=created, tasks=[]
            )
        sources[gid].tasks.append(
            BenchmarkLeaderboardTask(task_id=tid, task_digest=digest, task_name=name)
        )
    return list(sources.values())


async def comparison_members(
    session: AsyncSession,
    members: dict[str, str],
    ignore_versions: bool,
    budget: ReadBudget,
) -> dict[str, str]:
    """Collapse namespace/name versions for explicit Any version comparisons."""
    if not ignore_versions or not members:
        return members
    selected = (
        sa.func.jsonb_object_keys(
            sa.literal(members, type_=sa.dialects.postgresql.JSONB)
        )
        .table_valued("key")
        .render_derived()
    )
    rows = await budget.read(
        session,
        sa.select(Task.task_id, Task.org, Task.name)
        .join(selected, Task.task_id == sa.cast(selected.c.key, sa.Uuid))
        .order_by(Task.task_id),
    )
    families: dict[tuple[str, str], str] = {}
    for row in rows:
        families.setdefault((row[1], row[2]), str(row[0]))
    return {task: "*" for task in families.values()}
