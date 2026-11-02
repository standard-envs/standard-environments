"""The public site's catalog counts: the ledger row, and the harness roster's size."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.adapters.harbor_roster import native_agent_definitions
from ge_api.db.tables import SiteCounts

logger = logging.getLogger(__name__)


class SiteCountsOut(BaseModel):
    """The landing's three counts; `harnesses` is null until an API start counts it."""

    benchmarks: int
    tasks: int
    harnesses: int | None
    updated_at: datetime


async def read_site_counts(session: AsyncSession) -> SiteCountsOut:
    """The ledger row as the triggers last left it; the migration always creates it."""
    row = (await session.execute(sa.select(SiteCounts))).scalar_one()
    return SiteCountsOut(
        benchmarks=row.benchmarks,
        tasks=row.tasks,
        harnesses=row.harnesses,
        updated_at=row.updated_at,
    )


async def record_harness_count(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    """Store the installed roster's size when it changed, as a Harbor pin move does."""
    try:
        count = len(await asyncio.to_thread(native_agent_definitions))
        async with sessionmaker() as session:
            await session.execute(
                sa.update(SiteCounts)
                .where(SiteCounts.harnesses.is_distinct_from(count))
                .values(harnesses=count, updated_at=sa.func.now())
            )
            await session.commit()
    except Exception:
        # Boot must not fail over a landing figure; the row keeps the last count.
        logger.warning("could not record the harness count", exc_info=True)


async def cancel_harness_count(task: asyncio.Task[None] | None) -> None:
    """Shutdown: cancel and await the roster count so its session closes before the
    engine is disposed (Gitar, PR 1405)."""
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
