"""Synced OpenRouter rows stay out of the agent roster and the judge catalog."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.deps import get_harness_registry
from ge_api.services.platform_catalogs import (
    PlatformCatalogUnavailable,
    refresh_platform_catalogs,
    stored_platform_catalogs,
)
from ge_api.testing import InertOpenRouterGateway, as_user, worker_sessions
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.model_catalogs import build_model_catalog_service
from ge_core.harbor import harness_registry
from ge_core.harbor.harness_registry import HarnessRegistryView


def _row(name: str, provider: str, observed: str) -> dict[str, object]:
    """One fresh platform row tagged for a single provider."""
    return {
        "model_name": name,
        "model_info": {
            "id": name,
            "ge_platform_provider": provider,
            "display_name": name,
            "pricing_checked_at": observed,
            "pricing_version": "test",
            "input_cost_per_token": 0.000001,
            "output_cost_per_token": 0.000001,
        },
    }


def _info(include_openrouter: bool) -> list[dict[str, object]]:
    """A CheaperInference and a DeepSeek row, plus an OpenRouter row after the sync."""
    observed = datetime.now(UTC).isoformat()
    rows = [
        _row("cheaperinference/gpt-4.1-nano", "cheaperinference", observed),
        _row("deepseek/deepseek-chat", "deepseek", observed),
    ]
    if include_openrouter:
        rows.append(_row("openrouter/qwen/qwen3.7-flash", "openrouter", observed))
    return rows


def _proxy(include_openrouter: bool) -> LiteLlmProxyClient:
    """A gateway whose /model/info is the rows under test."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Serve the platform model list and nothing else."""
        if request.url.path == "/model/info":
            return httpx.Response(200, json={"data": _info(include_openrouter)})
        return httpx.Response(404, json={"error": {"message": "not found"}})

    return LiteLlmProxyClient(
        base_url="https://gateway.test",
        master_key="sk-master",
        http=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )


async def _sync(session: AsyncSession, proxy: LiteLlmProxyClient) -> None:
    """Run the platform sync over *proxy*; the inert public gateway lists no OpenRouter
    models, so only that list fails and the gateway listings are stored."""
    sessions = worker_sessions(session)
    catalogs = build_model_catalog_service(
        InertOpenRouterGateway(),
        http_adapters={},
        stored=stored_platform_catalogs(sessions),
    )
    with pytest.raises(PlatformCatalogUnavailable) as failed:
        await refresh_platform_catalogs(sessions, catalogs, proxy=proxy)
    assert failed.value.failed == ("openrouter",)


def _choices(body: dict[str, object]) -> dict[str, object]:
    """Each agent's model choices, the roster field synced rows would change."""
    items = body["items"]
    assert isinstance(items, list)
    found: dict[str, object] = {}
    for item in items:
        assert isinstance(item, dict)
        catalog = item["model_catalog"]
        assert isinstance(catalog, dict)
        found[str(item["name"])] = catalog["choices"]
    return found


async def _goose_registry() -> HarnessRegistryView:
    """A retained goose snapshot so the roster lists platform gateway models."""
    observed = datetime.now(UTC)
    return HarnessRegistryView.from_snapshot(
        {
            "freshness": "fresh",
            "generated_at": observed.isoformat(),
            "harnesses": [
                {
                    "name": "goose",
                    "classification": "shared-routing",
                    "routing_mechanism": "resolved_model_connection",
                    "accepted_providers": ["anthropic", "openai"],
                    "model_name_separator": "/",
                    "credential_channel": "model_connection",
                    "source_sha256": "a" * 64,
                    "gateway_protocol": "openai_compatible",
                    "gateway_smoke_proven": True,
                    "gateway_smoke_model": "openrouter/openai/gpt-5-mini",
                }
            ],
        }
    )


async def test_openrouter_synced_rows_do_not_change_the_agent_roster(
    client: httpx.AsyncClient,
    api_app,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """The roster is the same after a sync over a gateway that lists OpenRouter rows."""
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: datetime.now(UTC))
    api_app.dependency_overrides[get_harness_registry] = _goose_registry
    original = api_app.state.services
    headers = as_user(users["contributor"])
    try:
        proxy = _proxy(False)
        await _sync(session, proxy)
        api_app.state.services = dataclasses.replace(
            original, gateway_route_lifecycle=object(), litellm_proxy=proxy
        )
        without = await client.get("/agents", headers=headers)
        proxy = _proxy(True)
        await _sync(session, proxy)
        api_app.state.services = dataclasses.replace(
            original, gateway_route_lifecycle=object(), litellm_proxy=proxy
        )
        present = await client.get("/agents", headers=headers)
    finally:
        api_app.state.services = original
        api_app.dependency_overrides.pop(get_harness_registry, None)

    assert without.status_code == 200, without.text
    assert present.status_code == 200, present.text
    assert _choices(without.json()) == _choices(present.json())
    assert "openai/cheaperinference/gpt-4.1-nano" in _choices(present.json())["goose"]
    assert "openrouter/qwen" not in json.dumps(_choices(present.json()))


def _judge_models(body: dict[str, object]) -> dict[str, list[str]]:
    """Model slugs per judge source."""
    sources = body["sources"]
    assert isinstance(sources, list)
    found: dict[str, list[str]] = {}
    for source in sources:
        assert isinstance(source, dict)
        models = source["models"]
        assert isinstance(models, list)
        found[str(source["id"])] = [str(model["slug"]) for model in models]
    return found


async def test_openrouter_synced_rows_do_not_change_the_judge_catalog(
    client: httpx.AsyncClient,
    api_app,
    session: AsyncSession,
    users: dict[str, str],
) -> None:
    """The judge catalog is the same after a sync over a gateway that lists OpenRouter
    rows."""
    original = api_app.state.services
    headers = as_user(users["contributor"])
    try:
        proxy = _proxy(False)
        await _sync(session, proxy)
        api_app.state.services = dataclasses.replace(original, litellm_proxy=proxy)
        without = await client.get("/judges/models", headers=headers)
        proxy = _proxy(True)
        await _sync(session, proxy)
        api_app.state.services = dataclasses.replace(original, litellm_proxy=proxy)
        present = await client.get("/judges/models", headers=headers)
    finally:
        api_app.state.services = original

    assert without.status_code == 200, without.text
    assert present.status_code == 200, present.text
    assert _judge_models(without.json()) == _judge_models(present.json())
    assert _judge_models(present.json())["cheaperinference"] == ["gpt-4.1-nano"]
    assert all(
        "qwen" not in slug
        for slugs in _judge_models(present.json()).values()
        for slug in slugs
    )
