"""A deployment binds its compute accounting policy through each process entry."""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from unittest.mock import ANY, AsyncMock, Mock
from uuid import UUID

import httpx
import pytest

from ge_api import cli
from ge_api.main import create_app
from ge_api.performance import TimedFastAPI
from ge_api.services.compute_accounting import Markup, PayerDecision
from ge_api.services.compute_usage import current_markup
from ge_core.metering.payer import AttemptOutcome, Payer


@pytest.fixture
def isolated_routes(monkeypatch):
    """Keep the app's middleware and register just the routes these tests exercise."""
    monkeypatch.setattr(TimedFastAPI, "include_router", Mock())


class _Policy:
    """Minimal policy returning fixed values for one bound process."""

    def __init__(self) -> None:
        """Set the fixed markup date and counts."""
        self.markup = Markup(UUID(int=5), Decimal("1.25"), date(2026, 12, 18))
        self.current_markup = AsyncMock(return_value=self.markup)

    async def launch_rates(self, session, shape, started_at):
        """Return a fixed launch rate pair."""
        return Decimal(100), Decimal(125)

    def payer_for(self, outcome: AttemptOutcome, failure_reason: str | None = None):
        """Return a fixed payer decision."""
        return PayerDecision(Payer.USER, "test-version")

    async def record_close_accounting(
        self, session, attempt, *, payer, running_at, ended_at, closed_months
    ) -> None:
        """Record nothing for the binding test."""


async def test_api_request_uses_the_bound_compute_accounting_policy(
    isolated_routes,
) -> None:
    """The API binds a policy for its request and restores the default afterward."""
    policy = _Policy()
    app = create_app(compute_accounting=policy)

    @app.get("/markup")
    async def markup() -> str | None:
        """Read today's markup through the public accessor inside the request."""
        session = AsyncMock()
        found = await current_markup(session, date(2026, 12, 18))
        return None if found is None else str(found.multiplier)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/markup")

    assert response.json() == "1.25"
    policy.current_markup.assert_awaited_once_with(ANY, date(2026, 12, 18))
    session = AsyncMock()
    session.scalar.return_value = None
    assert await current_markup(session, date(2026, 12, 18)) is None


def test_operator_command_uses_the_bound_compute_accounting_policy(
    monkeypatch,
) -> None:
    """The CLI binds the policy for its command and restores the default afterward."""
    policy = _Policy()
    session = AsyncMock()

    async def command(_argv: list[str] | None) -> int:
        """Read today's markup through the public accessor inside the command."""
        found = await current_markup(session, date(2026, 12, 18))
        return 0 if found is policy.markup else 1

    monkeypatch.setattr(cli, "_main", command)

    assert cli.main([], compute_accounting=policy) == 0
    policy.current_markup.assert_awaited_once_with(session, date(2026, 12, 18))
    default_session = AsyncMock()
    default_session.scalar.return_value = None
    assert asyncio.run(current_markup(default_session, date(2026, 12, 18))) is None
