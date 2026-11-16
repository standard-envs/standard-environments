"""Starting and running the rebuild of an owner's stale Analyze boards: only a write
asks, in its commit, a workflow runs it once per owner, and no read or clock asks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Iterable
from functools import partial
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.background import retry_beside, run_beside
from ge_api.services.pass_timing import timed_pass

if TYPE_CHECKING:
    from ge_api.services.analyze_parts import RebuildPass

#: Where a session keeps the owners whose rebuild its commit asks for.
REBUILD_KEY = "ge_analyze_rebuilds"
RUN_FINISHED_KEY = "ge_analyze_rebuilds_run_finished"
Owner = tuple[str, UUID]
_starter: Callable[[str, UUID, bool], Awaitable[None]] | None = None


def set_rebuild_starter(
    starter: Callable[[str, UUID, bool], Awaitable[None]] | None,
) -> None:
    """The process's start of an owner's rebuild workflow; None turns it off."""
    global _starter
    _starter = starter


def request_rebuilds(
    session: AsyncSession, owners: Iterable[Owner], *, run_finished: bool = False
) -> None:
    """Ask for these owners' rebuilds once this session's outermost commit succeeds;
    *run_finished* says a run ended with this commit, so the pass skips the gap."""
    asked = set(owners)
    info = session.sync_session.info
    info.setdefault(REBUILD_KEY, set()).update(asked)
    if run_finished:
        info.setdefault(RUN_FINISHED_KEY, set()).update(asked)


def start_rebuilds(
    owners: Iterable[Owner], run_finished: Collection[Owner] = ()
) -> None:
    """Start each owner's rebuild, those in *run_finished* past the gap; a failed start
    is logged, never raised, its marks stay, and this process tries it again."""
    if _starter is None:
        return
    for kind, owner_id in sorted(set(owners)):
        retry_beside(
            partial(_starter, kind, owner_id, (kind, owner_id) in run_finished),
            f"analyze rebuild start kind={kind} owner={owner_id}",
            ("analyze-rebuild", kind, owner_id),
        )


async def ask_owed_rebuilds(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Start each owner still owing a pass, by a board mark or a dirty model setup, and
    count them; each process runs this at its start, for starts a dead process lost."""
    from ge_api.services.analyze_stats import marked_owners

    # A build clears a held board's setup `dirty`, so a setup is dirty only while it
    # owes a pass, and model setups need no `owed` filter of their own.
    async with sessions() as session:
        owners = await marked_owners(session, owed=True)
    start_rebuilds(owners)
    return len(owners)


def ask_owed_beside(
    sessions: async_sessionmaker[AsyncSession], after: Awaitable[object] | None = None
) -> None:
    """Run `ask_owed_rebuilds` in the background once *after* ends, so it sees the
    marks a start-up projection writes and a slow read never delays start-up."""

    async def owed() -> None:
        """Wait for *after*, whatever its outcome, then start every owing owner."""
        if after is not None:
            await asyncio.gather(after, return_exceptions=True)
        await ask_owed_rebuilds(sessions)

    # Review (PR 04, a pass before the backfill, and one per process) does not hold: a
    # backfill's marks ask in their own commit, and asks join the running workflow, so
    # every process starting at a deploy adds at most one pass per owner.
    run_beside(owed, "analyze rebuild start pass")


async def rebuild_owner(
    sessions: async_sessionmaker[AsyncSession], kind: str, owner_id: UUID
) -> RebuildPass:
    """One pass over an owner's marked boards and setups: whether a mark arrived during
    it, and whether a step failed and kept its marks."""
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
        with timed_pass(kind, owner_id) as tally:
            rebuilt = await rebuild_owner(sessions, kind, owner_id)
            tally.counts["again"] = int(rebuilt.again)
    return len(owners)
