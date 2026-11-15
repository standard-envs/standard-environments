"""Starting work beside its requester, so it never holds them up or fails them."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

_running: set[asyncio.Task[None]] = set()


def run_beside(start: Callable[[], Awaitable[None]], what: str) -> None:
    """Run *start* in the background; with no running loop it is skipped, and a failure
    is logged, since each caller's row stays for its next ask."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_run(start, what))
    _running.add(task)
    task.add_done_callback(_running.discard)


async def start_beside(start: Callable[[], Awaitable[None]], what: str) -> None:
    """`run_beside` as a response background task: Starlette runs a sync task in a
    thread with no event loop, where `run_beside` would skip the work."""
    run_beside(start, what)


async def drain_beside() -> None:
    """Wait for the background starts still running, before a short process ends."""
    await asyncio.gather(*_running, return_exceptions=True)


async def _run(start: Callable[[], Awaitable[None]], what: str) -> None:
    """Await *start*, keeping its failure out of the writer."""
    try:
        await start()
    except Exception as exc:  # noqa: BLE001 -- the caller's row stays for the next ask
        logger.warning("%s failed: %s: %s", what, type(exc).__name__, exc)
