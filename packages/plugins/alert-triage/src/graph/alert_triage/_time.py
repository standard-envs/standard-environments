"""Timezone-strict time helpers shared by the Google API clients."""

from datetime import UTC, datetime


def utc(value: datetime) -> datetime:
    """Convert an aware datetime to UTC; a naive one has no timezone to convert from."""
    if value.tzinfo is None:
        raise ValueError(f"{value} has no timezone; pass an aware datetime, e.g. tzinfo=UTC")
    return value.astimezone(UTC)


def rfc3339(value: datetime) -> str:
    """Format a UTC RFC 3339 timestamp, keeping any fractional seconds."""
    moment = utc(value)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ" if moment.microsecond else "%Y-%m-%dT%H:%M:%SZ")
