"""Populate shared task-version fork facts through the existing behind-fork drain."""

import json
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    BenchmarkMemberForkChange,
    BenchmarkMemberForkFact,
    BenchmarkMemberForkOrigin,
    Task,
    User,
)
from ge_api.schemas import TaskRead
from ge_api.services.member_fork_invalidation import (
    INVALIDATE_MEMBER_FORK_TARGETS,
    MEMBER_FORK_IDS,
    SEED_MEMBER_FORK_FACTS,
    member_fork_replay_sql,
)
from ge_api.services.task_reads import attach_fork_origin, attach_source_benchmark
from ge_core.ports.identity import Principal, Role


async def seed_member_fork_facts(factory: async_sessionmaker[AsyncSession]) -> None:
    """Queue existing members once at worker start, without replacing ready facts."""
    async with factory() as session, session.begin():
        await session.execute(sa.text(SEED_MEMBER_FORK_FACTS))


async def replay_member_fork_changes(session: AsyncSession) -> bool:
    """Re-evaluate durable writer seeds against committed membership and lineage."""
    asks = (
        await session.scalars(
            sa.select(BenchmarkMemberForkChange).order_by(
                BenchmarkMemberForkChange.ask_id
            )
        )
    ).all()
    if not asks:
        return False
    by_source: dict[str, list[dict[str, Any]]] = {}
    task_ids: set[UUID] = set()
    task_digests: set[str] = set()
    for ask in asks:
        if ask.source == "canonical_dataset_tasks":
            task_ids.update(ask.task_ids or [])
            task_digests.update(ask.task_digests or [])
        else:
            by_source.setdefault(ask.source, []).extend(ask.rows or [])
    targets: set[UUID] = set()
    if task_ids or task_digests:
        result = await session.execute(
            sa.text(member_fork_replay_sql("canonical_dataset_tasks")),
            {"task_ids": sorted(task_ids), "task_digests": sorted(task_digests)},
        )
        targets.update(result.scalars().all())
    for source, rows in by_source.items():
        result = await session.execute(
            sa.text(member_fork_replay_sql(source)), {"rows": json.dumps(rows)}
        )
        targets.update(result.scalars().all())
    if targets:
        await session.execute(
            sa.text(INVALIDATE_MEMBER_FORK_TARGETS), {"targets": sorted(targets)}
        )
    await session.execute(
        sa.delete(BenchmarkMemberForkChange).where(
            BenchmarkMemberForkChange.ask_id
            == sa.any_(
                sa.literal([ask.ask_id for ask in asks], sa.ARRAY(sa.BigInteger))
            )
        )
    )
    return True


async def refresh_member_fork_facts(session: AsyncSession) -> bool:
    """Lock pending rows before reading; publish all viewers in the same commit."""
    # Review: source writes only enqueue; fact locks serialize the drain, not writers.
    # A limited pass would strand remaining rows: serve_asks waits for the next event
    # when spacing is None. No measured lock incident warrants such a cap.
    pending = (
        await session.scalars(
            sa.select(BenchmarkMemberForkFact.task_id)
            .where(BenchmarkMemberForkFact.ready.is_(False))
            .order_by(BenchmarkMemberForkFact.task_id)
            .with_for_update()
        )
    ).all()
    if not pending:
        return False

    eligible = sa.text(MEMBER_FORK_IDS).columns(task_id=sa.Uuid).subquery()
    tasks = (
        await session.scalars(
            sa.select(Task)
            .where(
                Task.task_id == sa.any_(uuid_array(pending)),
                Task.task_id.in_(sa.select(eligible.c.task_id)),
            )
            .order_by(Task.task_id)
        )
    ).all()
    reads = [TaskRead.model_validate(task) for task in tasks]
    await attach_source_benchmark(session, reads)
    viewers = (
        await session.execute(
            sa.select(User.user_id, User.role).where(User.is_active.is_(True))
        )
    ).all()
    origins: list[dict[str, Any]] = []
    for viewer_id, role in viewers:
        # A missing origin is an explicit null, not the previous viewer's answer.
        for read in reads:
            read.fork_origin = None
        ids = await attach_fork_origin(
            session,
            Principal(user_id=viewer_id, role=Role(role)),
            reads,
            retain_ids=True,
        )
        for read in reads:
            origin_id, latest_id = ids.get(read.task_id, (None, None))
            origins.append(
                {
                    "task_id": read.task_id,
                    "viewer_id": viewer_id,
                    "origin_task_id": origin_id,
                    "latest_task_id": latest_id,
                    "origin": read.fork_origin.model_dump(mode="json")
                    if read.fork_origin
                    else None,
                }
            )
    await session.execute(
        sa.delete(BenchmarkMemberForkOrigin).where(
            BenchmarkMemberForkOrigin.task_id == sa.any_(uuid_array(pending))
        )
    )
    if origins:
        await session.execute(sa.insert(BenchmarkMemberForkOrigin), origins)
    if reads:
        await session.execute(
            sa.update(BenchmarkMemberForkFact),
            [
                {
                    "task_id": read.task_id,
                    "source_benchmark": read.source_benchmark,
                    "ready": True,
                }
                for read in reads
            ],
        )
    gone = set(pending) - {read.task_id for read in reads}
    if gone:
        await session.execute(
            sa.delete(BenchmarkMemberForkFact).where(
                BenchmarkMemberForkFact.task_id == sa.any_(uuid_array(gone))
            )
        )
    return True
