"""The uptime probe reports whether the configured Temporal server responds."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api.routers import health
from ge_core.config import TemporalSettings


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (True, "ok"),
        (False, "degraded"),
        (ConnectionError("down"), "degraded"),
        (TimeoutError(), "degraded"),
    ],
)
async def test_temporal_probe_reports_health(monkeypatch, result, expected) -> None:
    """Failures and an unhealthy response must not look like a reachable server."""
    settings = TemporalSettings(endpoint="temporal.test:7233")
    check = AsyncMock(
        side_effect=result if isinstance(result, Exception) else None,
        return_value=result,
    )
    connect = AsyncMock(
        return_value=SimpleNamespace(service_client=SimpleNamespace(check_health=check))
    )
    monkeypatch.setattr(health, "connect_temporal", connect, raising=False)
    monkeypatch.setattr(
        health,
        "get_settings",
        lambda: SimpleNamespace(temporal=settings),
        raising=False,
    )

    assert await health.temporal_health() == {"status": expected}
    connect.assert_awaited_once_with(settings, lazy=True)
    check.assert_awaited_once_with(timeout=timedelta(seconds=3))


def test_temporal_probe_is_registered_for_get() -> None:
    """The web uptime bridge can reach the probe through the API router."""
    assert any(
        route.path == "/health/temporal" and "GET" in route.methods
        for route in health.router.routes
    )


@pytest.mark.asyncio
async def test_temporal_connection_error_is_degraded(monkeypatch) -> None:
    """A failed connection cannot make the probe appear healthy."""
    monkeypatch.setattr(
        health, "get_settings", lambda: SimpleNamespace(temporal=TemporalSettings())
    )
    monkeypatch.setattr(
        health, "connect_temporal", AsyncMock(side_effect=ConnectionError("down"))
    )
    assert await health.temporal_health() == {"status": "degraded"}


@pytest.mark.asyncio
async def test_temporal_connection_is_bounded(monkeypatch) -> None:
    """A connection that never finishes still produces a degraded response."""
    timeout = asyncio.timeout

    async def connect_forever(*_args, **_kwargs):
        """Stand in for a connection attempt that never completes."""
        await asyncio.Event().wait()

    monkeypatch.setattr(
        health, "get_settings", lambda: SimpleNamespace(temporal=TemporalSettings())
    )
    monkeypatch.setattr(health, "connect_temporal", connect_forever)
    monkeypatch.setattr(health.asyncio, "timeout", lambda _seconds: timeout(0.01))
    assert await asyncio.wait_for(health.temporal_health(), timeout=0.2) == {
        "status": "degraded"
    }
