"""Starting and running the rebuild of an owner's stale Analyze boards: a writer or a
reader asks, a workflow runs it once per owner, and no commit rebuilds."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable
from functools import partial
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.background import run_beside

#: Where a session keeps the owners whose rebuild its commit asks for.
REBUILD_KEY = "ge_analyze_rebuilds"
RUN_FINISHED_KEY = "ge_analyze_rebuilds_run_finished"
Owner = tuple[str, UUID]
#: One burst's changes for an owner: (task org, task name, evaluation-config digests).
Changes = list[tuple[str, str, list[str]]]
_starter: Callable[[str, UUID, bool], Awaitable[None]] | None = None
#: Where a session keeps the changes its commit signals to each owner's follow.
FOLLOW_KEY = "ge_analyze_follows"
_follow_starter: Callable[[str, UUID, Changes], Awaitable[None]] | None = None


def set_rebuild_starter(
    starter: Callable[[str, UUID, bool], Awaitable[None]] | None,
) -> None:
    """The process's start of an owner's rebuild workflow; None turns it off."""
    global _starter
    _starter = starter


def set_follow_starter(
    starter: Callable[[str, UUID, Changes], Awaitable[None]] | None,
) -> None:
    """The process's signal of an owner's follow workflow; None turns it off."""
    global _follow_starter
    _follow_starter = starter


def request_follows(
    session: AsyncSession,
    owners: Iterable[Owner],
    digests: dict[tuple[str, str], set[str]],
) -> None:
    """Signal these owners, once this session's outermost commit succeeds, that scored
    trials with these digests changed in these families."""
    changes = [(org, name, sorted(found)) for (org, name), found in digests.items()]
    held = session.sync_session.info.setdefault(FOLLOW_KEY, {})
    for owner in owners:
        held.setdefault(owner, []).extend(changes)


def start_follows(follows: dict[Owner, Changes]) -> None:
    """Signal each owner's follow workflow in the background; a failed signal is logged,
    never raised, and the board's stored inputs lag until the next change or rebuild."""
    if _follow_starter is None:
        return
    for (kind, owner_id), changes in sorted(follows.items()):
        run_beside(
            partial(_follow_starter, kind, owner_id, changes),
            f"analyze follow signal kind={kind} owner={owner_id}",
        )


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
    """Start each owner's rebuild in the background, those in *run_finished* past the
    gap; a failed start is logged, never raised, and the owner's marks stay for the next
    read or permission pass."""
    if _starter is None:
        return
    for kind, owner_id in sorted(set(owners)):
        run_beside(
            partial(_starter, kind, owner_id, (kind, owner_id) in run_finished),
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


async def follow_owner_changes(
    sessions: async_sessionmaker[AsyncSession],
    kind: str,
    owner_id: UUID,
    changes: Changes,
) -> None:
    """Recalculate the stored inputs of an owner's boards for one burst of changes."""
    from ge_api.services.analyze_stats import follow_owner

    await follow_owner(sessions, kind, owner_id, changes)
