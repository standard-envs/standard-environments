"""Sync public GCP SKU prices from the Catalog API into `compute_prices` as
`source='catalog'` rows, which estimates prefer over `bill_export` rows."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import ComputePrice
from ge_core.adapters.price_catalog import CatalogPrice
from ge_core.metering.pricing import prices_sku, same_price
from ge_core.metering.usage import IMPORT_LOCK, PriceSource


class Catalog(Protocol):
    """The part of `PriceCatalog` the sync reads."""

    async def prices(self) -> list[CatalogPrice]:
        """All regional SKU prices for configured services."""
        ...


async def sync_catalog_prices(
    sessions: async_sessionmaker[AsyncSession],
    catalog: Catalog,
    *,
    today: date,
) -> int:
    """Fetch Catalog prices off-transaction, then write moved rows under lock."""
    items = await catalog.prices()
    if not items:
        return 0
    async with sessions() as session, session.begin():
        await session.execute(
            sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(IMPORT_LOCK)))
        )
        return await import_catalog_prices(session, items, today=today)


async def import_catalog_prices(
    session: AsyncSession, items: Sequence[CatalogPrice], *, today: date
) -> int:
    """Insert `source='catalog'` rows whose price moved beyond `PRICE_TOLERANCE`."""
    if not items:
        return 0
    existing = await session.execute(
        sa.select(
            ComputePrice.sku,
            ComputePrice.region,
            ComputePrice.unit,
            ComputePrice.unit_price,
        )
        .distinct(ComputePrice.sku, ComputePrice.region, ComputePrice.unit)
        .where(
            ComputePrice.source == PriceSource.CATALOG,
            ComputePrice.effective_from <= today,
        )
        .order_by(
            ComputePrice.sku,
            ComputePrice.region,
            ComputePrice.unit,
            ComputePrice.effective_from.desc(),
            ComputePrice.recorded_at.desc(),
            ComputePrice.price_id.desc(),
        )
    )
    latest = {
        (sku, region, unit): Decimal(price)
        for sku, region, unit, price in existing.tuples()
    }
    deduped: dict[tuple[str, str, str], CatalogPrice] = {}
    for item in items:
        if item.unit_price < 0 or not prices_sku(item.sku):
            continue
        key = (item.sku, item.region, item.unit)
        prior = deduped.get(key)
        # Prefer higher price, breaking ties by smaller sku_id for order independence.
        if prior is None or (
            item.unit_price > prior.unit_price
            or (item.unit_price == prior.unit_price and item.sku_id < prior.sku_id)
        ):
            deduped[key] = item
    rows: list[dict[str, Any]] = []
    for (sku, region, unit), item in sorted(deduped.items()):
        held = latest.get((sku, region, unit))
        if held is not None and same_price(item.unit_price, held):
            continue
        effective_from = (
            min(item.effective_date, today)
            if item.effective_date is not None
            else today
        )
        rows.append(
            {
                "source": PriceSource.CATALOG,
                "sku": sku,
                "sku_id": item.sku_id,
                "region": region,
                "unit": unit,
                "unit_price": item.unit_price,
                "effective_from": effective_from,
            }
        )
    if not rows:
        return 0
    await session.execute(
        sa.insert(ComputePrice), rows, execution_options={"render_nulls": True}
    )
    return len(rows)


__all__ = ["Catalog", "import_catalog_prices", "sync_catalog_prices"]
