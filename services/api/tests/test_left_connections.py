"""A caller who leaves while the pool hands out a connection gives its place back."""

import asyncio
import gc
import time
from collections.abc import Iterator
from typing import Any

import anyio
import asyncpg
import pytest
from sqlalchemy.dialects.postgresql import asyncpg as adapter
from sqlalchemy.util.concurrency import await_only, greenlet_spawn

from ge_api.performance import TimedAsyncAdaptedQueuePool


class _Driver:
    """An asyncpg connection that never answers the step named in `stuck_at`."""

    def __init__(self) -> None:
        """Start open and answering."""
        self.stuck_at = ""
        self.reached = asyncio.Event()
        self.closed = False

    async def _step(self, name: str) -> None:
        """Answer *name* after one turn of the loop, or never."""
        await asyncio.sleep(0)
        if name == self.stuck_at:
            self.reached.set()
            await asyncio.Event().wait()

    def transaction(self, **_: Any) -> "_Driver":
        """Stand in for the transaction the ping runs in."""
        return self

    async def start(self) -> None:
        """Begin the ping's transaction."""
        await self._step("begin")

    async def fetchrow(self, _sql: str) -> None:
        """Run the ping's own statement."""
        await self._step("statement")

    async def rollback(self) -> None:
        """End the ping's transaction."""
        await self._step("rollback")

    async def close(self, timeout: float | None = None) -> None:
        """Say goodbye to the server."""
        await self._step("close")
        self.closed = True

    def terminate(self) -> None:
        """Drop the socket at once."""
        self.closed = True

    def is_closed(self) -> bool:
        """Whether the connection is gone."""
        return self.closed


@pytest.fixture(autouse=True)
def _no_collection() -> Iterator[None]:
    """Keep a garbage collection from returning a place the pool itself lost."""
    gc.disable()
    yield
    gc.enable()


async def _pool_with_one_idle() -> tuple[TimedAsyncAdaptedQueuePool, _Driver]:
    """The application's pool with a single place, whose connection was used once."""
    dbapi = adapter.AsyncAdapt_asyncpg_dbapi(asyncpg)
    drivers: list[_Driver] = []

    def create() -> Any:
        """Open a connection as the dialect does, inside the pool's greenlet."""
        drivers.append(_Driver())
        await_only(asyncio.sleep(0))
        return adapter.AsyncAdapt_asyncpg_connection(dbapi, drivers[-1])

    pool = TimedAsyncAdaptedQueuePool(
        create,
        pool_size=1,
        max_overflow=0,
        timeout=0.05,
        pre_ping=True,
        dialect=adapter.PGDialect_asyncpg(dbapi=dbapi),
    )
    await _use(pool)
    return pool, drivers[0]


async def _use(pool: TimedAsyncAdaptedQueuePool) -> None:
    """Take a connection and give it back, as a served request does."""
    held = await greenlet_spawn(pool.connect)
    await greenlet_spawn(held.close)


@pytest.mark.parametrize("step", ["begin", "statement", "rollback", "close"])
async def test_a_reader_who_leaves_a_checkout_gives_its_place_back(step: str) -> None:
    """Starlette's cancel scope cancels again at every await, also in the clean-up."""
    pool, driver = await _pool_with_one_idle()
    driver.stuck_at = step
    if step == "close":
        # The pool replaces what it opened before this moment, so it closes the old one.
        pool._invalidate_time = time.time() + 1
    async with anyio.create_task_group() as request:
        request.start_soon(greenlet_spawn, pool.connect)
        await asyncio.wait_for(driver.reached.wait(), 1)
        request.cancel_scope.cancel()
    assert pool.checkedout() == 0
    await _use(pool)


async def test_a_checkout_cancelled_once_still_gives_its_place_back() -> None:
    """A plain task cancel, which is not repeated, never lost the place."""
    pool, driver = await _pool_with_one_idle()
    driver.stuck_at = "statement"
    checkout = asyncio.create_task(greenlet_spawn(pool.connect))
    await asyncio.wait_for(driver.reached.wait(), 1)
    checkout.cancel()
    with pytest.raises(asyncio.CancelledError):
        await checkout
    assert pool.checkedout() == 0
    await _use(pool)
