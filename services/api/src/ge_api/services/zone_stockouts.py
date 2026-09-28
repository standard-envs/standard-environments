"""Recent zone stock-outs, read once for the worker's ranker and the runs page."""

from __future__ import annotations

from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import GcpZoneStockout
from ge_core.gcp_batch.placement import STOCKOUT_TTL_SECONDS

__all__ = ["recent_zone_stockouts"]


async def recent_zone_stockouts(
    session: AsyncSession,
) -> dict[tuple[str, str], datetime]:
    """Marks younger than the TTL: `(zone, machine_type) -> observed_at`."""
    rows = await session.execute(
        sa.select(
            GcpZoneStockout.zone,
            GcpZoneStockout.machine_type,
            GcpZoneStockout.observed_at,
        ).where(
            GcpZoneStockout.observed_at
            > sa.func.now() - timedelta(seconds=STOCKOUT_TTL_SECONDS)
        )
    )
    return {(zone, shape): at for zone, shape, at in rows}
