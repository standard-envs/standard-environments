"""Starting and running the rebuild of an owner's stale Analyze boards: only a write
asks, in its commit, a workflow runs it once per owner, and no read or clock asks."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass
from functools import partial
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.background import retry_beside, run_beside
from ge_api.services.pass_timing import pass_lap, timed_pass

logger = logging.getLogger(__name__)

#: Where a session keeps the owners whose rebuild its commit asks for.
REBUILD_KEY = "ge_analyze_rebuilds"
RUN_FINISHED_KEY = "ge_analyze_rebuilds_run_finished"
#: The kind of a public listing's refresh, keyed by its benchmark. It runs in its own
#: workflow, so no pass over the benchmark's boards delays it.
LISTING = "listing"
#: The start pass's name in logs, and the key of its one retry.
START_PASS = "analyze rebuild start pass"
Owner = tuple[str, UUID]
_starter: Callable[[str, UUID, bool], Awaitable[None]] | None = None
#: The sessions this process's start pass reads; with none, no failure retries it.
_sessions: async_sessionmaker[AsyncSession] | None = None


@dataclass(frozen=True, slots=True)
class RebuildPass:
    """What one pass over an owner's boards found: whether a mark arrived meanwhile, and
    whether a step failed and kept its marks; the workflow reruns it after a wait."""

    again: bool = False
    failed: bool = False

    def __or__(self, other: RebuildPass) -> RebuildPass:
        """Join the boards' and setups' passes: a mark or failure in either counts."""
        return RebuildPass(self.again or other.again, self.failed or other.failed)


def set_rebuild_starter(
    starter: Callable[[str, UUID, bool], Awaitable[None]] | None,
) -> None:
    """The process's start of an owner's rebuild workflow; None turns it off, and the
    start pass's retry with it."""
    global _starter, _sessions
    _starter = starter
    if starter is None:
        _sessions = None


def request_rebuilds(
    session: AsyncSession, owners: Iterable[Owner], *, run_finished: bool = False
) -> None:
    """Ask for these owners' rebuilds once this session's outermost commit succeeds;
    *run_finished* (a run's end, or a listed setup's last board) skips the gap."""
    asked = set(owners)
    info = session.sync_session.info
    info.setdefault(REBUILD_KEY, set()).update(asked)
    if run_finished:
        info.setdefault(RUN_FINISHED_KEY, set()).update(asked)


def start_rebuilds(
    owners: Iterable[Owner], run_finished: Collection[Owner] = ()
) -> None:
    """Start each owner's rebuild, those in *run_finished* past the gap; a failed start
    is logged, never raised, its marks stay, and the start pass's retry starts it."""
    starter = _starter
    if starter is None:
        return
    for kind, owner_id in sorted(set(owners)):
        run_beside(
            partial(_start, starter, kind, owner_id, (kind, owner_id) in run_finished),
            f"analyze rebuild start kind={kind} owner={owner_id}",
        )


async def _start(
    starter: Callable[[str, UUID, bool], Awaitable[None]],
    kind: str,
    owner_id: UUID,
    run_finished: bool,
) -> bool:
    """Start one owner's rebuild, True when it started; a failure is logged and asks for
    the start pass's retry, which the owner's marks wait for."""
    try:
        await starter(kind, owner_id, run_finished)
    except Exception as exc:  # noqa: BLE001 -- the marks stay for the retry
        logger.warning(
            "analyze rebuild start kind=%s owner=%s failed: %s: %s",
            kind,
            owner_id,
            type(exc).__name__,
            exc,
        )
        _retry_start_pass()
        return False
    return True


def _retry_start_pass() -> None:
    """Ask for this process's one retry of its start pass; a process that runs no start
    pass, such as the CLI, retries nothing."""
    if _sessions is not None:
        retry_beside(partial(ask_owed_rebuilds, _sessions), START_PASS, START_PASS)


async def ask_owed_rebuilds(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Start each owner still owing a pass, by a board mark, a dirty model setup or a
    listing behind its board, and count them; a failed read or start raises."""
    from ge_api.services.analyze_stats import marked_owners
    from ge_api.services.public_benchmarks import behind_listings

    # A going run's score leaves a setup clean and every build, held or whole, clears
    # its `dirty`, so a dirty setup owes a pass and needs no `owed` filter.
    try:
        async with sessions() as session:
            owners = await marked_owners(session, owed=True)
            # Review (PR 07, a failed listing read stops the board starts) does not
            # hold: any failed read here raises, and the start pass's retry reruns all.
            owners |= await behind_listings(session)
    except Exception:
        _retry_start_pass()
        raise
    starter = _starter
    if starter is None:
        return len(owners)
    # Starting an owner again only adds an ask to its running workflow (`USE_EXISTING`);
    # a retried start carries no `run_finished`, so a run in its gap waits out its 30 s.
    started = await asyncio.gather(
        *(_start(starter, kind, owner_id, False) for kind, owner_id in sorted(owners))
    )
    if not all(started):
        raise RuntimeError(f"{started.count(False)} of {len(started)} starts failed")
    return len(owners)


def ask_owed_beside(
    sessions: async_sessionmaker[AsyncSession], after: Awaitable[object] | None = None
) -> None:
    """Run `ask_owed_rebuilds` in the background once *after* ends, so it sees the marks
    a start-up projection writes; its failure, or a later failed start, retries it."""
    global _sessions
    _sessions = sessions

    async def owed() -> None:
        """Wait for *after*, whatever its outcome, then start every owing owner."""
        if after is not None:
            await asyncio.gather(after, return_exceptions=True)
        await ask_owed_rebuilds(sessions)

    # Review (PR 04, a pass before the backfill, and one per process) does not hold: a
    # backfill's marks ask in their own commit, and asks join the running workflow, so
    # every process starting at a deploy adds at most one pass per owner.
    run_beside(owed, START_PASS)


async def rebuild_owner(
    sessions: async_sessionmaker[AsyncSession], kind: str, owner_id: UUID
) -> RebuildPass:
    """One pass over an owner's marked boards and setups, or a listing's refresh:
    whether a mark arrived during it, and whether a step failed and kept its marks."""
    # Review (PR 07, make this and public_benchmarks depend one way) does not hold:
    # every owner kind's module imports this one, and this one imports it in the
    # function, as `analyze_stats` is imported here and in `ask_owed_rebuilds`.
    from ge_api.services.analyze_stats import BOARD_OWNERS
    from ge_api.services.public_benchmarks import refresh_listed

    if kind == LISTING:
        # Review (PR 07, a branch instead of a `BOARD_OWNERS` row) does not hold: a
        # listing owns no board, mark or watched group, so a row joins every board loop.
        # A failed refresh raises, so its workflow waits and runs it again.
        with pass_lap("listing"):
            await refresh_listed(sessions, owner_id)
        return RebuildPass()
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
