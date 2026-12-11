"""The owner's markup follows the launch billing calendar."""

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock

from ge_api.routers import compute_usage as router


async def test_markup_uses_the_pacific_bill_day(monkeypatch):
    """At 01:00 UTC, the bill day is still the previous date."""
    clock = MagicMock()
    clock.now.return_value = datetime(2026, 12, 8, 1, tzinfo=UTC)
    lookup = AsyncMock(return_value=None)
    session = MagicMock()
    monkeypatch.setattr(router, "datetime", clock)
    monkeypatch.setattr(router, "current_markup", lookup)

    await router._markup(session)

    lookup.assert_awaited_once_with(session, date(2026, 12, 7))
