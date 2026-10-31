"""Starting and running the rebuild of an owner's stale Analyze boards: a writer or a
reader asks, a workflow runs it once per owner, and no commit rebuilds."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from functools import partial
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.background import run_beside

#: Where a session keeps the owners whose rebuild its commit asks for.
REBUILD_KEY = "ge_analyze_rebuilds"
Owner = tuple[str, UUID]
_starter: Callable[[str, UUID], Awaitable[None]] | None = None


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
    for kind, owner_id in sorted(set(owners)):
        run_beside(
            partial(_starter, kind, owner_id),
            f"analyze rebuild start kind={kind} owner={owner_id}",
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
    from ge_api.services.analyze_stats import marked_owners

    async with sessions() as session:
        owners = await marked_owners(session)
    for kind, owner_id in sorted(owners):
        await rebuild_owner(sessions, kind, owner_id)
    return len(owners)
