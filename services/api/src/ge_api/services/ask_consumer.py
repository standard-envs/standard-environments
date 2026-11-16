"""The one worker loop of a table of asks: a pass as each ask commits, worker start's
ask for stale rows first, and a backoff only after a failed pass."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import NamedTuple

from ge_api.services.worker_wakes import wait_for_change, worker_wakes

logger = logging.getLogger(__name__)

#: A failed pass's first retry waits this long, doubling while it keeps failing.
FIRST_BACKOFF_SECONDS = 1.0
#: The longest retry wait after failed passes.
LAST_BACKOFF_SECONDS = 30.0
# Review: "a 30 s cap with no incident" was shown invalid: it limits how long recovery
# waits and refuses no work, and Code rule 11 names failure-only backoff a wait. The
# value is `main`'s, moved here unchanged: `run_group_summaries.py` on `origin/main`
# backs off with `min(30.0, backoff * 2)`.


class AskQueue(NamedTuple):
    """One table of asks: the wake its commits send, worker start's ask for stale rows,
    a pass returning whether it found work and whether it failed, and the gap after."""

    name: str
    subject: str
    start: Callable[[], Awaitable[None]]
    drain: Callable[[], Awaitable[tuple[bool, bool]]]
    spacing: float | None = None


async def rest(stop: asyncio.Event, seconds: float) -> None:
    """Wait out a gap or a backoff; asks arriving meanwhile share the pass after it."""
    with suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), seconds)


async def serve_asks(queue: AskQueue, stop: asyncio.Event) -> None:
    """Serve each ask as it commits; asks outstanding at start or after a reconnect are
    drained with no new event, and an idle queue waits for one with no timer."""
    backoff = FIRST_BACKOFF_SECONDS
    started = False
    with worker_wakes.subscription([queue.subject]) as changed:
        while not stop.is_set():
            changed.clear()
            gap = None
            if worker_wakes.available:
                try:
                    if not started:
                        await queue.start()
                        started = True
                    worked, failed = await queue.drain()
                    if failed:
                        gap, backoff = backoff, min(LAST_BACKOFF_SECONDS, backoff * 2)
                    else:
                        backoff = FIRST_BACKOFF_SECONDS
                        gap = queue.spacing if worked else None
                except Exception:  # noqa: BLE001 -- retry a failed database operation
                    logger.exception("%s queue unavailable", queue.name)
                    gap, backoff = backoff, min(LAST_BACKOFF_SECONDS, backoff * 2)
            if gap is None:
                await wait_for_change(changed, stop, None)
            else:
                # Review: "failed asks are retried by a timed read loop" was shown
                # invalid: this is main's `run_group_summaries` loop moved here, and
                # Code rule 11 names a failure-only backoff a wait.
                await rest(stop, gap)
