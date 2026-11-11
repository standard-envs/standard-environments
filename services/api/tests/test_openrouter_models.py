from __future__ import annotations

import asyncio
import importlib
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import ModuleType
from uuid import uuid4

import httpx
import pytest

from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.market import CredentialSource


@dataclass
class FakeClock:
    now: datetime

    def __call__(self) -> datetime:
        return self.now


class FakeStore:
    def __init__(self, value: str) -> None:
        self.value = value
        self.gets: list[str] = []

    async def get(self, ref: str) -> str:
        self.gets.append(ref)
        return self.value


class ControlledResolver:
    def __init__(self, *addresses: str) -> None:
        self.addresses = addresses or ("203.0.113.9",)
        self.hosts: list[str] = []

    async def resolve(self, host: str) -> tuple[str, ...]:
        self.hosts.append(host)
        return tuple(self.addresses)


class ControlledTransport:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = outcomes
        self.calls: list[dict[str, object]] = []

    async def get(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            outcome = await outcome()
        return outcome


def _modules():
    port = importlib.import_module("ge_core.ports.model_gateway")
    adapter = importlib.import_module("ge_core.adapters.direct_openrouter_gateway")
    return port, adapter


def _credential(port):
    return port.ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="contributor",
        provider=CredentialProvider("openrouter"),
        kind=CredentialKind.API_KEY,
        secret_ref="opaque-ref",
        health=CredentialHealth.UNKNOWN,
        source=CredentialSource.BYO_API_KEY,
    )


def _body(*, model_id: str = "openai/gpt-4.1", request_price: str = "0") -> bytes:
    return json.dumps(
        {
            "data": [
                {
                    "id": model_id,
                    "name": "GPT 4.1",
                    "description": "controlled fixture",
                    "context_length": 1048576,
                    "architecture": {
                        "modality": "text->text",
                        "tokenizer": "GPT",
                        "instruct_type": None,
                        "input_modalities": ["text"],
                        "output_modalities": ["text"],
                    },
                    "pricing": {
                        "prompt": "0.000002",
                        "completion": "0.000008",
                        "request": request_price,
                        "image": "0",
                    },
                    "supported_parameters": ["tools", "temperature"],
                }
            ]
        }
    ).encode()


def _response(adapter, body: bytes, status: int = 200, **headers: str):
    return adapter.HttpResponse(status_code=status, headers=headers, body=body)


async def test_catalog_validates_and_normalizes_provider_response() -> None:
    port, adapter = _modules()
    secret = "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2m"
    clock = FakeClock(datetime(2026, 8, 23, 17, tzinfo=UTC))
    transport = ControlledTransport([_response(adapter, _body())])
    gateway = adapter.DirectOpenRouterGateway(
        secret_store=FakeStore(secret),
        transport=transport,
        resolver=ControlledResolver("8.8.8.8"),
        base_url="https://openrouter.example/api/v1",
        clock=clock,
    )

    catalog = await gateway.list_models(
        _credential(port), port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is port.CatalogFreshness.FRESH
    assert catalog.provider_total == 1
    assert catalog.truncated is False
    model = catalog.models[0]
    assert model.provider_model_id == "openai/gpt-4.1"
    assert model.harbor_model_name == "openrouter/openai/gpt-4.1"
    assert model.price.input_usd_per_token == Decimal("0.000002")
    assert model.price.output_usd_per_token == Decimal("0.000008")
    assert model.price.observed_at == clock.now
    assert model.is_free is False
    call = transport.calls[0]
    assert call["url"] == "https://openrouter.example/api/v1/models"
    assert call["headers"] == {"Authorization": f"Bearer {secret}"}
    assert call["follow_redirects"] is False
    assert call["resolved_ip"] == "8.8.8.8"


async def test_harbor_default_endpoint_is_stripped_before_request() -> None:
    port, adapter = _modules()
    secret = "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2m"
    clock = FakeClock(datetime(2026, 8, 23, 17, tzinfo=UTC))
    transport = ControlledTransport([_response(adapter, _body())])
    fake_model_connection = ModuleType("harbor.agents.agent_auth_resolution")
    fake_model_connection.PROVIDERS = {
        "openrouter": type(
            "Provider",
            (),
            {"base_url": "https://openrouter.example/api/v1/"},
        )()
    }
    fake_agents = ModuleType("harbor.agents")
    fake_agents.agent_auth_resolution = fake_model_connection
    fake_harbor = ModuleType("harbor")
    fake_harbor.agents = fake_agents
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setitem(sys.modules, "harbor", fake_harbor)
    monkeypatch.setitem(sys.modules, "harbor.agents", fake_agents)
    monkeypatch.setitem(
        sys.modules, "harbor.agents.agent_auth_resolution", fake_model_connection
    )
    try:
        gateway = adapter.DirectOpenRouterGateway(
            secret_store=FakeStore(secret),
            transport=transport,
            resolver=ControlledResolver("8.8.8.8"),
            base_url=None,
            clock=clock,
        )

        await gateway.list_models(
            _credential(port), port.FreshnessRequirement.DISPLAY_ALLOW_STALE
        )
    finally:
        monkeypatch.undo()

    assert transport.calls[0]["url"] == "https://openrouter.example/api/v1/models"


async def test_free_requires_all_fresh_applicable_prices_to_be_zero() -> None:
    port, adapter = _modules()
    clock = FakeClock(datetime(2026, 8, 23, 17, tzinfo=UTC))
    free_body = _body(model_id="acme/not-free-by-name", request_price="0")
    paid_body = _body(model_id="acme/looks-free:free", request_price="0.01")
    gateway = adapter.DirectOpenRouterGateway(
        secret_store=FakeStore("sk-or-v1-shape-A9x_Kd3Qw8Ex2m"),
        transport=ControlledTransport(
            [_response(adapter, free_body), _response(adapter, paid_body)]
        ),
        resolver=ControlledResolver("8.8.8.8"),
        base_url="https://openrouter.example/api/v1",
        clock=clock,
    )
    ref = _credential(port)

    free = await gateway.list_models(ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE)
    clock.now += timedelta(seconds=1)
    paid = await gateway.list_models(ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert free.models[0].is_free is False  # prompt/completion are nonzero
    assert paid.models[0].is_free is False


async def test_fresh_cache_survives_outage_then_expires_visible_unavailable() -> None:
    port, adapter = _modules()
    clock = FakeClock(datetime(2026, 8, 23, 17, tzinfo=UTC))
    transport = ControlledTransport(
        [
            _response(adapter, _body()),
            TimeoutError("raw-provider-canary"),
            TimeoutError("raw-provider-canary"),
            TimeoutError("raw-provider-canary"),
        ]
    )
    gateway = adapter.DirectOpenRouterGateway(
        secret_store=FakeStore("sk-or-v1-shape-A9x_Kd3Qw8Ex2m"),
        transport=transport,
        resolver=ControlledResolver("8.8.8.8"),
        base_url="https://openrouter.example/api/v1",
        clock=clock,
    )
    ref = _credential(port)
    await gateway.list_models(ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE)

    clock.now += timedelta(seconds=299)
    fresh = await gateway.list_models(
        ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    clock.now += timedelta(seconds=2)
    stale = await gateway.list_models(
        ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    clock.now += timedelta(seconds=1499)
    expired = await gateway.list_models(
        ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert fresh.freshness is port.CatalogFreshness.FRESH
    assert stale.freshness is port.CatalogFreshness.STALE
    assert stale.reason is port.CatalogUnavailableReason.CACHE_EXPIRED
    assert (
        stale.models[0].availability_reason
        is port.CatalogUnavailableReason.CACHE_EXPIRED
    )
    assert "raw-provider-canary" not in repr(stale)
    assert expired.freshness is port.CatalogFreshness.UNAVAILABLE
    assert expired.reason is port.CatalogUnavailableReason.CACHE_EXPIRED
    assert expired.models == ()


async def test_a_second_search_inside_the_fresh_window_serves_the_cache() -> None:
    """A debounced search must not re-fetch the catalog every keystroke."""
    port, adapter = _modules()
    clock = FakeClock(datetime(2026, 8, 23, 17, tzinfo=UTC))
    transport = ControlledTransport(
        [_response(adapter, _body()), _response(adapter, _body())]
    )
    gateway = adapter.DirectOpenRouterGateway(
        secret_store=FakeStore("sk-or-v1-shape-A9x_Kd3Qw8Ex2m"),
        transport=transport,
        resolver=ControlledResolver("8.8.8.8"),
        base_url="https://openrouter.example/api/v1",
        clock=clock,
    )
    ref = _credential(port)

    first = await gateway.list_models(
        ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    clock.now += timedelta(seconds=1)
    second = await gateway.list_models(
        ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert len(transport.calls) == 1
    assert first.freshness is port.CatalogFreshness.FRESH
    assert second is first

    clock.now += timedelta(seconds=300)
    refreshed = await gateway.list_models(
        ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert len(transport.calls) == 2
    assert refreshed.freshness is port.CatalogFreshness.FRESH


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # Top-level additive keys (`links`, `total_count`) are tolerated now; a
        # `data` that is not a list of models is still malformed.
        (b'{"data": {"openai/gpt-4.1": {}}}', "invalid_response"),
        (b'{"data": [], "data": []}', "invalid_response"),
        (b"x" * (2 * 1024 * 1024 + 1), "invalid_response"),
    ],
    ids=["data-is-not-a-list", "duplicate-data-key", "junk-above-2mib"],
)
async def test_malformed_response_fails_closed(body: bytes, expected: str) -> None:
    port, adapter = _modules()
    gateway = adapter.DirectOpenRouterGateway(
        secret_store=FakeStore("sk-or-v1-shape-A9x_Kd3Qw8Ex2m"),
        transport=ControlledTransport([_response(adapter, body)]),
        resolver=ControlledResolver("8.8.8.8"),
        base_url="https://openrouter.example/api/v1",
    )

    catalog = await gateway.list_models(
        _credential(port), port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is port.CatalogFreshness.UNAVAILABLE
    assert catalog.reason.value == expected
    assert catalog.models == ()
    assert body[:40].decode(errors="ignore") not in repr(catalog)


async def test_catalog_above_two_mib_is_served_whole() -> None:
    """The live list was 804 KB on 2026-10-31; growing past 2 MiB must not blank it."""
    port, adapter = _modules()
    row = json.loads(_body())["data"][0]
    rows = [
        {**row, "id": f"openai/model-{index}", "description": "x" * 3000}
        for index in range(800)
    ]
    body = json.dumps({"data": rows}).encode()
    assert len(body) > 2 * 1024 * 1024
    gateway = adapter.DirectOpenRouterGateway(
        secret_store=FakeStore("sk-or-v1-shape-A9x_Kd3Qw8Ex2m"),
        transport=ControlledTransport([_response(adapter, body)]),
        resolver=ControlledResolver("8.8.8.8"),
        base_url="https://openrouter.example/api/v1",
    )

    catalog = await gateway.list_models(
        _credential(port), port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is port.CatalogFreshness.FRESH
    assert len(catalog.models) == 800


async def test_http_client_timeout_maps_to_closed_timeout_reason() -> None:
    port, adapter = _modules()
    gateway = adapter.DirectOpenRouterGateway(
        secret_store=FakeStore("sk-or-v1-shape-A9x_Kd3Qw8Ex2m"),
        transport=ControlledTransport([httpx.ReadTimeout("raw-timeout-canary")]),
        resolver=ControlledResolver("8.8.8.8"),
        base_url="https://openrouter.example/api/v1",
    )

    catalog = await gateway.list_models(
        _credential(port), port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.reason is port.CatalogUnavailableReason.PROVIDER_TIMEOUT
    assert "raw-timeout-canary" not in repr(catalog)


async def test_harbor_base_url_trailing_slash_stays_request_safe() -> None:
    port, adapter = _modules()
    transport = ControlledTransport([_response(adapter, _body())])
    gateway = adapter.DirectOpenRouterGateway(
        secret_store=FakeStore("sk-or-v1-shape-A9x_Kd3Qw8Ex2m"),
        transport=transport,
        resolver=ControlledResolver("8.8.8.8"),
        base_url="https://openrouter.example/api/v1/",
    )

    catalog = await gateway.list_models(
        _credential(port), port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is port.CatalogFreshness.FRESH
    assert transport.calls[0]["url"] == "https://openrouter.example/api/v1/models"


async def test_rate_limit_maps_to_closed_reason_without_retry_or_raw_body() -> None:
    port, adapter = _modules()
    canary = b"secret provider diagnostic canary"
    transport = ControlledTransport(
        [_response(adapter, canary, status=429, **{"retry-after": "999"})]
    )
    gateway = adapter.DirectOpenRouterGateway(
        secret_store=FakeStore("sk-or-v1-shape-A9x_Kd3Qw8Ex2m"),
        transport=transport,
        resolver=ControlledResolver("8.8.8.8"),
        base_url="https://openrouter.example/api/v1",
    )

    ref = _credential(port)
    catalog = await gateway.list_models(
        ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.reason is port.CatalogUnavailableReason.PROVIDER_RATE_LIMITED
    again = await gateway.list_models(
        ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    assert again.reason is port.CatalogUnavailableReason.PROVIDER_RATE_LIMITED
    assert len(transport.calls) == 1
    assert canary.decode() not in repr(catalog)


async def test_http_date_retry_after_sets_a_real_backoff() -> None:
    port, adapter = _modules()
    canary = b"secret provider diagnostic canary"
    transport = ControlledTransport(
        [
            _response(
                adapter,
                canary,
                status=429,
                **{"retry-after": "Sun, 23 Aug 2026 17:00:10 GMT"},
            )
        ]
    )
    clock = FakeClock(datetime(2026, 8, 23, 17, tzinfo=UTC))
    gateway = adapter.DirectOpenRouterGateway(
        secret_store=FakeStore("sk-or-v1-shape-A9x_Wm2p"),
        transport=transport,
        resolver=ControlledResolver("8.8.8.8"),
        base_url="https://openrouter.example/api/v1",
        clock=clock,
    )

    ref = _credential(port)
    catalog = await gateway.list_models(
        ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    again = await gateway.list_models(
        ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.reason is port.CatalogUnavailableReason.PROVIDER_RATE_LIMITED
    assert again.reason is port.CatalogUnavailableReason.PROVIDER_RATE_LIMITED
    assert len(transport.calls) == 1


async def test_one_flight_per_credential_and_global_transport_is_injected() -> None:
    port, adapter = _modules()
    release = asyncio.Event()

    async def delayed():
        await release.wait()
        return _response(adapter, _body())

    transport = ControlledTransport([delayed])
    gateway = adapter.DirectOpenRouterGateway(
        secret_store=FakeStore("sk-or-v1-shape-A9x_Kd3Qw8Ex2m"),
        transport=transport,
        resolver=ControlledResolver("8.8.8.8"),
        base_url="https://openrouter.example/api/v1",
    )
    ref = _credential(port)
    calls = [
        asyncio.create_task(
            gateway.list_models(ref, port.FreshnessRequirement.DISPLAY_ALLOW_STALE)
        )
        for _ in range(8)
    ]
    await asyncio.sleep(0)
    release.set()

    catalogs = await asyncio.gather(*calls)

    assert len(transport.calls) == 1
    assert all(catalog.models == catalogs[0].models for catalog in catalogs)


async def test_private_or_loopback_resolution_refuses_before_transport() -> None:
    port, adapter = _modules()
    transport = ControlledTransport([_response(adapter, _body())])
    gateway = adapter.DirectOpenRouterGateway(
        secret_store=FakeStore("sk-or-v1-shape-A9x_Kd3Qw8Ex2m"),
        transport=transport,
        resolver=ControlledResolver("127.0.0.1"),
        base_url="https://openrouter.example/api/v1",
    )

    catalog = await gateway.list_models(
        _credential(port), port.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.reason is port.CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    assert transport.calls == []
