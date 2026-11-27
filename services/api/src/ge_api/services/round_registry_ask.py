"""Asking for the round registry: a transaction that marks a dataset commits first, and
one workflow registers every marked dataset, one pass at a time."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.background import retry_beside, run_beside

logger = logging.getLogger(__name__)

#: The session.info key a transaction sets to ask for a registry pass once it commits.
REGISTRY_KEY = "ge_round_registry"
#: Names a failed ask's retry in logs and keys it, so a process runs one retry at once.
RETRY = "round registry ask retry"
_starter: Callable[[], Awaitable[None]] | None = None


def set_round_registry_starter(starter: Callable[[], Awaitable[None]] | None) -> None:
    """Name how this process asks for a pass; with none its commits ask for nothing."""
    global _starter
    _starter = starter


def request_round_registry(session: AsyncSession) -> None:
    """Ask for a registry pass once this session's outermost commit succeeds."""
    session.sync_session.info[REGISTRY_KEY] = True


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


__all__ = [
    "REGISTRY_KEY",
    "request_round_registry",
    "set_round_registry_starter",
    "start_round_registry",
]
