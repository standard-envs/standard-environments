"""Heartbeat lifetime shared by job, plugin and dataset activity steps."""

import asyncio
import contextlib
from collections.abc import AsyncIterator

from temporalio import activity

_HEARTBEAT_EVERY = 30.0


@contextlib.asynccontextmanager
async def heartbeating() -> AsyncIterator[None]:
    """Heartbeat while a step runs; a dead worker's step retries on its timeout."""
    if not activity.in_activity():
        yield
        return
    timeout = activity.info().heartbeat_timeout
    every = min(_HEARTBEAT_EVERY, timeout.total_seconds() / 4) if timeout else 30.0

    async def beat() -> None:
        """Pulse until the activity step exits or is cancelled, repeating the details
        the last try left so a retry's keepalive never erases them."""
        while True:
            # Review: a marker recorded after the attempt began is overwritten by the
            # next pulse; the three release steps raise right after
            # `escalate_stuck_release`, so none outlives a pulse.
            activity.heartbeat(*activity.info().heartbeat_details)
            # polling-allowed: lease-expiry heartbeating.beat keepalive, reads nothing
            await asyncio.sleep(every)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
