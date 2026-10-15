"""Shared admission budgets for public and private leaderboard reads."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from weakref import WeakValueDictionary

from ge_api.performance import measure_stage

PROCESS_SLOTS = asyncio.Semaphore(4)
PRINCIPAL_SLOTS: WeakValueDictionary[str, asyncio.Semaphore] = WeakValueDictionary()
DEADLINE_SECONDS = 10.0


@asynccontextmanager
async def admission(slot: asyncio.Semaphore) -> AsyncIterator[None]:
    """Time admission independently of the query, releasing slots on cancellation."""
    async with AsyncExitStack() as stack:
        with measure_stage("queue_ms"):
            await stack.enter_async_context(slot)
            await stack.enter_async_context(PROCESS_SLOTS)
        yield
