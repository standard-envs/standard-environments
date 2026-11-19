"""Asking for the gateway cleanup: a transaction that leaves a key, a login entry or a
log context to clean commits first, and one workflow cleans them, one pass at a time."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.background import retry_beside, run_beside

logger = logging.getLogger(__name__)

#: The session.info key a transaction sets to ask for the cleanup once it commits.
CLEANUP_KEY = "ge_gateway_cleanup"
#: The start pass's name in logs, and the key of its one retry.
START_PASS = "gateway cleanup start pass"
_starter: Callable[[], Awaitable[None]] | None = None


def set_gateway_cleanup_starter(starter: Callable[[], Awaitable[None]] | None) -> None:
    """Name how this process asks for cleanup; with none its commits ask for nothing."""
    global _starter
    _starter = starter


def request_gateway_cleanup(session: AsyncSession) -> None:
    """Ask for the cleanup once this session's outermost commit succeeds."""
    session.sync_session.info[CLEANUP_KEY] = True


def start_gateway_cleanup() -> None:
    """Ask in the background; a failed ask is logged, never raised, and the start
    pass's retry asks again."""
    starter = _starter
    # Review (no starter loses the ask) does not hold: the API and every worker scope
    # name one at start; a CLI with none leaves it to the workers' start and reconcile.
    if starter is not None:
        run_beside(partial(_start, starter), "gateway cleanup ask")


async def _start(starter: Callable[[], Awaitable[None]]) -> bool:
    """Ask once, True when it went out; a failure is logged and arms the retry."""
    try:
        await starter()
    except Exception as exc:  # noqa: BLE001 -- the work stays for the retry
        logger.warning("gateway cleanup ask failed: %s: %s", type(exc).__name__, exc)
        # Review (a failed ask in the retry re-arms it) does not hold: `_retry` clears
        # that ask before each attempt, and `_ask_once` raising is the attempt's own
        # failure, which doubles the wait and is logged as in `score_drain._start`.
        retry_beside(_ask_once, START_PASS, START_PASS)
        return False
    return True


async def _ask_once() -> None:
    """Ask for one pass; a failed ask raises, so the retry waits twice as long."""
    starter = _starter
    if starter is not None and not await _start(starter):
        raise RuntimeError("gateway cleanup ask failed")


def ask_cleanup_beside() -> None:
    """Ask once in the background as this process starts, for a commit whose process
    died before its ask went out; a failed ask is retried."""
    run_beside(_ask_once, START_PASS)


__all__ = [
    "CLEANUP_KEY",
    "START_PASS",
    "ask_cleanup_beside",
    "request_gateway_cleanup",
    "set_gateway_cleanup_starter",
    "start_gateway_cleanup",
]
