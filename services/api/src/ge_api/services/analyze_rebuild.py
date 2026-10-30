"""Starting and running the rebuild of an owner's stale Analyze boards: a writer or a
reader asks, a workflow runs it once per owner, and no commit rebuilds."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)

#: Where a session keeps the owners whose rebuild its commit asks for.
REBUILD_KEY = "ge_analyze_rebuilds"
Owner = tuple[str, UUID]
_starter: Callable[[str, UUID], Awaitable[None]] | None = None
_starts: set[asyncio.Task[None]] = set()


def set_rebuild_starter(starter: Callable[[str, UUID], Awaitable[None]] | None) -> None:
    """The process's start of an owner's rebuild workflow; None turns it off."""
    global _starter
    _starter = starter


def request_rebuilds(session: AsyncSession, owners: Iterable[Owner]) -> None:
    """Ask for these owners' rebuilds once this session's outermost commit succeeds."""
    session.sync_session.info.setdefault(REBUILD_KEY, set()).update(owners)


def start_rebuilds(owners: Iterable[Owner]) -> None:
    """Start each owner's rebuild in the background; a failed start is logged, never
    raised, and the owner's marks stay for the next read or permission pass."""
    if _starter is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    for kind, owner_id in sorted(set(owners)):
        task = loop.create_task(_start(_starter, kind, owner_id))
        _starts.add(task)
        task.add_done_callback(_starts.discard)


async def _start(
    starter: Callable[[str, UUID], Awaitable[None]], kind: str, owner_id: UUID
) -> None:
    """Run one start, keeping its failure out of the caller."""
    try:
        await starter(kind, owner_id)
    except Exception as exc:  # noqa: BLE001 -- the mark stays, the next ask retries
        logger.warning(
            "analyze rebuild start failed kind=%s owner=%s type=%s error=%s",
            kind,
            owner_id,
            type(exc).__name__,
            exc,
        )


async def rebuild_owner(
    sessions: async_sessionmaker[AsyncSession], kind: str, owner_id: UUID
) -> bool:
    """One pass over an owner's marked boards; True when a mark arrived during it."""
    from ge_api.services.analyze_stats import BOARD_OWNERS

    [owner] = [row for row in BOARD_OWNERS if row.kind == kind]
    return await owner.rebuild(sessions, owner_id)


async def rebuild_all_marked(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Rebuild every owner that has a marked board, for tests and recovery; returns the
    number of owners rebuilt."""
    import sqlalchemy as sa

    from ge_api.db.tables import (
        AnalyzeBoardPart,
        AnalyzeDatasetJudgeStats,
        AnalyzeDatasetStats,
        AnalyzeGroupStats,
        AnalyzeJudgeStats,
    )
    from ge_api.services.analyze_parts import MARK

    marked = sa.select(AnalyzeBoardPart.board_id).where(AnalyzeBoardPart.part == MARK)
    owners: set[Owner] = set()
    async with sessions() as session:
        for table in (AnalyzeGroupStats, AnalyzeJudgeStats):
            found = await session.scalars(
                sa.select(table.benchmark_id).where(table.board_id.in_(marked))
            )
            owners |= {("benchmark", owner) for owner in found}
        for dataset_table in (AnalyzeDatasetStats, AnalyzeDatasetJudgeStats):
            found = await session.scalars(
                sa.select(dataset_table.dataset_id).where(
                    dataset_table.board_id.in_(marked)
                )
            )
            owners |= {("dataset", owner) for owner in found}
    for kind, owner_id in sorted(owners):
        await rebuild_owner(sessions, kind, owner_id)
    return len(owners)
