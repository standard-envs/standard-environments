"""Asking for the round registry: a transaction that marks a dataset commits first, and
one workflow registers every marked dataset, one pass at a time."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from functools import partial

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session, SessionTransaction

from ge_api.db.background import retry_beside, run_beside
from ge_api.db.tables import RoundRegistryMark

logger = logging.getLogger(__name__)

#: The session.info key holding each transaction that asked for a pass at its commit.
REGISTRY_KEY = "ge_round_registry"
#: Names a failed ask's retry in logs and keys it, so a process runs one retry at once.
RETRY = "round registry ask retry"
#: Names the start pass in logs and keys its retry after a failed read.
START_PASS = "round registry start pass"
_starter: Callable[[], Awaitable[None]] | None = None


def set_round_registry_starter(starter: Callable[[], Awaitable[None]] | None) -> None:
    """Name how this process asks for a pass; with none its commits ask for nothing."""
    global _starter
    _starter = starter


def request_round_registry(session: AsyncSession) -> None:
    """Ask for a registry pass once this session's outermost commit succeeds."""
    sync = session.sync_session
    owner = sync.get_nested_transaction() or sync.get_transaction()
    sync.info.setdefault(REGISTRY_KEY, set()).add(owner)


def forget_rolled_back(session: Session, ended: SessionTransaction) -> None:
    """Drop the asks of *ended*, which just rolled back, and of savepoints inside it."""
    asks = session.info.get(REGISTRY_KEY)
    if asks is not None:
        asks.difference_update({owner for owner in asks if _within(owner, ended)})


def _within(owner: SessionTransaction | None, ended: SessionTransaction) -> bool:
    """Whether *owner* is *ended* or a savepoint opened inside it."""
    while owner is not None:
        if owner is ended:
            return True
        owner = owner.parent
    return False


def start_round_registry() -> None:
    """Ask in the background; a failed ask is logged, never raised, and retried."""
    starter = _starter
    if starter is not None:
        run_beside(partial(_start, starter), "round registry ask")


async def _start(starter: Callable[[], Awaitable[None]]) -> bool:
    """Ask once, True when it went out; a failure is logged and arms the retry."""
    try:
        await starter()
    except Exception as exc:  # noqa: BLE001 -- the marks stay for the retry
        logger.warning("round registry ask failed: %s: %s", type(exc).__name__, exc)
        retry_beside(_ask_once, RETRY, RETRY)
        return False
    return True


async def _ask_once() -> None:
    """Ask for one pass; a failed ask raises, so the retry waits twice as long."""
    starter = _starter
    if starter is not None and not await _start(starter):
        raise RuntimeError("round registry ask failed")


async def marks_wait(sessions: async_sessionmaker[AsyncSession]) -> bool:
    """Whether any dataset waits for a registry pass; a failed read raises."""
    async with sessions() as session:
        marked = sa.select(RoundRegistryMark.mark_id).exists()
        return bool(await session.scalar(sa.select(marked)))


async def ask_when_marked(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Ask for a pass when a mark waits; a failed read arms this pass's retry and
    raises, and a failed ask arms its own."""
    try:
        waits = await marks_wait(sessions)
    except Exception:
        retry_beside(partial(ask_when_marked, sessions), START_PASS, START_PASS)
        raise
    if waits:
        await _ask_once()


def ask_marked_beside(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Ask once in the background as this process starts, for marks whose commit's
    process died before its ask went out."""
    run_beside(partial(ask_when_marked, sessions), START_PASS)


__all__ = [
    "REGISTRY_KEY",
    "START_PASS",
    "ask_marked_beside",
    "ask_when_marked",
    "forget_rolled_back",
    "marks_wait",
    "request_round_registry",
    "set_round_registry_starter",
    "start_round_registry",
]
