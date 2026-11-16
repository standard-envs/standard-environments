"""Starting work beside its requester, so it never holds them up or fails them."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Hashable
from typing import Any

logger = logging.getLogger(__name__)

#: Seconds before a failed start's first retry; each retry after it waits twice as long.
FIRST_RETRY_WAIT = 1.0

_running: set[asyncio.Task[object]] = set()
_retrying: set[Hashable] = set()


def run_beside(start: Callable[[], Awaitable[None]], what: str) -> None:
    """Run *start* in the background; with no running loop it is skipped, and a failure
    is logged, since each caller's row stays for its next ask."""
    _beside(_run(start, what))


def retry_beside(
    start: Callable[[], Awaitable[None]], what: str, key: Hashable
) -> None:
    """`run_beside`, trying a failed *start* again after a wait that doubles until it
    succeeds or the process exits; one retry per *key* is in flight at a time."""
    _beside(_retry(start, what, key))


def _beside(work: Coroutine[Any, Any, object]) -> None:
    """Run *work* as a tracked task, or close it unrun with no running loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        work.close()
        return
    task = loop.create_task(work)
    _running.add(task)
    task.add_done_callback(_running.discard)


async def start_beside(start: Callable[[], Awaitable[None]], what: str) -> None:
    """`run_beside` as a response background task: Starlette runs a sync task in a
    thread with no event loop, where `run_beside` would skip the work."""
    run_beside(start, what)


async def drain_beside() -> None:
    """Wait for the background starts still running, before a short process ends."""
    # Review (PR 04, a start that keeps failing hangs this) does not hold: its one
    # caller, the CLI, starts through `_ask_after_command`, which never raises.
    await asyncio.gather(*_running, return_exceptions=True)


async def stop_beside() -> None:
    """Cancel this loop's background starts and wait for them, before a process disposes
    its engine; each caller's row keeps the work for its next ask or start pass."""
    loop = asyncio.get_running_loop()
    tasks = [task for task in _running if task.get_loop() is loop]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _run(start: Callable[[], Awaitable[None]], what: str) -> bool:
    """Await *start*, keeping its failure out of the writer; True when it succeeded."""
    try:
        await start()
    except Exception as exc:  # noqa: BLE001 -- the caller's row stays for the next ask
        logger.warning("%s failed: %s: %s", what, type(exc).__name__, exc)
        return False
    return True


async def _retry(
    start: Callable[[], Awaitable[None]], what: str, key: Hashable
) -> None:
    """Await *start*, and after a failure keep trying on a doubling wait, unless a retry
    for *key* is already waiting, since that retry makes the same start."""
    # Review (PR 04, a later start for a waiting key is dropped) does not hold: one
    # retry per owner is the design, a rebuild's starts differ only in `run_finished`,
    # which shortens a 30 s gap, and the mark keeps the work.
    if await _run(start, what) or key in _retrying:
        return
    _retrying.add(key)
    wait = FIRST_RETRY_WAIT
    try:
        while True:
            # polling-allowed: retry _retry failure-only backoff after a failed start
            await asyncio.sleep(wait)
            if await _run(start, f"{what} retry after {wait:g} s"):
                return
            wait *= 2
    finally:
        _retrying.discard(key)
