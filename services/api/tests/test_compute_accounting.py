"""A deployment binds its compute accounting policy through each process entry."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import Mock
from uuid import UUID

import httpx
import pytest

from ge_api import cli
from ge_api.main import create_app
from ge_api.performance import TimedFastAPI
from ge_api.services.compute_accounting import (
    Markup,
    PayerDecision,
    current_compute_accounting,
)
from ge_core.metering.payer import AttemptOutcome, Payer


@pytest.fixture
def isolated_routes(monkeypatch):
    """Keep the app's middleware and register just the routes these tests exercise."""
    monkeypatch.setattr(TimedFastAPI, "include_router", Mock())


class _Policy:
    """Minimal policy returning fixed values for one bound process."""

    async def current_markup(self, session, today):
        """Return a fixed markup row."""
        return Markup(UUID(int=5), Decimal("1.25"), date(2026, 12, 18))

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

    @app.get("/bound")
    async def bound() -> bool:
        """Whether the request runs under the policy the app was given."""
        return current_compute_accounting() is policy

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/bound")

    assert response.json() is True
    assert current_compute_accounting() is None


def test_operator_command_uses_the_bound_compute_accounting_policy(
    monkeypatch,
) -> None:
    """The CLI binds the policy for its command and restores the default afterward."""
    policy = _Policy()

    async def command(_argv: list[str] | None) -> int:
        """Succeed only under the policy the command was given."""
        return 0 if current_compute_accounting() is policy else 1

    monkeypatch.setattr(cli, "_main", command)

    assert cli.main([], compute_accounting=policy) == 0
    assert current_compute_accounting() is None
