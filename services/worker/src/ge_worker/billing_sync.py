"""Import the billing export into `compute_bill_lines`, a day of export at a time.

Each window (since, until] of export time is read whole, then written in one short
transaction with no BigQuery call inside it. The newest imported `exported_at` is the
watermark, so a restart rereads only rows no committed window holds (KTD11, KTD12).
Partitions follow export day (probe `2026-10-18-partition-vs-export-time.txt`), so
late restatements of old usage arrive in new partitions and new windows.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import ComputeBillLine, ComputeMonthClose, ComputePrice
from ge_api.services.compute_usage import transfer_price_evidence
from ge_core.adapters.billing_export import ExportLine
from ge_core.metering.cost_classes import COST_CLASS_VERSION, BillLineFacts, classify
from ge_core.metering.pricing import (
    GLOBAL_REGION,
    TRANSFER_SKU,
    learned_price,
    learns_price,
    price_region_for,
    same_price,
    transfer_kind_of,
)
from ge_core.metering.usage import IMPORT_LOCK, PriceSource, next_month

logger = logging.getLogger(__name__)

#: The books start with the markup's first row; the first sync imports from here.
BILLING_START = datetime(2026, 8, 1, tzinfo=UTC)
#: One window per transaction: a day of export, so no transaction waits on BigQuery.
WINDOW = timedelta(days=1)
#: Keys looked up per query: asyncpg refuses more than 32,767 bind parameters in one
#: (PR 1053's 32,800-line window test hit it), so a large day is checked in batches.
KEYS_PER_LOOKUP = 10_000
#: Rows newer than this may not be readable yet; the next sync takes them.
EXPORT_LAG = timedelta(hours=1)


class Export(Protocol):
    """The part of `BillingExport` the sync reads."""

    def pages(
        self, since: datetime, until: datetime
    ) -> AsyncIterator[list[ExportLine]]:
        """Each import key with rows exported in (*since*, *until*], page by page."""
        ...


def line_key(line: ExportLine) -> str:
    """The KTD12 import key: usage day, service, SKU, resource and the job labels."""
    parts = (
        line.usage_date.isoformat(),
        line.service,
        line.sku_id,
        line.resource_name,
        line.batch_job_id,
        line.ge_job_id,
        line.ge_phase,
    )
    return hashlib.sha256("\x1f".join(p or "" for p in parts).encode()).hexdigest()


async def watermark(session: AsyncSession) -> datetime | None:
    """The newest export time any committed window imported."""
    return await session.scalar(sa.select(sa.func.max(ComputeBillLine.exported_at)))


async def sync_billing(
    sessions: async_sessionmaker[AsyncSession],
    export: Export,
    *,
    now: datetime,
) -> int:
    """Import every export window up to *now* less the lag; the lines written."""
    async with sessions() as session:
        since = await watermark(session) or BILLING_START
    end = now - EXPORT_LAG
    written = 0
    while since < end:
        until = min(since + WINDOW, end)
        lines = [line async for page in export.pages(since, until) for line in page]
        async with sessions() as session, session.begin():
            await session.execute(
                sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(IMPORT_LOCK)))
            )
            current = await watermark(session)
            if current is not None and current > since:
                # Another sync committed past this window's start while it was read.
                since = current
                continue
            written += await import_window(session, lines)
        since = until
    return written


async def import_window(session: AsyncSession, lines: Sequence[ExportLine]) -> int:
    """Write one window's lines and refresh price rows from them; the lines written."""
    if not lines:
        return 0
    run_id = uuid4()
    closed = set(await session.scalars(sa.select(ComputeMonthClose.invoice_month)))
    keyed = sorted(
        ((line_key(line), line) for line in lines),
        key=lambda pair: (pair[0], pair[1].invoice_month),
    )
    keys = sorted({key for key, _ in keyed})
    seen: set[str] = set()
    for start in range(0, len(keys), KEYS_PER_LOOKUP):
        seen.update(
            await session.scalars(
                sa.select(ComputeBillLine.line_key)
                .where(
                    ComputeBillLine.line_key.in_(keys[start : start + KEYS_PER_LOOKUP])
                )
                .distinct()
            )
        )
    rows: list[dict[str, Any]] = []
    for key, line in keyed:
        booked = line.invoice_month
        while booked in closed:
            booked = next_month(booked)
        cost_class, row_name = classify(
            BillLineFacts(
                service=line.service,
                sku=line.sku,
                resource_name=line.resource_name,
                has_job_label=bool(line.ge_job_id or line.batch_job_id),
                batch_job_id=line.batch_job_id,
            )
        )
        rows.append(
            dict(
                line_key=key,
                usage_date=line.usage_date,
                invoice_month=line.invoice_month,
                booked_month=booked,
                service=line.service,
                sku=line.sku,
                sku_id=line.sku_id,
                region=line.region,
                resource_name=line.resource_name,
                batch_job_id=line.batch_job_id,
                ge_job_id=line.ge_job_id,
                ge_phase=line.ge_phase,
                usage_amount=line.usage_amount,
                usage_unit=line.usage_unit,
                cost_micros=line.cost_micros,
                credits_micros=line.credits_micros,
                cost_class=cost_class,
                cost_class_row=row_name,
                cost_class_version=COST_CLASS_VERSION,
                # A later window's line for a key already held changes its total.
                is_restatement=key in seen,
                exported_at=line.exported_at,
                import_run_id=run_id,
            )
        )
        seen.add(key)
    # A key left out for None would start a new statement at each change of shape.
    await session.execute(
        sa.insert(ComputeBillLine), rows, execution_options={"render_nulls": True}
    )
    await _refresh_prices(session, [r for r in rows if not r["is_restatement"]])
    return len(rows)


async def _refresh_prices(
    session: AsyncSession, rows: Sequence[Mapping[str, Any]]
) -> None:
    """Insert a dated price row for each SKU whose learned unit price moved (KTD6),
    one learned price per usage date, oldest first."""
    totals: dict[tuple[str, str, str | None, str, date], tuple[Decimal, Decimal]] = {}
    sku_ids: dict[tuple[str, str, str | None, str, date], str] = {}
    for row in rows:
        sku, micros, used = row["sku"], row["cost_micros"], row["usage_amount"]
        if micros <= 0 or used <= 0:
            continue  # free or rounded away
        if not learns_price(sku, row["service"], row["sku_id"]):
            continue  # no estimate prices it, or another service bills the name
        # Addresses and global transfer SKUs price under `global` whatever region the
        # export names, so one day's lines learn one price under one sku id.
        is_global = price_region_for(sku, None) == GLOBAL_REGION
        region = GLOBAL_REGION if is_global else row["region"]
        day = row["usage_date"]
        key = (sku, "" if is_global else row["sku_id"], region, row["usage_unit"], day)
        cost, amount = totals.get(key, (Decimal(0), Decimal(0)))
        totals[key] = (cost + Decimal(micros) / 1_000_000, amount + used)
        # The smallest sku id, so the stored one does not follow the export's order.
        held_id = sku_ids.get(key)
        if held_id is None or row["sku_id"] < held_id:
            sku_ids[key] = row["sku_id"]
    for (sku, sku_id, region, unit, day), (cost, amount) in sorted(
        totals.items(), key=lambda item: item[0][4]
    ):
        price = learned_price(cost, amount)
        if price is None:
            continue
        await session.flush()  # a row added for an earlier date is the one to compare
        kind = transfer_kind_of(sku)
        evidence = (
            () if kind is None else (transfer_price_evidence(TRANSFER_SKU[kind]),)
        )
        latest = await session.scalar(
            sa.select(ComputePrice.unit_price)
            .where(
                ComputePrice.source == PriceSource.BILL_EXPORT,
                ComputePrice.sku == sku,
                ComputePrice.region.is_not_distinct_from(region),
                ComputePrice.unit == unit,
                ComputePrice.effective_from <= day,  # the row in force on that date
                *evidence,  # a transfer row counts only with its service's line
            )
            .order_by(
                ComputePrice.effective_from.desc(), ComputePrice.recorded_at.desc()
            )
            .limit(1)
        )
        if latest is not None and same_price(price, Decimal(latest)):
            continue
        session.add(
            ComputePrice(
                source=PriceSource.BILL_EXPORT,
                sku=sku,
                sku_id=sku_ids[(sku, sku_id, region, unit, day)],
                region=region,
                unit=unit,
                unit_price=price,
                effective_from=day,
            )
        )


__all__ = [
    "BILLING_START",
    "Export",
    "import_window",
    "line_key",
    "sync_billing",
    "watermark",
]
