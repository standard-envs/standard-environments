"""Starting and running the rebuild of an owner's stale Analyze boards: a writer or a
reader asks, a workflow runs it once per owner, and no commit rebuilds."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable
from functools import partial
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.background import run_beside
from ge_api.services.pass_timing import timed_pass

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
    is logged, never raised, and its marks stay for the next read or permission pass."""
    if _starter is None:
        return
    for kind, owner_id in sorted(set(owners)):
        run_beside(
            partial(_starter, kind, owner_id, (kind, owner_id) in run_finished),
            f"analyze rebuild start kind={kind} owner={owner_id}",
        )


async def ask_owed_rebuilds(sessions: async_sessionmaker[AsyncSession]) -> int:
    """One `analyze-rebuild-ask` pass: start each owner still owing a pass, by a board
    mark or a dirty model setup, so a lost start costs minutes; returns owners asked."""
    from ge_api.services.analyze_stats import marked_owners

    # A build clears a held board's setup `dirty`, so a setup is dirty only while it
    # owes a pass, and model setups need no `owed` filter of their own.
    async with sessions() as session:
        owners = await marked_owners(session, owed=True)
    # A failed start is logged and its mark stays for the next sweep; the control
    # worker sets the starter in `ge_worker.main` before housekeeping runs.
    start_rebuilds(owners)
    return len(owners)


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
        with timed_pass(kind, owner_id) as tally:
            tally.counts["again"] = int(await rebuild_owner(sessions, kind, owner_id))
    return len(owners)
