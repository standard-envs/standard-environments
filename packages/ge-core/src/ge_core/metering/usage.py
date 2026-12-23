"""Shared vocabulary for usage records: sources and months."""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo


class UsageSource(StrEnum):
    """Whether a record was written at launch or rebuilt from saved run data."""

    LIVE = "live"
    BACKFILL = "backfill"


#: The bill's day: the export's `usage_date` is the date in this zone (U5 query).
BILL_DAY = ZoneInfo("America/Los_Angeles")


def month_of(moment: date | datetime) -> str:
    """The `YYYY-MM` month a bill date, or a timestamp's bill day, falls in."""
    if isinstance(moment, datetime) and moment.tzinfo is not None:
        moment = moment.astimezone(BILL_DAY)
    return f"{moment.year:04d}-{moment.month:02d}"
