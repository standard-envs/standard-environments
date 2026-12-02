"""The uptime probe reports whether the configured Temporal server responds."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api import temporal_client
from ge_api.routers import health
from ge_api.services import temporal_control
from ge_core.config import TemporalSettings


def _route_settings(settings: TemporalSettings | None = None):
    """The settings object the health route reads."""
    row = settings or TemporalSettings()

    def read() -> SimpleNamespace:
        """Read the patched Temporal settings."""
        return SimpleNamespace(job_temporal=row)

    return read


def _route_client(client: object):
    """The shared client the health route calls."""

    def build(_settings: object) -> object:
        """Return the patched client for any Temporal settings."""
        return client

    return build


def _both_settings(settings: TemporalSettings):
    """Settings for the route and for the shared client."""

    def read() -> SimpleNamespace:
        """Read both Temporal settings the probe uses."""
        return SimpleNamespace(temporal=settings, job_temporal=settings)

    return read


def _short_deadline(timeout):
    """A deadline short enough that a hung probe finishes the test."""

    def limit(_seconds: float):
        """Use the test deadline instead of the production three seconds."""
        return timeout(0.01)

    return limit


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
    monkeypatch.setattr(
        health,
        "dataset_workflow_client",
        _route_client(SimpleNamespace(check_health=check)),
    )
    monkeypatch.setattr(
        health, "get_settings", _route_settings(settings), raising=False
    )

    assert await health.temporal_health() == {"status": expected}
    check.assert_awaited_once_with()


def test_temporal_probe_is_registered_for_get() -> None:
    """The web uptime bridge can reach the probe through the API router."""
    assert any(
        route.path == "/health/temporal" and "GET" in route.methods
        for route in health.router.routes
    )


def test_temporal_probe_needs_no_authentication_dependency() -> None:
    """The uptime bridge calls this route without providing credentials."""
    route = next(
        route for route in health.router.routes if route.path == "/health/temporal"
    )
    assert route.dependant.dependencies == []


@pytest.mark.asyncio
async def test_temporal_connection_error_is_degraded(monkeypatch) -> None:
    """A failed connection cannot make the probe appear healthy."""
    monkeypatch.setattr(health, "get_settings", _route_settings())
    monkeypatch.setattr(
        health,
        "dataset_workflow_client",
        _route_client(
            SimpleNamespace(check_health=AsyncMock(side_effect=ConnectionError("down")))
        ),
    )
    assert await health.temporal_health() == {"status": "degraded"}


@pytest.mark.asyncio
async def test_temporal_connection_is_bounded(monkeypatch) -> None:
    """A connection that never finishes still produces a degraded response."""
    timeout = asyncio.timeout

    async def connect_forever(*_args, **_kwargs):
        """Stand in for a connection attempt that never completes."""
        await asyncio.Event().wait()

    monkeypatch.setattr(health, "get_settings", _route_settings())
    shared = temporal_client.RunnerPublicationClient(TemporalSettings())
    monkeypatch.setattr(shared, "_client", connect_forever)
    monkeypatch.setattr(health, "dataset_workflow_client", _route_client(shared))
    monkeypatch.setattr(temporal_client.asyncio, "timeout", _short_deadline(timeout))
    assert await asyncio.wait_for(health.temporal_health(), timeout=0.2) == {
        "status": "degraded"
    }


@pytest.mark.asyncio
async def test_two_temporal_probes_reuse_the_shared_connection(monkeypatch) -> None:
    """Repeated probes share one connection; a cold probe keeps its connect check."""
    settings = TemporalSettings(endpoint="temporal.test:7233")
    check = AsyncMock(return_value=True)
    connect = AsyncMock(
        return_value=SimpleNamespace(service_client=SimpleNamespace(check_health=check))
    )
    shared = temporal_control.TemporalDatasetWorkflowClient(settings)
    monkeypatch.setattr(temporal_client, "connect_temporal", connect)
    monkeypatch.setattr(health, "get_settings", _both_settings(settings))
    monkeypatch.setattr(
        health, "dataset_workflow_client", _route_client(shared), raising=False
    )
    assert await health.temporal_health() == {"status": "ok"}
    assert await health.temporal_health() == {"status": "ok"}
    connect.assert_awaited_once_with(settings, lazy=True)
    assert check.await_count == 2


@pytest.mark.asyncio
async def test_concurrent_probes_share_only_the_inflight_check(monkeypatch) -> None:
    """Share concurrent work without retaining a completed result."""
    started, release = asyncio.Event(), asyncio.Event()

    async def check_health(**_kwargs):
        """Hold an RPC open until the test releases it."""
        started.set()
        await release.wait()
        return True

    check = AsyncMock(side_effect=check_health)
    shared = temporal_client.RunnerPublicationClient(
        TemporalSettings(),
        client=SimpleNamespace(service_client=SimpleNamespace(check_health=check)),
    )
    monkeypatch.setattr(health, "get_settings", _route_settings())
    monkeypatch.setattr(health, "dataset_workflow_client", _route_client(shared))
    first = asyncio.create_task(health.temporal_health())
    second = asyncio.create_task(health.temporal_health())
    await asyncio.wait_for(started.wait(), timeout=0.2)
    await asyncio.sleep(0)
    assert check.await_count == 1
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert await second == {"status": "ok"}
    assert await health.temporal_health() == {"status": "ok"}
    assert check.await_count == 2


@pytest.mark.asyncio
async def test_temporal_route_uses_the_shared_clients_public_health_operation(
    monkeypatch,
) -> None:
    """The route reports the shared client's health without accessing its SDK client."""
    check = AsyncMock(return_value=True)
    shared = SimpleNamespace(check_health=check)
    monkeypatch.setattr(health, "get_settings", _route_settings())
    monkeypatch.setattr(health, "dataset_workflow_client", _route_client(shared))
    assert await health.temporal_health() == {"status": "ok"}
    check.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_shared_client_coalesces_health_checks_without_caching() -> None:
    """Concurrent checks share an RPC, and a later call checks the server again."""
    started, release = asyncio.Event(), asyncio.Event()

    async def probe(**kwargs):
        """Hold the health RPC until both callers have joined it."""
        assert kwargs == {"timeout": timedelta(seconds=3)}
        started.set()
        await release.wait()
        return True

    check = AsyncMock(side_effect=probe)
    sdk = SimpleNamespace(service_client=SimpleNamespace(check_health=check))
    shared = temporal_client.RunnerPublicationClient(TemporalSettings(), client=sdk)
    first = asyncio.create_task(shared.check_health())
    second = asyncio.create_task(shared.check_health())
    await asyncio.wait_for(started.wait(), timeout=0.2)
    await asyncio.sleep(0)
    assert check.await_count == 1
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert await second is True
    assert await shared.check_health() is True
    assert check.await_count == 2


@pytest.mark.asyncio
async def test_a_cold_probe_does_not_race_a_second_health_rpc(monkeypatch) -> None:
    """The connection's own health RPC is the probe's result, inside one deadline."""
    calls = 0

    async def check_health(**_kwargs):
        """Count RPCs. A second one is the cold probe checking again."""
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RuntimeError("second health RPC")
        return True

    connect = AsyncMock(
        return_value=SimpleNamespace(
            service_client=SimpleNamespace(check_health=check_health)
        )
    )
    monkeypatch.setattr(temporal_client, "connect_temporal", connect)
    shared = temporal_client.RunnerPublicationClient(TemporalSettings())

    assert await shared.check_health() is True
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [False, ConnectionError("down"), TimeoutError()])
async def test_a_connected_client_reports_an_unhealthy_rpc(result) -> None:
    """An already connected frontend that fails its RPC is not healthy."""
    check = AsyncMock(
        side_effect=result if isinstance(result, Exception) else None,
        return_value=False,
    )
    sdk = SimpleNamespace(service_client=SimpleNamespace(check_health=check))
    shared = temporal_client.RunnerPublicationClient(TemporalSettings(), client=sdk)

    assert await shared.check_health() is False


@pytest.mark.asyncio
async def test_a_failed_connection_is_unhealthy(monkeypatch) -> None:
    """A frontend that cannot be reached is not healthy."""
    monkeypatch.setattr(
        temporal_client,
        "connect_temporal",
        AsyncMock(side_effect=ConnectionError("down")),
    )
    shared = temporal_client.RunnerPublicationClient(TemporalSettings())

    assert await shared.check_health() is False


@pytest.mark.asyncio
async def test_a_failed_connection_degrades_the_route(monkeypatch) -> None:
    """The route reports degraded when the shared client cannot connect."""
    settings = TemporalSettings(endpoint="temporal.test:7233")
    monkeypatch.setattr(
        temporal_client,
        "connect_temporal",
        AsyncMock(side_effect=ConnectionError("down")),
    )
    shared = temporal_control.TemporalDatasetWorkflowClient(settings)
    monkeypatch.setattr(health, "get_settings", _route_settings(settings))
    monkeypatch.setattr(health, "dataset_workflow_client", _route_client(shared))

    assert await health.temporal_health() == {"status": "degraded"}
