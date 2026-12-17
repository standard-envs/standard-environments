"""Starting and running the rebuild of an owner's stale Analyze boards: only a write
asks, in its commit, a workflow runs it once per owner, and no read or clock asks."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from functools import partial
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session, SessionTransaction

from ge_api.db.background import retry_beside, run_beside
from ge_api.services.pass_timing import pass_lap, timed_pass
from ge_core.process_logging import info_line

logger = logging.getLogger(__name__)
_ask_line = info_line(f"{__name__}.ask")

#: Where a session keeps the owners whose rebuild its commit asks for.
REBUILD_KEY = "ge_analyze_rebuilds"
RUN_FINISHED_KEY = "ge_analyze_rebuilds_run_finished"
_FRAMES_KEY = "ge_analyze_rebuild_frames"
#: The kind of a public listing's refresh, keyed by its benchmark. It runs in its own
#: workflow, so no pass over the benchmark's boards delays it.
LISTING = "listing"
#: The start pass's name in logs, and the key of its one retry.
START_PASS = "analyze rebuild start pass"
Owner = tuple[str, UUID]
_starter: Callable[[str, UUID, bool], Awaitable[None]] | None = None
#: The sessions this process's start pass reads; with none, no failure retries it.
_sessions: async_sessionmaker[AsyncSession] | None = None


@dataclass(slots=True)
class RebuildAskFrame:
    """One transaction or savepoint frame of pending rebuild asks and their causes."""

    owners: set[Owner] = field(default_factory=set)
    run_finished: set[Owner] = field(default_factory=set)
    causes: dict[Owner, set[str]] = field(default_factory=dict)
    held_scores: dict[Owner, int] = field(default_factory=dict)
    # Causes ride in the frame so a released savepoint's labels merge into its parent
    # and a rolled-back one's are dropped with the asks they describe.

    def merge(self, child: RebuildAskFrame) -> None:
        """Union a released savepoint's asks, run-end flags, and causes into self."""
        self.owners.update(child.owners)
        self.run_finished.update(child.run_finished)
        for owner, labels in child.causes.items():
            if owner in child.owners and labels:
                self.causes.setdefault(owner, set()).update(labels)
        for owner, arrivals in child.held_scores.items():
            self.held_scores[owner] = self.held_scores.get(owner, 0) + arrivals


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


def _mirror_root(session: Session, root_frame: RebuildAskFrame | None) -> None:
    """Keep REBUILD_KEY and RUN_FINISHED_KEY pointing at the surviving root sets."""
    if root_frame is not None and root_frame.owners:
        session.info[REBUILD_KEY] = root_frame.owners
    else:
        session.info.pop(REBUILD_KEY, None)
    if root_frame is not None and root_frame.run_finished:
        session.info[RUN_FINISHED_KEY] = root_frame.run_finished
    else:
        session.info.pop(RUN_FINISHED_KEY, None)


def _frames(
    session: Session, *, create: bool = False
) -> dict[SessionTransaction, RebuildAskFrame]:
    """Pending ask frames on *session* keyed by innermost SessionTransaction."""
    # Only the root frame is ever pruned; a savepoint's asks sit in its own frame, and a
    # released savepoint re-mirrors the root on commit.
    frames: dict[SessionTransaction, RebuildAskFrame] | None = session.info.get(
        _FRAMES_KEY
    )
    if frames is None:
        if not create:
            return {}
        frames = {}
        session.info[_FRAMES_KEY] = frames
    root = session.get_transaction()
    if root is not None and (root_frame := frames.get(root)) is not None:
        # In production the mirror is this frame's own set or absent; this restores the
        # sets after the one outside writer, a test's reset between steps.
        if root_frame.owners and session.info.get(REBUILD_KEY) is not root_frame.owners:
            ext = set(session.info.get(REBUILD_KEY) or ())
            root_frame.owners.clear()
            root_frame.owners.update(ext)
            for gone in list(root_frame.causes):
                if gone not in root_frame.owners:
                    root_frame.causes.pop(gone, None)
        if (
            root_frame.run_finished
            and session.info.get(RUN_FINISHED_KEY) is not root_frame.run_finished
        ):
            root_frame.run_finished.clear()
            root_frame.run_finished.update(session.info.get(RUN_FINISHED_KEY) or ())
        if (
            not root_frame.owners
            and not root_frame.run_finished
            and not root_frame.held_scores
        ):
            frames.pop(root, None)
    if not frames:
        session.info.pop(_FRAMES_KEY, None)
    return frames


def root_rebuild_frame(session: Session) -> RebuildAskFrame:
    """The surviving root transaction frame on *session* (empty if none asked)."""
    frames = _frames(session)
    root = session.get_transaction()
    if root is not None and (frame := frames.get(root)) is not None:
        return frame
    return RebuildAskFrame()


def rebuild_causes(session: AsyncSession) -> dict[Owner, tuple[str, ...]]:
    """Surviving sorted cause labels per owner in *session*'s root ask frame."""
    frame = root_rebuild_frame(session.sync_session)
    return {
        owner: tuple(sorted(labels))
        for owner, labels in frame.causes.items()
        if owner in frame.owners and labels
    }


def commit_rebuild_frame(session: Session) -> RebuildAskFrame | None:
    """On savepoint commit, merge its frame into its parent and return None;
    on outermost commit, pop and return the surviving root frame."""
    frames = _frames(session)
    if not frames:
        _mirror_root(session, None)
        return None
    nested = session.get_nested_transaction()
    if nested is not None:
        child = frames.pop(nested, None)
        if child is not None and nested.parent is not None:
            parent = frames.setdefault(nested.parent, RebuildAskFrame())
            parent.merge(child)
            if nested.parent is session.get_transaction():
                _mirror_root(session, parent)
        if not frames:
            session.info.pop(_FRAMES_KEY, None)
        return None
    root_tx = session.get_transaction()
    root = frames.pop(root_tx, None) if root_tx is not None else None
    session.info.pop(_FRAMES_KEY, None)
    _mirror_root(session, None)
    return root


def discard_rebuild_frame(
    session: Session, previous: SessionTransaction | None = None
) -> None:
    """Discard an ended savepoint's uncommitted frame, or all frames when root ends."""
    if previous is not None and previous.parent is not None:
        frames = session.info.get(_FRAMES_KEY)
        if frames is not None:
            frames.pop(previous, None)
            if not frames:
                session.info.pop(_FRAMES_KEY, None)
        return
    session.info.pop(_FRAMES_KEY, None)
    session.info.pop(REBUILD_KEY, None)
    session.info.pop(RUN_FINISHED_KEY, None)


def request_rebuilds(
    session: AsyncSession,
    owners: Iterable[Owner],
    *,
    run_finished: bool = False,
    cause: str | None = None,
    causes: Mapping[Owner, Collection[str]] | None = None,
) -> None:
    """Ask for these owners' rebuilds once this session's outermost commit succeeds;
    *run_finished* (a run's end, or a listed setup's last board) skips the gap."""
    asked = set(owners)
    if not asked:
        return
    frame = _write_frame(session)
    frame.owners.update(asked)
    if run_finished:
        frame.run_finished.update(asked)
    for owner in asked:
        labels = set(causes.get(owner, ())) if causes is not None else set()
        if cause is not None:
            labels.add(cause)
        if labels:
            frame.causes.setdefault(owner, set()).update(labels)
    if session.sync_session.get_nested_transaction() is None:
        _mirror_root(session.sync_session, frame)


def _write_frame(session: AsyncSession) -> RebuildAskFrame:
    """The current transaction's frame, shared by ask and held-score observations."""
    sync = session.sync_session
    tx = sync.get_nested_transaction() or sync.get_transaction() or sync.begin()
    frames = _frames(sync, create=True)
    frame = frames.get(tx)
    if frame is None:
        frame = RebuildAskFrame()
        frames[tx] = frame
        sync.info[_FRAMES_KEY] = frames
    return frame


def note_held_scores(session: AsyncSession, owners: Iterable[Owner]) -> None:
    """Record affected owners from a held-score write, without asking for a rebuild."""
    found = set(owners)
    if found:
        frame = _write_frame(session)
        for owner in found:
            frame.held_scores[owner] = frame.held_scores.get(owner, 0) + 1


def log_rebuild_frame(frame: RebuildAskFrame) -> None:
    """Log committed asks and held-score arrivals once per affected owner."""
    for kind, owner_id in sorted(frame.owners):
        owner = (kind, owner_id)
        _ask_line.info(
            "analyze rebuild ask kind=%s owner=%s reasons=%s gap_bypass=%s",
            kind,
            owner_id,
            ",".join(sorted(frame.causes.get(owner) or {"unknown"})),
            str(owner in frame.run_finished).lower(),
        )
    for (kind, owner_id), arrivals in sorted(frame.held_scores.items()):
        _ask_line.info(
            "analyze held score kind=%s owner=%s arrivals=%d", kind, owner_id, arrivals
        )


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
    """Start each owner owing a pass (a board mark, a dirty setup, a listing behind its
    board, reader debt or an unbuilt readers' page) and count them; a failure raises."""
    from ge_api.services.analyze_stats import marked_owners, unbuilt_reader_pages
    from ge_api.services.public_benchmarks import behind_listings
    from ge_api.services.reader_changes import owed_benchmarks
    from ge_api.services.reader_group_pages import unbuilt_reader_groups

    # A going run's score leaves a setup clean and every build, held or whole, clears
    # its `dirty`, so a dirty setup owes a pass and needs no `owed` filter.
    try:
        async with sessions() as session:
            owners = await marked_owners(session, owed=True)
            # Review (PR 07, a failed listing read stops the board starts) does not
            # hold: any failed read here raises, and the start pass's retry reruns all.
            owners |= await behind_listings(session)
            # A benchmark whose readers' answer owes routed debt (STA-878c).
            owed = await session.scalars(owed_benchmarks())
            owners |= {("benchmark", benchmark_id) for benchmark_id in owed}
            # A setup whose readers' page was never built (PERF-MODEL-GROUPS).
            unbuilt = await session.scalars(unbuilt_reader_pages())
            owners |= {("benchmark", benchmark_id) for benchmark_id in unbuilt}
            groups = await session.scalars(unbuilt_reader_groups())
            owners |= {("benchmark", benchmark_id) for benchmark_id in groups}
    except Exception:
        _retry_start_pass()
        raise
    starter = _starter
    if starter is None:
        return len(owners)
    for kind, owner_id in sorted(owners):
        _ask_line.info(
            "analyze rebuild recovery kind=%s owner=%s "
            "reasons=recovery gap_bypass=false",
            kind,
            owner_id,
        )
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
    # public_benchmarks and analyze_stats import this module at load, so this one
    # imports them here, in the function, as `ask_owed_rebuilds` does.
    from ge_api.services.analyze_stats import BOARD_OWNERS
    from ge_api.services.public_benchmarks import refresh_listed

    if kind == LISTING:
        # Review (PR 07, a branch instead of a `BOARD_OWNERS` row) does not hold: a
        # listing owns no board or mark, so a row joins every board loop.
        # A failed refresh raises, so its workflow waits and runs it again.
        with pass_lap("listing"):
            await refresh_listed(sessions, owner_id)
        return RebuildPass()
    [owner] = [row for row in BOARD_OWNERS if row.kind == kind]
    return await owner.rebuild(sessions, owner_id)


async def rebuild_all_marked(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Count and rebuild marked owners, following new marks until clean or failed."""
    from ge_api.services.analyze_stats import marked_owners

    async with sessions() as session:
        owners = await marked_owners(session)
    for kind, owner_id in sorted(owners):
        while True:
            with timed_pass(kind, owner_id) as tally:
                rebuilt = await rebuild_owner(sessions, kind, owner_id)
                tally.counts["again"] = int(rebuilt.again)
            if rebuilt.failed or not rebuilt.again:
                break
    return len(owners)
