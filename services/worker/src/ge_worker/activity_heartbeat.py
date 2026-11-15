"""Heartbeat lifetime shared by job and plugin activity steps."""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any

from temporalio import activity

_HEARTBEAT_EVERY = 30.0


@contextlib.asynccontextmanager
async def heartbeating(details: Callable[[], Any] | None = None) -> AsyncIterator[None]:
    """Heartbeat while a step runs, with *details()* when given for a retry to resume
    from; a dead worker's step retries on its timeout."""
    if not activity.in_activity():
        yield
        return
    timeout = activity.info().heartbeat_timeout
    every = min(_HEARTBEAT_EVERY, timeout.total_seconds() / 4) if timeout else 30.0

    async def beat() -> None:
        """Pulse until the activity step exits or is cancelled."""
        while True:
            activity.heartbeat(*(() if details is None else (details(),)))
            await asyncio.sleep(every)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
