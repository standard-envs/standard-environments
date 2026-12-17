"""Read visible run-group task sets without depending on current membership."""

import json
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CustomBenchmark,
    RunGroup,
    RunGroupTask,
    RunGroupTaskRevision,
    Task,
)
from ge_api.schemas import BenchmarkLeaderboardTask, BenchmarkLeaderboardTaskSource
from ge_api.services.benchmark_access import (
    benchmark_evaluation_access,
    organization_group,
    shared_group,
)
from ge_api.services.run_groups import snapshot_digest
from ge_api.services.task_access import is_live_public
from ge_api.services.visibility import run_group_evidence_allowed
from ge_core.ports.identity import Principal

ANY_TASK_VERSION = "*"


async def fetch_rows(
    session: AsyncSession, statement: sa.Select[Any]
) -> list[sa.Row[Any]]:
    """Every row of `statement`."""
    return list((await session.execute(statement)).all())


def source_group_access(
    benchmark: CustomBenchmark, principal: Principal
) -> sa.ColumnElement[bool]:
    """Owners/operators retain private sources; live published benchmarks use
    `shared_group(None)` for everyone, and recipients use shared or org access."""
    if is_live_public(benchmark):
        return shared_group(None)
    if principal.is_admin or benchmark.owner_id == principal.user_id:
        return benchmark_evaluation_access(principal)
    return sa.or_(shared_group(principal), organization_group(principal))


async def task_sources(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal | None,
    group_id: UUID | None = None,
) -> list[BenchmarkLeaderboardTaskSource]:
    """Read bounded launched slots with executed draft overrides."""
    access = (
        (shared_group(None, benchmark_id=benchmark.benchmark_id),)
        if principal is None
        else (
            source_group_access(benchmark, principal),
            run_group_evidence_allowed(principal),
        )
    )
    if group_id is None:
        records = await fetch_rows(
            session,
            sa.select(
                RunGroup.group_id,
                RunGroup.created_at,
                RunGroup.selected_task_count,
            )
            .where(
                RunGroup.custom_benchmark_id == benchmark.benchmark_id,
                *access,
            )
            .order_by(RunGroup.created_at.desc(), RunGroup.group_id),
        )
        return [
            BenchmarkLeaderboardTaskSource(
                group_id=r[0], created_at=r[1], task_count=r[2], tasks=[]
            )
            for r in records
        ]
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
            *access,
            RunGroup.group_id == group_id,
        )
        .order_by(RunGroup.created_at.desc(), RunGroup.group_id, RunGroupTask.ordinal)
    )
    sources: dict[UUID, BenchmarkLeaderboardTaskSource] = {}
    for record in await fetch_rows(session, statement):
        gid, created, tid, digest, name = record[:5]
        if gid not in sources:
            sources[gid] = BenchmarkLeaderboardTaskSource(
                group_id=gid, created_at=created, tasks=[]
            )
        sources[gid].tasks.append(
            BenchmarkLeaderboardTask(task_id=tid, task_digest=digest, task_name=name)
        )
    for source in sources.values():
        source.task_count = len(source.tasks)
        source.version = snapshot_digest(
            {str(t.task_id): t.task_digest for t in source.tasks}
        )
    return list(sources.values())


async def comparison_members(
    session: AsyncSession,
    members: dict[str, str],
    ignore_versions: bool,
) -> dict[str, str]:
    """Collapse namespace/name versions for explicit Any version comparisons."""
    if not ignore_versions or not members:
        return members
    selected = (
        sa.func.jsonb_object_keys(sa.literal(members, type_=JSONB))
        .table_valued("key")
        .render_derived()
    )
    rows = await fetch_rows(
        session,
        sa.select(Task.task_id, Task.org, Task.name)
        .join(selected, Task.task_id == sa.cast(selected.c.key, sa.Uuid))
        .order_by(Task.task_id),
    )
    families: dict[tuple[str, str], str] = {}
    for row in rows:
        families.setdefault((row[1], row[2]), str(row[0]))
    return {
        task: ANY_TASK_VERSION + json.dumps(family, separators=(",", ":"))
        for family, task in families.items()
    }
