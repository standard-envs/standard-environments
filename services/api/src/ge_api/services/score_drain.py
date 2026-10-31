"""Starting the drain of bulk score changes: a transaction that queues several families
commits with its rows queued, and one workflow projects them, one family per commit."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.background import run_beside

#: The session.info key a transaction sets to ask for the drain once it commits.
DRAIN_KEY = "ge_score_drain"
_starter: Callable[[], Awaitable[None]] | None = None


def set_score_drain_starter(starter: Callable[[], Awaitable[None]] | None) -> None:
    """Name how this process starts the drain; with none it projects in its commit."""
    global _starter
    _starter = starter


def can_drain() -> bool:
    """Whether this process can ask for the drain, so a commit may leave rows queued."""
    return _starter is not None


def request_score_drain(session: AsyncSession) -> None:
    """Ask for the drain once this session's outermost commit succeeds."""
    session.sync_session.info[DRAIN_KEY] = True


def start_score_drain() -> None:
    """Start the drain in the background; a failed start is logged, never raised, and
    the rows stay queued for the batched sweep."""
    if _starter is not None:
        run_beside(_starter, "score drain start")


async def ask_score_drain() -> None:
    """Ask from the batched sweep, whose next pass asks again if this one fails."""
    if _starter is not None:
        await _starter()


__all__ = [
    "DRAIN_KEY",
    "ask_score_drain",
    "can_drain",
    "request_score_drain",
    "set_score_drain_starter",
    "start_score_drain",
]
