"""Shared vocabulary for usage records: amount kinds, sources, accounts and months."""

from __future__ import annotations

from collections.abc import Container
from datetime import date, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo

from ge_core.metering.payer import Payer


class AmountKind(StrEnum):
    """The kinds of number one attempt can carry."""

    ESTIMATE = "estimate"
    BILLED = "billed"
    ALLOCATED = "allocated"
    ADJUSTMENT = "adjustment"


class UsageSource(StrEnum):
    """Whether a record was written at launch or rebuilt from saved run data."""

    LIVE = "live"
    BACKFILL = "backfill"


class PriceSource(StrEnum):
    """Whether a `compute_prices` row came from the bill export or the Catalog API."""

    BILL_EXPORT = "bill_export"
    CATALOG = "catalog"


#: The bill's day: the export's `usage_date` is the date in this zone (U5 query).
BILL_DAY = ZoneInfo("America/Los_Angeles")
#: The advisory lock a month close and the `ge-billing` job's steps all take, so no
#: import or split lands between a close's sums and its row.
IMPORT_LOCK = "compute_bill_import"
#: The ledger account platform-absorbed compute posts to.
PLATFORM_COMPUTE_ACCOUNT = "platform:compute"
#: The ledger account organization transfer charges credit.
PLATFORM_TRANSFER_ACCOUNT = "platform:transfer"


def account_for(
    payer: Payer, user_id: str, *, organization_id: str | None = None
) -> str:
    """The ledger account name an attempt's amounts are booked to."""
    if payer is not Payer.USER:
        return PLATFORM_COMPUTE_ACCOUNT
    if organization_id:
        return f"organization:{organization_id}"
    return f"user:{user_id}"


def month_of(moment: date | datetime) -> str:
    """The `YYYY-MM` month a bill date, or a timestamp's bill day, falls in."""
    if isinstance(moment, datetime) and moment.tzinfo is not None:
        moment = moment.astimezone(BILL_DAY)
    return f"{moment.year:04d}-{moment.month:02d}"


def next_month(month: str) -> str:
    """The `YYYY-MM` month after *month*."""
    year, number = (int(part) for part in month.split("-"))
    return f"{year + number // 12:04d}-{number % 12 + 1:02d}"


def open_month(month: str, closed: Container[str]) -> str:
    """*month*, or the first open month after it."""
    while month in closed:
        month = next_month(month)
    return month
