"""The control worker's wake of its deployment's job dispatcher."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from ge_api.services.ask_consumer import (
    FIRST_BACKOFF_SECONDS,
    LAST_BACKOFF_SECONDS,
    rest,
)
from ge_api.services.worker_wakes import (
    DISPATCHER_SUBJECT,
    wait_for_change,
    worker_wakes,
)

logger = logging.getLogger(__name__)


async def dispatcher_wakes(
    wake: Callable[[], Awaitable[None]], deployment: str, stop: asyncio.Event
) -> None:
    """Wake the dispatcher at start, on reconnect and as each commit notifies it."""
    backoff = FIRST_BACKOFF_SECONDS
    subjects = [DISPATCHER_SUBJECT, f"{DISPATCHER_SUBJECT}{deployment}"]
    with worker_wakes.subscription(subjects) as changed:
        while not stop.is_set():
            changed.clear()
            if worker_wakes.available:
                try:
                    await wake()
                    backoff = FIRST_BACKOFF_SECONDS
                except Exception:  # noqa: BLE001 -- the rows keep the work
                    logger.exception("dispatcher wake failed")
                    await rest(stop, backoff)
                    backoff = min(LAST_BACKOFF_SECONDS, backoff * 2)
                    continue
            await wait_for_change(changed, stop, None)
