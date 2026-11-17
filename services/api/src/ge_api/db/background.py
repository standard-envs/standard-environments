"""Starting work beside its requester, so it never holds them up or fails them."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Hashable, Sequence
from functools import partial
from typing import Any

logger = logging.getLogger(__name__)

#: Seconds before a failure's first retry; each retry after it waits twice as long.
FIRST_RETRY_WAIT = 1.0
#: Temporal RPCs one pass keeps in flight at once.
FAN_OUT = 20

_running: set[asyncio.Task[object]] = set()
#: Each key's latest retry, and the keys a failure asked again since its attempt began.
_retries: dict[Hashable, asyncio.Task[object]] = {}
_asked_again: set[Hashable] = set()


async def fan_out[T](items: Sequence[T], act: Callable[[T], Awaitable[bool]]) -> int:
    """Run `act` over `items`, at most `FAN_OUT` at once; how many returned True."""
    gate = asyncio.Semaphore(FAN_OUT)

    async def bounded(item: T) -> bool:
        async with gate:
            return await act(item)

    return sum(await asyncio.gather(*(bounded(item) for item in items)))


def run_beside(start: Callable[[], Awaitable[object]], what: str) -> None:
    """Run *start* in the background; with no running loop it is skipped, and a failure
    is logged, since each caller's row stays for its next ask."""
    _beside(_run(start, what))


def retry_beside(
    attempt: Callable[[], Awaitable[object]], what: str, key: Hashable
) -> None:
    """After a failure, run *attempt* on a doubling wait until one succeeds with no
    failure meanwhile; while *key*'s retry is unfinished, a failure asks it again."""
    retry = _retries.get(key)
    if retry is not None and not retry.done():
        _asked_again.add(key)
        return
    task = _beside(_retry(attempt, what, key))
    if task is not None:
        _retries[key] = task
        task.add_done_callback(partial(_forget_retry, key))


def _forget_retry(key: Hashable, task: asyncio.Task[object]) -> None:
    """Drop *key*'s entry once its retry ends, unless a newer retry replaced it."""
    if _retries.get(key) is task:
        del _retries[key]


def run_beside_retrying(
    attempt: Callable[[], Awaitable[object]], what: str, key: Hashable | None = None
) -> None:
    """Run *attempt* in the background; a failure is logged, and `retry_beside` runs it
    again on a doubling wait under *key* (default *what*) until one succeeds."""

    async def first() -> None:
        """Run *attempt* once, asking for its retry when it fails."""
        try:
            await attempt()
        except Exception:
            retry_beside(attempt, what, what if key is None else key)
            raise

    run_beside(first, what)


def _beside(work: Coroutine[Any, Any, object]) -> asyncio.Task[object] | None:
    """Run *work* as a tracked task, or close it unrun with no running loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        work.close()
        return None
    task = loop.create_task(work)
    _running.add(task)
    task.add_done_callback(_running.discard)
    return task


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


async def _run(start: Callable[[], Awaitable[object]], what: str) -> bool:
    """Await *start*, keeping its failure out of the writer; True when it succeeded."""
    try:
        await start()
    except Exception as exc:  # noqa: BLE001 -- the caller's row stays for the next ask
        logger.warning("%s failed: %s: %s", what, type(exc).__name__, exc)
        return False
    return True


async def _retry(
    attempt: Callable[[], Awaitable[object]], what: str, key: Hashable
) -> None:
    """Wait, then run *attempt*; when it fails, or another failure is reported while it
    runs, double the wait and run it again."""
    wait = FIRST_RETRY_WAIT
    while True:
        # polling-allowed: retry _retry failure-only backoff after a failed start
        await asyncio.sleep(wait)
        _asked_again.discard(key)
        if await _run(attempt, f"{what} retry after {wait:g} s") and (
            key not in _asked_again
        ):
            return
        wait *= 2
