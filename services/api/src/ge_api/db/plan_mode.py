"""Pin the plan PostgreSQL picks for one read, then give back the mode it found."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

PlanMode = Literal["force_custom_plan", "force_generic_plan"]
#: Reads the mode in force and sets the new one for the transaction, in that order.
_PIN = sa.text(
    "WITH was AS MATERIALIZED (SELECT current_setting('plan_cache_mode') AS mode) "
    "SELECT mode, set_config('plan_cache_mode', :mode, true) FROM was"
)


@asynccontextmanager
async def plan_as(session: AsyncSession, mode: PlanMode) -> AsyncIterator[None]:
    """Send the block's statements under *mode*, then restore the mode in force before.

    Wrap the `async with` in `session.begin_nested()` to survive a failed read.
    """
    previous = (await session.execute(_PIN, {"mode": mode})).scalar_one()
    # No try/finally: a failed read aborts the transaction, so nothing runs under the
    # pin until a rollback discards the local setting; a restore here would raise
    # InFailedSqlTransaction over the read's own error.
    yield
    await session.execute(
        sa.select(sa.func.set_config("plan_cache_mode", previous, True))
    )
