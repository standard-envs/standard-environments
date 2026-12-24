"""Starting the drain of bulk score changes: a transaction that queues several families
commits with its rows queued, and one workflow projects them, one family per commit."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.background import retry_beside, run_beside

logger = logging.getLogger(__name__)

#: The session.info key a transaction sets to ask for the drain once it commits.
DRAIN_KEY = "ge_score_drain"
#: The session.info key that leaves the next commit's score rows for the drain.
LEAVE_KEY = "ge_score_left"
#: The start pass's name in logs, and the key of its one retry.
START_PASS = "score drain start pass"
_starter: Callable[[], Awaitable[None]] | None = None
#: The sessions this process's start pass reads; with none, no failure retries it.
_sessions: async_sessionmaker[AsyncSession] | None = None


def set_score_drain_starter(starter: Callable[[], Awaitable[None]] | None) -> None:
    """Name how this process starts the drain; with none it projects in its commit, and
    the start pass's retry is off."""
    global _starter, _sessions
    _starter = starter
    if starter is None:
        _sessions = None


def can_drain() -> bool:
    """Whether this process can ask for the drain, so a commit may leave rows queued."""
    return _starter is not None


def request_score_drain(session: AsyncSession) -> None:
    """Ask for the drain once this session's outermost commit succeeds."""
    session.sync_session.info[DRAIN_KEY] = True


def leave_to_drain(session: AsyncSession) -> None:
    """Have this session's next commit ask for the drain, where one can be asked, and
    project nothing: for a commit that only re-reads a trace, which hides no score."""
    session.info[LEAVE_KEY] = True


def start_score_drain() -> None:
    """Start the drain in the background; a failed start is logged, never raised, and
    the rows stay queued for the start pass's retry."""
    starter = _starter
    # Review (PR 04a, a commit with no running loop skips the start unretried) does not
    # hold: each process naming a starter commits on async sessions inside its loop; a
    # test STA-107 deleted showed a failed start after a real commit is retried.
    if starter is not None:
        run_beside(partial(_start, starter), "score drain start")


async def _start(starter: Callable[[], Awaitable[None]]) -> bool:
    """Start the drain, True when it started; a failure is logged and asks for the start
    pass's retry, which the queued rows wait for."""
    try:
        await starter()
    except Exception as exc:  # noqa: BLE001 -- the rows stay queued for the retry
        logger.warning("score drain start failed: %s: %s", type(exc).__name__, exc)
        _retry_start_pass()
        return False
    return True


def _retry_start_pass() -> None:
    """Ask for this process's one retry of its start pass: one drain takes everything
    that waits, so one retry covers every failed start."""
    if _sessions is not None:
        retry_beside(partial(ask_waiting_drain, _sessions), START_PASS, START_PASS)


async def ask_waiting_drain(sessions: async_sessionmaker[AsyncSession]) -> bool:
    """Start the drain when an untried change waits, and return True when it started
    one; a failed read or a failed start raises."""
    # Review (PR 04a, score_drain and score_projection import each other) does not hold
    # as a fault: a local import resolves at call time, so no import order matters, and
    # the rebuild's start pass reads analyze_stats the same way (Code rules 1 and 8).
    from ge_api.services import score_projection

    try:
        waits = await score_projection.queue_waits(sessions)
    except Exception:
        _retry_start_pass()
        raise
    starter = _starter
    if not waits or starter is None:
        return False
    # Review (PR 04a, a failed start in the retry re-arms it and leaves it asked again)
    # does not hold: `_retry` clears that ask before each attempt, and this raise is the
    # attempt's own failure, which doubles the wait as `ask_owed_rebuilds` does.
    if not await _start(starter):
        raise RuntimeError("score drain start failed")
    return True


def ask_waiting_beside(
    sessions: async_sessionmaker[AsyncSession], after: Awaitable[object] | None = None
) -> None:
    """Run `ask_waiting_drain` in the background once *after* ends, so it sees what a
    start-up projection left; its failure, or a later failed start, retries it."""
    global _sessions
    _sessions = sessions

    async def waiting() -> None:
        """Wait for *after*, whatever its outcome, then ask when a change waits."""
        if after is not None:
            await asyncio.gather(after, return_exceptions=True)
        await ask_waiting_drain(sessions)

    run_beside(waiting, START_PASS)


__all__ = [
    "DRAIN_KEY",
    "LEAVE_KEY",
    "START_PASS",
    "ask_waiting_beside",
    "ask_waiting_drain",
    "can_drain",
    "leave_to_drain",
    "request_score_drain",
    "set_score_drain_starter",
    "start_score_drain",
]
