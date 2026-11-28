"""Credential-derived Harbor roster (ticket 102).

The roster is deliberately tested against the pinned Harbor package.  A copied
list can have excellent unit coverage while drifting from the executable that
actually launches trials, which is precisely the failure this endpoint exists
to prevent.
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services import model_catalogs as catalogs_service
from ge_api.services.credentials import (
    CredentialUnusable,
    select_credentials_for_job,
)
from ge_api.services.platform_catalogs import (
    gateway_providers,
    store_gateway_catalog,
    store_platform_catalog,
)
from ge_api.testing import InertOpenRouterGateway as _NoOpenRouterGateway
from ge_api.testing import as_user
from ge_core.adapters.model_catalogs import build_model_catalog_service
from ge_core.harbor import harness_registry
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor.harness_releases import HARNESS_RELEASES
from ge_core.harbor.pin import HARBOR_PINNED_VERSION
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)


class _FakeSecretStore:
    async def get(self, ref: str) -> str:
        del ref
        return "fake-key"


def _service_with_fake_http_provider(provider_id: str, slugs: list[str]):
    """191: a direct-API-key provider (`openai`, `google`) served by a
    hermetic fake, exercising the real `http_adapters` production dispatch."""
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        CatalogUnavailableReason,
        ModelCatalog,
    )

    row = MODEL_PROVIDERS[provider_id]

    class _FakeHttp:
        def __init__(self, provider, secret_store, **kwargs) -> None:
            del provider, secret_store, kwargs

        async def list_models(self, credential, freshness) -> ModelCatalog:
            del freshness
            if credential is None:
                return ModelCatalog(
                    provider=row.credential_provider,
                    credential_id=None,
                    endpoint="fake",
                    freshness=CatalogFreshness.UNAVAILABLE,
                    models=(),
                    observed_at=None,
                    fresh_until=None,
                    stale_until=None,
                    reason=CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
                )
            return ModelCatalog(
                provider=row.credential_provider,
                credential_id=credential.credential_id,
                endpoint="fake",
                freshness=CatalogFreshness.FRESH,
                models=tuple(
                    CatalogModel(
                        provider_model_id=slug,
                        harbor_model_name=row.harbor_model_name(slug),
                        display_name=slug,
                    )
                    for slug in slugs
                ),
                observed_at=None,
                fresh_until=None,
                stale_until=None,
                provider_total=len(slugs),
            )

    return build_model_catalog_service(
        _NoOpenRouterGateway(),
        secret_store=_FakeSecretStore(),
        http_adapters={provider_id: _FakeHttp},
    )


def _catalog_models(page: dict, catalog: dict) -> list[dict]:
    """Rows inline or, when the page sent the list once, by `models_ref` (PR 236)."""
    if catalog.get("models_ref"):
        return page["shared_models"][catalog["models_ref"]]
    return catalog["models"]


def _assert_private_roster(response: httpx.Response) -> None:
    assert response.headers["cache-control"] == "private, no-store"
    vary = {
        item.strip().lower()
        for item in response.headers["vary"].split(",")
        if item.strip()
    }
    assert vary == {"x-dev-user"}


async def test_no_credentials_keeps_only_credentialless_agents_available(
    client: httpx.AsyncClient, users: dict[str, str], monkeypatch
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from harbor.agents.factory import AgentFactory

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    _assert_private_roster(response)
    page = response.json()
    roster = page["items"]
    assert page == {
        "items": roster,
        "total": len(AgentFactory._AGENT_MAP) + len(CUSTOM_AGENT_BINDINGS),
        "limit": 100,
        "offset": 0,
    }
    assert len(roster) == len(AgentFactory._AGENT_MAP) + len(CUSTOM_AGENT_BINDINGS)
    assert {entry["name"] for entry in roster} == {
        name.value for name in AgentFactory._AGENT_MAP
    } | {binding.name for binding in CUSTOM_AGENT_BINDINGS}
    by_name = {entry["name"]: entry for entry in roster}
    available = {
        name for name, entry in by_name.items() if entry["state"] == "available"
    }
    assert available == {
        "nop",
        "oracle",
    }
    assert all(
        entry["reason"]
        for name, entry in by_name.items()
        if name not in {"nop", "oracle"}
    )
    assert all(entry["satisfying_credential_id"] is None for entry in roster)
    assert all(entry["model_catalog"]["choices"] == [] for entry in roster)


async def test_source_proven_gateway_handoff_names_the_missing_smoke(
    client: httpx.AsyncClient, api_app, users: dict[str, str], monkeypatch
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from ge_api.deps import get_harness_registry

    async def retained_registry() -> HarnessRegistryView:
        return HarnessRegistryView.from_snapshot(
            harness_registry.discover_harness_registry(generated_at=datetime.now(UTC))
        )

    api_app.dependency_overrides[get_harness_registry] = retained_registry

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    by_name = {item["name"]: item for item in response.json()["items"]}
    mini_swe = by_name["mini-swe-agent"]
    assert mini_swe["state"] == "unavailable"
    assert mini_swe["routing"]["classification"] == "shared-routing"
    assert mini_swe["reason"] == (
        f"Pinned Harbor {HARBOR_PINNED_VERSION} mini-swe-agent has a source-proven "
        "OpenAI-compatible LiteLLM handoff; this exact harness/model route is "
        "awaiting a retained smoke run."
    )


async def test_agents_expose_retained_harness_routing_facts(
    client: httpx.AsyncClient,
    api_app,
    users: dict[str, str],
) -> None:
    from ge_api.deps import get_harness_registry

    async def retained_registry() -> HarnessRegistryView:
        return HarnessRegistryView.from_snapshot(
            {
                "freshness": "fresh",
                "harnesses": [
                    {
                        "name": "nop",
                        "classification": "credentialless",
                        "routing_mechanism": "credentialless",
                        "accepted_providers": [],
                        "model_name_separator": "/",
                        "credential_channel": "undetermined",
                        "source_sha256": None,
                    },
                    {
                        "name": "claude-code",
                        "classification": "subscription-cli",
                        "routing_mechanism": "external_cli",
                        "accepted_providers": ["anthropic"],
                        "model_name_separator": "/",
                        "credential_channel": "model_connection",
                        "source_sha256": "claude-proof",
                    },
                    {
                        "name": "codex",
                        "classification": "subscription-cli",
                        "routing_mechanism": "external_cli",
                        "accepted_providers": ["openai"],
                        "model_name_separator": "/",
                        "credential_channel": "model_connection",
                        "source_sha256": "codex-proof",
                        "gateway_blocker": (
                            "Pinned Harbor Codex keeps only the final slash-delimited "
                            "model segment before --model, so an "
                            "openrouter/<provider>/<model> identity cannot reach "
                            "Codex intact."
                        ),
                    },
                    {
                        "name": "grok-build",
                        "classification": "shared-routing",
                        "routing_mechanism": "resolved_model_connection",
                        "accepted_providers": ["openai", "openrouter"],
                        "model_name_separator": "/",
                        "credential_channel": "harbor_env",
                        "source_sha256": "grok-proof",
                    },
                    {
                        "name": "hermes",
                        "classification": "unproven",
                        "routing_mechanism": "undetermined",
                        "accepted_providers": ["openrouter"],
                        "model_name_separator": "/",
                        "credential_channel": "os_environ",
                        "source_sha256": "hermes-proof",
                    },
                ],
            }
        )

    api_app.dependency_overrides[get_harness_registry] = retained_registry
    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    by_name = {item["name"]: item for item in response.json()["items"]}
    assert by_name["nop"]["routing"] == {
        "classification": "credentialless",
        "routing_mechanism": "credentialless",
        "accepted_providers": [],
        "model_name_separator": "/",
        "credential_channel": "undetermined",
        "source_sha256": None,
        "gateway_blocker": None,
        "gateway_smoke_proven": False,
        "gateway_smoke_model": None,
        "self_hosted_smoke_proven": False,
        "self_hosted_smoke_model": None,
        "evidence_freshness": "fresh",
        "evidence_error": None,
    }
    assert by_name["claude-code"]["routing"]["classification"] == ("subscription-cli")
    assert by_name["claude-code"]["routing"]["routing_mechanism"] == "external_cli"
    assert by_name["codex"]["routing"]["gateway_blocker"].endswith(
        "identity cannot reach Codex intact."
    )
    assert by_name["grok-build"]["routing"] == {
        "classification": "shared-routing",
        "routing_mechanism": "resolved_model_connection",
        "accepted_providers": ["openai", "openrouter"],
        "model_name_separator": "/",
        "credential_channel": "harbor_env",
        "source_sha256": "grok-proof",
        "gateway_blocker": None,
        "gateway_smoke_proven": False,
        "gateway_smoke_model": None,
        "self_hosted_smoke_proven": False,
        "self_hosted_smoke_model": None,
        "evidence_freshness": "fresh",
        "evidence_error": None,
    }
    assert by_name["hermes"]["routing"]["classification"] == "unproven"


async def test_agents_label_stale_retained_routing_evidence(
    client: httpx.AsyncClient,
    api_app,
    users: dict[str, str],
) -> None:
    from ge_api.deps import get_harness_registry

    async def stale_registry() -> HarnessRegistryView:
        return HarnessRegistryView.from_snapshot(
            {
                "freshness": "stale",
                "refresh_error": "RuntimeError: Harbor unavailable",
                "harnesses": [
                    {
                        "name": "grok-build",
                        "classification": "adapter-routing",
                        "routing_mechanism": "agent_env",
                        "accepted_providers": ["openrouter"],
                        "model_name_separator": "/",
                        "credential_channel": "harbor_env",
                        "source_sha256": "grok-proof",
                    }
                ],
            }
        )

    api_app.dependency_overrides[get_harness_registry] = stale_registry
    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    by_name = {item["name"]: item for item in response.json()["items"]}
    assert by_name["grok-build"]["routing"]["evidence_freshness"] == "stale"
    assert by_name["grok-build"]["routing"]["evidence_error"] == (
        "RuntimeError: Harbor unavailable"
    )
    assert by_name["nop"]["reason"] is None
    assert by_name["oracle"]["reason"] is None
    assert by_name["claude-code"]["credential_provider"] == "anthropic"
    assert by_name["claude-code"]["credential_kinds"] == [
        "oauth_subscription",
        "api_key",
    ]
    assert by_name["codex"]["credential_provider"] == "openai"
    assert by_name["codex"]["model_catalog"]["state"] == "runtime_default"
    assert by_name["aider"]["credential_provider"] is None
    assert by_name["aider"]["model_catalog"]["state"] == "unknown"


async def test_retained_gateway_proof_surfaces_its_exact_model_without_byo_credential(
    client: httpx.AsyncClient,
    api_app,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    from ge_api.deps import get_harness_registry
    from ge_api.services import agents as agents_service

    model = "openrouter/inclusionai/ling-3.0-flash-fin:free"
    observed = datetime(2026, 8, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)

    async def retained_registry() -> HarnessRegistryView:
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
                        "gateway_smoke_model": model,
                    }
                ],
            }
        )

    api_app.dependency_overrides[get_harness_registry] = retained_registry
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=object(),
    )
    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    goose = next(row for row in response.json()["items"] if row["name"] == "goose")
    assert goose["state"] == "available"
    assert goose["credential_provider"] is None
    assert goose["satisfying_credential_id"] is None
    assert goose["model_catalog"] == {
        "state": "gateway_proven",
        "choices": ["inclusionai/ling-3.0-flash-fin:free"],
    }

    monkeypatch.setattr(
        harness_registry,
        "_utcnow",
        lambda: observed + timedelta(seconds=harness_registry.MAX_SNAPSHOT_AGE_SECONDS),
    )
    expired = await client.get("/agents", headers=as_user(users["contributor"]))
    expired_goose = next(
        row for row in expired.json()["items"] if row["name"] == "goose"
    )
    assert expired_goose["state"] == "unavailable"
    assert expired_goose["model_catalog"]["state"] != "gateway_proven"

    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)
    native_definitions = agents_service.native_agent_definitions()
    goose_definition = next(
        definition for definition in native_definitions if definition.name == "goose"
    )
    monkeypatch.setattr(
        agents_service,
        "native_agent_definitions",
        lambda: (dataclasses.replace(goose_definition, discovery_fallback=True),),
    )
    fallback = await client.get("/agents", headers=as_user(users["contributor"]))
    fallback_goose = fallback.json()["items"][0]
    assert fallback_goose["name"] == "goose"
    assert fallback_goose["state"] == "unavailable"
    assert fallback_goose["model_catalog"]["state"] != "gateway_proven"
    monkeypatch.setattr(
        agents_service, "native_agent_definitions", lambda: native_definitions
    )

    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=None,
    )
    unavailable = await client.get("/agents", headers=as_user(users["contributor"]))
    without_gateway = next(
        row for row in unavailable.json()["items"] if row["name"] == "goose"
    )
    assert without_gateway["state"] == "unavailable"
    assert without_gateway["reason"] == (
        "A retained gateway smoke proves this harness, but the platform LiteLLM "
        "gateway is not configured."
    )
    assert without_gateway["model_catalog"]["choices"] == []


def _goose_gateway_registry(observed: datetime):
    """A registry override serving one gateway-proven goose row."""

    async def registry() -> HarnessRegistryView:
        """The retained snapshot, as the production dependency would build it."""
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

    return registry


async def _store_gateway_rows(
    session: AsyncSession, *aliases: str, gateway_id: str = "http://127.0.0.1:4000"
) -> None:
    """Store each `<provider>/<model>` alias as that provider's gateway listing, as
    the platform catalog sync does."""
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
    )

    for alias in aliases:
        provider = alias.partition("/")[0]
        model = CatalogModel(
            provider_model_id=alias,
            harbor_model_name=f"openai/{alias}",
            provider=provider,
            display_name=alias,
        )
        await store_gateway_catalog(
            session,
            gateway_id,
            provider,
            ModelCatalog(
                provider=CredentialProvider(provider),
                credential_id=None,
                endpoint="platform-gateway",
                freshness=CatalogFreshness.FRESH,
                models=(model,),
                observed_at=datetime.now(UTC),
                fresh_until=None,
                stale_until=None,
                provider_total=1,
            ),
        )


async def test_stored_gateway_rows_serve_the_roster_without_a_model_info_request(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """36: two roster reads list the stored models of `cheaperinference` and `deepseek`
    (460: every non-openrouter row is read) and send the gateway no `/model/info`."""
    from ge_api.deps import get_harness_registry
    from ge_core.adapters.litellm_proxy import LiteLlmProxyClient

    observed = datetime.now(UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)
    asked: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Count each request the gateway receives and answer with no rows."""
        asked.append(request.url.path)
        return httpx.Response(200, json={"data": []})

    await _store_gateway_rows(
        session, "cheaperinference/gpt-4.1-nano", "deepseek/deepseek-chat"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        api_app.dependency_overrides[get_harness_registry] = _goose_gateway_registry(
            observed
        )
        api_app.state.services = dataclasses.replace(
            api_app.state.services,
            gateway_route_lifecycle=object(),
            litellm_proxy=LiteLlmProxyClient(
                base_url="http://127.0.0.1:4000", master_key="sk-master", http=http
            ),
        )
        headers = as_user(users["contributor"])

        first = await client.get("/agents", headers=headers)
        second = await client.get("/agents", headers=headers)

    assert asked == []
    for response in (first, second):
        assert response.status_code == 200, response.text
        goose = next(row for row in response.json()["items"] if row["name"] == "goose")
        choices = goose["model_catalog"]["choices"]
        assert "openai/cheaperinference/gpt-4.1-nano" in choices
        assert "openai/deepseek/deepseek-chat" in choices


async def test_roster_reads_only_the_configured_gateway_rows(
    client: httpx.AsyncClient, api_app, session, monkeypatch: pytest.MonkeyPatch, users
) -> None:
    """Two gateway processes sharing a database see only their own model list."""
    from ge_api.deps import get_harness_registry
    from ge_core.adapters.litellm_proxy import LiteLlmProxyClient

    observed = datetime.now(UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)
    first = "https://gateway-one.example"
    second = "https://gateway-two.example"
    await _store_gateway_rows(session, "deepseek/first", gateway_id=first)
    await _store_gateway_rows(session, "deepseek/second", gateway_id=second)
    api_app.dependency_overrides[get_harness_registry] = _goose_gateway_registry(
        observed
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"data": []}))
    ) as http:
        for gateway_id, expected, excluded in (
            (first, "openai/deepseek/first", "openai/deepseek/second"),
            (second, "openai/deepseek/second", "openai/deepseek/first"),
        ):
            api_app.state.services = dataclasses.replace(
                api_app.state.services,
                gateway_route_lifecycle=object(),
                litellm_proxy=LiteLlmProxyClient(
                    base_url=gateway_id, master_key="sk-master", http=http
                ),
            )
            response = await client.get(
                "/agents", headers=as_user(users["contributor"])
            )
            assert response.status_code == 200, response.text
            goose = next(
                row for row in response.json()["items"] if row["name"] == "goose"
            )
            choices = goose["model_catalog"]["choices"]
            assert expected in choices and excluded not in choices


@pytest.mark.parametrize(
    ("owner", "plugin_picks", "reads_rows"),
    [(False, False, False), (True, True, False), (True, False, True)],
)
async def test_the_roster_reads_stored_gateway_rows_only_for_the_owners_platform_route(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
    owner: bool,
    plugin_picks: bool,
    reads_rows: bool,
) -> None:
    """A non-owner and a plugin pick read no stored gateway row, which only the owner's
    platform route lists; the owner's plain read takes one per gateway provider."""
    from ge_api.deps import get_harness_registry
    from ge_api.routers import agents as agents_router
    from ge_core.adapters.litellm_proxy import LiteLlmProxyClient

    observed = datetime.now(UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)
    read: list[str] = []
    original = agents_router.stored_gateway_models

    async def recording(session_, provider_id, *, gateway_id):
        """Record the provider asked for, then read its stored row."""
        read.append(provider_id)
        return await original(session_, provider_id, gateway_id=gateway_id)

    monkeypatch.setattr(agents_router, "stored_gateway_models", recording)
    monkeypatch.setattr(agents_router, "may_spend_owner_keys", lambda *_: owner)
    await _store_gateway_rows(session, "cheaperinference/gpt-4.1-nano")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"data": []}))
    ) as http:
        api_app.dependency_overrides[get_harness_registry] = _goose_gateway_registry(
            observed
        )
        api_app.state.services = dataclasses.replace(
            api_app.state.services,
            gateway_route_lifecycle=object(),
            litellm_proxy=LiteLlmProxyClient(
                base_url="http://127.0.0.1:4000", master_key="sk-master", http=http
            ),
        )
        response = await client.get(
            "/agents",
            params={"plugin_picks": "true"} if plugin_picks else {},
            headers=as_user(users["contributor"]),
        )

    assert response.status_code == 200, response.text
    assert read == (list(gateway_providers()) if reads_rows else [])


async def test_a_deepseek_key_adds_its_own_byok_route_to_gateway_agents(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """460: every LITELLM_BYOK row's runnable keys become user-funded routes,
    listed from the stored list the real adapter took over the recorded body."""
    from test_credential_models_api import _store_listing

    from ge_api.deps import get_harness_registry, get_model_catalogs
    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.adapters.provider_http_catalogs import OpenAICompatibleModelsCatalog
    from ge_core.models.model_providers import MODEL_PROVIDERS

    observed = datetime.now(UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)

    async def retained_registry() -> HarnessRegistryView:
        return HarnessRegistryView.from_snapshot(
            {
                "freshness": "fresh",
                "generated_at": observed.isoformat(),
                "harnesses": [
                    {
                        "name": "goose",
                        "classification": "shared-routing",
                        "routing_mechanism": "resolved_model_connection",
                        "accepted_providers": ["openai"],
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

    async def accept(*args, **kwargs):
        return None

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", accept)
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
    )
    credential_id = await _register(
        client,
        users,
        provider="deepseek",
        kind="api_key",
        label="my_deepseek",
        secret="sk-deepseek-private-A9x_Kd3Qw8Ex2m",
    )
    body = (
        Path(__file__).resolve().parents[3]
        / "packages/ge-core/tests/fixtures/deepseek-models-2026-09-22.json"
    ).read_bytes()
    source = OpenAICompatibleModelsCatalog(
        MODEL_PROVIDERS["deepseek"],
        api_app.state.services.secrets,
        transport=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))
        ),
    )
    service = ModelCatalogService({"deepseek": source}, MODEL_PROVIDERS)
    await _store_listing(session, UUID(credential_id), service, "deepseek")
    api_app.dependency_overrides[get_harness_registry] = retained_registry
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=object(),
        litellm_proxy=SimpleNamespace(base_url="http://127.0.0.1:4000"),
    )
    try:
        response = await client.get("/agents", headers=as_user(users["contributor"]))
    finally:
        api_app.dependency_overrides.pop(get_harness_registry)
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    goose = next(row for row in response.json()["items"] if row["name"] == "goose")
    byok = [r for r in goose["model_routes"] if r["funding_route"] == "byo_api_key"]
    assert [(r["provider"], r["credential_id"]) for r in byok] == [
        ("deepseek", credential_id)
    ]
    assert byok[0]["catalog"]["choices"] == [
        "deepseek/deepseek-flash",
        "deepseek/deepseek-v4-pro",
    ]


# Review finding declined: kept among the own-key route tests around it, which share
# `_register` and the registry setup; splitting this module is a change of its own.
@pytest.mark.parametrize(
    "case", ["designated", "newest", "newest_lists_none", "newest_unavailable"]
)
async def test_the_roster_lists_only_the_preferred_and_named_own_keys(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
    case: str,
) -> None:
    """Issue 1784: list the default or named keys first, then others if none have
    models; each selected key reads its stored list without a provider call."""
    from test_credential_models_api import _store_listing

    from ge_api.deps import get_harness_registry, get_model_catalogs
    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.adapters.provider_http_catalogs import OpenAICompatibleModelsCatalog
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.ports.model_gateway import CatalogFreshness, CatalogUnavailableReason

    observed = datetime.now(UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)

    async def retained_registry() -> HarnessRegistryView:
        """A fresh registry where goose is gateway-proven."""
        return HarnessRegistryView.from_snapshot(
            {
                "freshness": "fresh",
                "generated_at": observed.isoformat(),
                "harnesses": [
                    {
                        "name": "goose",
                        "classification": "shared-routing",
                        "routing_mechanism": "resolved_model_connection",
                        "accepted_providers": ["openai"],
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

    class _Recorded(ModelCatalogService):
        """The real service, noting each key an own-key listing is asked for."""

        listed: list[str] = []

        async def own_key_catalog(self, provider_id, *, credential, freshness):
            """Note the key, then list it as the real service does; in the last case
            the first key read lists no model."""
            self.listed.append(str(credential.credential_id))
            listing = await super().own_key_catalog(
                provider_id, credential=credential, freshness=freshness
            )
            if case == "newest_lists_none" and len(self.listed) == 1:
                return dataclasses.replace(listing, models=())
            if case == "newest_unavailable" and len(self.listed) == 1:
                return dataclasses.replace(
                    listing,
                    models=(),
                    freshness=CatalogFreshness.UNAVAILABLE,
                    reason=CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
                )
            return listing

    async def accept(*args, **kwargs):
        """Accept any key without a live check."""
        return None

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", accept)
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
    )
    ids = [
        await _register(
            client,
            users,
            provider="deepseek",
            kind="api_key",
            label=f"deepseek_{index}",
            secret="sk-deepseek-" + f"Rd{index}Lst9" * 4,
        )
        for index in range(6)
    ]
    if case == "designated":
        default = await client.put(
            f"/settings/credentials/{ids[0]}/default",
            headers=as_user(users["contributor"]),
        )
        assert default.status_code == 200, default.text
    body = (
        Path(__file__).resolve().parents[3]
        / "packages/ge-core/tests/fixtures/deepseek-models-2026-09-22.json"
    ).read_bytes()
    asked: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """The recorded reply, noting each request the provider receives."""
        asked.append(str(request.url))
        return httpx.Response(200, content=body)

    source = OpenAICompatibleModelsCatalog(
        MODEL_PROVIDERS["deepseek"],
        api_app.state.services.secrets,
        transport=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    service = _Recorded({"deepseek": source}, MODEL_PROVIDERS)
    for credential_id in ids:
        await _store_listing(session, UUID(credential_id), service, "deepseek")
    asked.clear()
    api_app.dependency_overrides[get_harness_registry] = retained_registry
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=object(),
        litellm_proxy=SimpleNamespace(base_url="http://127.0.0.1:4000"),
    )
    try:
        response = await client.get(
            "/agents",
            params={"credential": ids[4]} if case == "designated" else {},
            headers=as_user(users["contributor"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_harness_registry)
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    goose = next(row for row in response.json()["items"] if row["name"] == "goose")
    assert goose["state"] == "available"
    routes = {
        r["credential_id"]: r["catalog"]["choices"]
        for r in goose["model_routes"]
        if r["funding_route"] == "byo_api_key"
    }
    listed = ["deepseek/deepseek-flash", "deepseek/deepseek-v4-pro"]
    if case == "designated":
        assert set(routes) == set(ids)
        assert sorted(service.listed) == sorted([ids[0], ids[4]])
        assert [routes[key] for key in ids] == [listed, [], [], [], listed, []]
    elif case == "newest":
        assert set(routes) == set(ids)
        # With no default, the first route is listed, since a first pick takes it.
        first = next(iter(routes))
        assert service.listed == [first]
        assert [routes[key] for key in routes] == [listed, [], [], [], [], []]
    elif case == "newest_lists_none":
        # The newest key lists no model, so its route drops and every other is listed.
        assert sorted(service.listed) == sorted(ids)
        assert set(routes) == set(ids) - {service.listed[0]}
        assert all(choices == listed for choices in routes.values())
    else:
        assert service.listed[0] in routes
        failed = next(
            route
            for route in goose["model_routes"]
            if route.get("credential_id") == service.listed[0]
        )
        assert failed["catalog"]["reason"] == "provider_unavailable"
        assert failed["catalog"]["choices"] == []
    assert asked == []


async def test_an_anthropic_key_adds_an_own_key_route_except_where_it_is_native(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """The opencode bug (2026-10-22): an Anthropic key funds a gateway harness;
    claude-code takes the key itself, so it gets no own-key gateway route."""
    from test_credential_models_api import _store_listing

    from ge_api.deps import get_harness_registry, get_model_catalogs
    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.adapters.provider_http_catalogs import AnthropicModelsCatalog
    from ge_core.models.model_providers import MODEL_PROVIDERS

    observed = datetime.now(UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)
    proven_row = {
        "classification": "shared-routing",
        "routing_mechanism": "resolved_model_connection",
        "accepted_providers": ["openai"],
        "model_name_separator": "/",
        "credential_channel": "model_connection",
        "source_sha256": "a" * 64,
        "gateway_protocol": "openai_compatible",
        "gateway_smoke_proven": True,
        "gateway_smoke_model": "openrouter/openai/gpt-5-mini",
    }

    async def retained_registry() -> HarnessRegistryView:
        """A fresh registry where goose and claude-code are gateway-proven."""
        return HarnessRegistryView.from_snapshot(
            {
                "freshness": "fresh",
                "generated_at": observed.isoformat(),
                "harnesses": [
                    {"name": "goose", **proven_row},
                    {"name": "claude-code", **proven_row},
                ],
            }
        )

    async def accept(*args, **kwargs):
        """Accept any key without a live check."""
        return None

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", accept)
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
    )
    credential_id = await _register(
        client,
        users,
        provider="anthropic",
        kind="api_key",
        label="my_anthropic",
        secret="sk-ant-api03-private-A9x_Kd3Qw8Ex2mQw8Ex2m",
    )
    body = (
        Path(__file__).resolve().parents[3]
        / "packages/ge-core/tests/fixtures/anthropic-models-2026-10-22.json"
    ).read_bytes()
    source = AnthropicModelsCatalog(
        MODEL_PROVIDERS["anthropic"],
        api_app.state.services.secrets,
        transport=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))
        ),
    )
    service = ModelCatalogService({"anthropic": source}, MODEL_PROVIDERS)
    await _store_listing(session, UUID(credential_id), service, "anthropic")
    api_app.dependency_overrides[get_harness_registry] = retained_registry
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=object(),
        litellm_proxy=SimpleNamespace(base_url="http://127.0.0.1:4000"),
    )
    try:
        response = await client.get("/agents", headers=as_user(users["contributor"]))
    finally:
        api_app.dependency_overrides.pop(get_harness_registry)
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    items = {row["name"]: row for row in response.json()["items"]}

    def own_key(name: str) -> list[tuple[str, str]]:
        """The (provider, credential) pairs of a harness's own-key routes."""
        return [
            (route["provider"], route["credential_id"])
            for route in items[name]["model_routes"]
            if route["funding_route"] == "byo_api_key"
        ]

    assert own_key("goose") == [("anthropic", credential_id)]
    assert own_key("claude-code") == []
    goose = next(
        r for r in items["goose"]["model_routes"] if r["funding_route"] == "byo_api_key"
    )
    assert "anthropic/claude-haiku-5-5" in goose["catalog"]["choices"]


@contextlib.asynccontextmanager
async def _own_key_gateway(
    api_app, monkeypatch: pytest.MonkeyPatch, *, listing_status: int = 200
):
    """The gateway set up for own keys, yielding the service that lists Anthropic from
    its recorded reply; `listing_status=401` is Anthropic refusing a dead key."""
    from ge_api.deps import get_model_catalogs
    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.adapters.provider_http_catalogs import AnthropicModelsCatalog
    from ge_core.models.model_providers import MODEL_PROVIDERS

    async def accept(*args, **kwargs):
        """Accept any key without a live check."""
        return None

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", accept)
    body = (
        Path(__file__).resolve().parents[3]
        / "packages/ge-core/tests/fixtures/anthropic-models-2026-10-22.json"
    ).read_bytes()
    source = AnthropicModelsCatalog(
        MODEL_PROVIDERS["anthropic"],
        api_app.state.services.secrets,
        transport=httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(listing_status, content=body)
            )
        ),
    )
    before = api_app.state.services
    api_app.state.services = dataclasses.replace(
        before,
        settings=before.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
        gateway_route_lifecycle=object(),
    )
    service = ModelCatalogService({"anthropic": source}, MODEL_PROVIDERS)
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        yield service
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)
        api_app.state.services = before


async def test_plugin_picks_offer_a_graph_harness_on_a_key_the_gateway_can_call(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """The Alert triage card (2026-11-12): langgraph has no trial route, yet a plugin
    runs it on an Anthropic key, so the plugin picker offers it; a launch does not."""
    from test_credential_models_api import _store_listing

    headers = as_user(users["contributor"])
    async with _own_key_gateway(api_app, monkeypatch) as service:
        credential_id = await _register(
            client,
            users,
            provider="anthropic",
            kind="api_key",
            label="my_anthropic",
            secret="sk-ant-api03-private-A9x_Kd3Qw8Ex2mQw8Ex2m",
        )
        await _store_listing(session, UUID(credential_id), service, "anthropic")
        picked = await client.get(
            "/agents?agent=langgraph&plugin_picks=true", headers=headers
        )
        verdict = await client.get(
            "/agents?defer_models=true&plugin_picks=true", headers=headers
        )
        launch = await client.get("/agents?agent=langgraph", headers=headers)

    assert picked.status_code == 200, picked.text
    (row,) = picked.json()["items"]
    assert (row["state"], row.get("reason")) == ("available", None)
    (route,) = row["model_routes"]
    assert (route["funding_route"], route["provider"], route["credential_id"]) == (
        "byo_api_key",
        "anthropic",
        credential_id,
    )
    assert "anthropic/claude-haiku-5-5" in route["catalog"]["choices"]
    deferred = {item["name"]: item for item in verdict.json()["items"]}
    assert deferred["langgraph"]["state"] == "available"
    (trial,) = launch.json()["items"]
    assert trial["state"] == "unavailable"
    assert trial["model_routes"] == []


async def test_plugin_picks_ask_for_a_key_when_none_can_run_the_harness(
    client: httpx.AsyncClient,
    api_app,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """With no API key the gateway can call, the picker says what to add, not that
    Harbor refuses OpenRouter, which is the trial launcher's reason."""
    async with _own_key_gateway(api_app, monkeypatch):
        response = await client.get(
            "/agents?agent=langgraph&plugin_picks=true",
            headers=as_user(users["contributor"]),
        )

    assert response.status_code == 200, response.text
    (row,) = response.json()["items"]
    assert row["state"] == "unavailable"
    assert row["reason"] == (
        "langgraph runs plugins on an API key the gateway can call; "
        "add one in Settings › Credentials."
    )


async def test_plugin_picks_say_so_when_no_key_lists_its_models(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """A key its provider refuses still reads usable (three of the owner's did on
    2026-11-12): the verdict list offers langgraph, the picked row says why not."""
    from ge_api.testing import seed_cli_listing

    headers = as_user(users["contributor"])
    async with _own_key_gateway(api_app, monkeypatch, listing_status=401):
        credential_id = await _register(
            client,
            users,
            provider="anthropic",
            kind="api_key",
            label="dead_anthropic",
            secret="sk-ant-api03-private-A9x_Kd3Qw8Ex2mQw8Ex2m",
        )
        await seed_cli_listing(
            session,
            credential_id,
            harness="anthropic",
            version="*",
            slugs=[],
            reason="credential_unusable",
        )
        picked = await client.get(
            "/agents?agent=langgraph&plugin_picks=true", headers=headers
        )
        verdict = await client.get(
            "/agents?defer_models=true&plugin_picks=true", headers=headers
        )

    assert picked.status_code == 200, picked.text
    (row,) = picked.json()["items"]
    (failed_route,) = row["model_routes"]
    assert failed_route["catalog"]["choices"] == []
    assert failed_route["catalog"]["reason"] == "credential_unusable"
    assert (row["state"], row["reason"]) == (
        "unavailable",
        "None of your API keys lists its models right now, so langgraph has "
        "nothing to pick; check them in Settings › Credentials.",
    )
    deferred = {item["name"]: item for item in verdict.json()["items"]}
    assert deferred["langgraph"]["state"] == "available"


async def test_plugin_picks_offer_no_key_route_a_plugin_save_refuses(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """grok-build (CodeRabbit, PR 1803): a trial routes own keys through its gateway
    proof, a plugin run takes its sign-in only, so a plugin pick lists no key route."""
    from test_credential_models_api import _store_listing

    from ge_api.deps import get_harness_registry

    observed = datetime.now(UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)

    async def retained_registry() -> HarnessRegistryView:
        """grok-build's routing row as the roster served it on 2026-11-12."""
        return HarnessRegistryView.from_snapshot(
            {
                "freshness": "fresh",
                "generated_at": observed.isoformat(),
                "harnesses": [
                    {
                        "name": "grok-build",
                        "classification": "adapter-routing",
                        "routing_mechanism": "agent_env",
                        "accepted_providers": ["anthropic", "openai", "openrouter"],
                        "model_name_separator": "/",
                        "credential_channel": "model_connection",
                        "source_sha256": "0" * 64,
                        "gateway_protocol": "openai_compatible",
                        "gateway_smoke_proven": True,
                        "gateway_smoke_model": (
                            "openrouter/inclusionai/ling-3.0-flash-fin:free"
                        ),
                    }
                ],
            }
        )

    headers = as_user(users["contributor"])
    api_app.dependency_overrides[get_harness_registry] = retained_registry
    try:
        async with _own_key_gateway(api_app, monkeypatch) as service:
            credential_id = await _register(
                client,
                users,
                provider="anthropic",
                kind="api_key",
                label="my_anthropic",
                secret="sk-ant-api03-private-A9x_Kd3Qw8Ex2mQw8Ex2m",
            )
            await _store_listing(session, UUID(credential_id), service, "anthropic")
            trial = await client.get("/agents?agent=grok-build", headers=headers)
            picked = await client.get(
                "/agents?agent=grok-build&plugin_picks=true", headers=headers
            )
    finally:
        api_app.dependency_overrides.pop(get_harness_registry)

    def routes(response: httpx.Response) -> list[tuple[str, str | None]]:
        """Each of the row's routes as its funding and its credential."""
        assert response.status_code == 200, response.text
        (row,) = response.json()["items"]
        return [
            (route["funding_route"], route.get("credential_id"))
            for route in row["model_routes"]
        ]

    assert routes(trial) == [("platform", None), ("byo_api_key", credential_id)]
    # Nor the platform-funded route (in-repo review): a plugin pick needs a credential.
    assert routes(picked) == []
    assert picked.json()["items"][0].get("gateway_models") is None


async def test_agents_keep_platform_and_cheaperinference_byok_routes_distinct(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    from ge_api.deps import get_harness_registry, get_model_catalogs

    observed = datetime.now(UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)

    async def retained_registry() -> HarnessRegistryView:
        return HarnessRegistryView.from_snapshot(
            {
                "freshness": "fresh",
                "generated_at": observed.isoformat(),
                "harnesses": [
                    {
                        "name": "goose",
                        "classification": "shared-routing",
                        "routing_mechanism": "resolved_model_connection",
                        "accepted_providers": ["openai"],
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

    await _store_gateway_rows(session, "cheaperinference/gpt-4.1-nano")

    async def accept(*args, **kwargs):
        return None

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", accept)
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
    )
    first_credential_id = await _register(
        client,
        users,
        provider="cheaperinference",
        kind="api_key",
        label="my_cheaperinference",
        secret="ci-private-key-A9x_Kd3Qw8Ex2mQw8Ex2m",
    )
    second_credential_id = await _register(
        client,
        users,
        provider="cheaperinference",
        kind="api_key",
        label="backup_cheaperinference",
        secret="ci-backup-key-B8y_Le4Rx9Fy3nRx9Fy3n",
    )
    api_app.dependency_overrides[get_harness_registry] = retained_registry
    api_app.dependency_overrides[get_model_catalogs] = lambda: (
        _service_with_fake_http_provider("cheaperinference", ["gpt-4.1-nano"])
    )
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=object(),
        litellm_proxy=SimpleNamespace(base_url="http://127.0.0.1:4000"),
    )
    try:
        # Neither key is the default, so the read names both lists (#1784).
        response = await client.get(
            "/agents",
            params={"credential": [first_credential_id, second_credential_id]},
            headers=as_user(users["contributor"]),
        )
        api_app.state.services = dataclasses.replace(
            api_app.state.services,
            settings=api_app.state.services.settings.model_copy(
                update={"cheaperinference_byok_enabled": False}
            ),
        )
        dark = await client.get("/agents", headers=as_user(users["contributor"]))
    finally:
        api_app.dependency_overrides.pop(get_harness_registry)
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    goose = next(row for row in response.json()["items"] if row["name"] == "goose")
    routes = goose["model_routes"]
    assert [route["funding_route"] for route in routes] == [
        "platform",
        "byo_api_key",
        "byo_api_key",
    ]
    assert "credential_id" not in routes[0]
    assert {
        (route["credential_id"], route["credential_label"]) for route in routes[1:]
    } == {
        (first_credential_id, "my_cheaperinference"),
        (second_credential_id, "backup_cheaperinference"),
    }
    assert all(route["provider"] == "cheaperinference" for route in routes[1:])
    assert all(
        route["catalog"]["choices"] == ["cheaperinference/gpt-4.1-nano"]
        for route in routes[1:]
    )
    assert all("models" not in route["catalog"] for route in routes[1:])

    assert dark.status_code == 200, dark.text
    dark_goose = next(row for row in dark.json()["items"] if row["name"] == "goose")
    assert [route["funding_route"] for route in dark_goose["model_routes"]] == [
        "platform"
    ]


async def test_retained_gateway_transport_surfaces_the_live_openrouter_catalog(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """A retained-gateway harness lists the stored OpenRouter models as its choices."""
    from ge_api.deps import get_harness_registry
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
    )

    observed = datetime(2026, 8, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)

    async def retained_registry() -> HarnessRegistryView:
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
                        "gateway_smoke_model": (
                            "openrouter/inclusionai/ling-3.0-flash-fin:free"
                        ),
                    }
                ],
            }
        )

    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "openrouter_key",
            "secret": "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2m",
        },
        headers=headers,
    )
    models = tuple(
        CatalogModel(
            provider_model_id=model,
            harbor_model_name=f"openrouter/{model}",
            display_name=model,
        )
        for model in ("openai/gpt-4.1", "inclusionai/ling-3.0-flash-fin:free")
    )
    gateway = _RosterGateway(
        ModelCatalog(
            provider=CredentialProvider.OPENROUTER,
            credential_id=UUID(created.json()["credential_id"]),
            endpoint="https://openrouter.example/api/v1",
            freshness=CatalogFreshness.FRESH,
            models=models,
            observed_at=observed,
            fresh_until=observed + timedelta(seconds=300),
            stale_until=observed + timedelta(seconds=1800),
            provider_total=len(models),
        )
    )
    api_app.dependency_overrides[get_harness_registry] = retained_registry
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=object(),
        model_gateway=gateway,
    )
    await store_platform_catalog(session, "openrouter", gateway.catalog)

    response = await client.get("/agents?limit=200", headers=headers)

    assert response.status_code == 200, response.text
    goose = next(row for row in response.json()["items"] if row["name"] == "goose")
    assert goose["model_catalog"]["choices"] == [
        "openrouter/openai/gpt-4.1",
        "openrouter/inclusionai/ling-3.0-flash-fin:free",
    ]


async def test_a_model_past_the_roster_page_is_reachable_via_search(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """Ticket 169 review: the roster bounds its embedded page, but a model
    past it is still findable via search, never silently dropped."""
    from ge_api.deps import get_harness_registry
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
    )

    observed = datetime(2026, 8, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)
    target = "inclusionai/ling-3.0-flash-fin:free"

    async def retained_registry() -> HarnessRegistryView:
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
                        "gateway_smoke_model": f"openrouter/{target}",
                    }
                ],
            }
        )

    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "openrouter_key",
            "secret": "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2m",
        },
        headers=headers,
    )
    # 550 ids sorting before "inclusionai/", so the target lands well past
    # the retired `models[:512]` cutoff -- exactly the trigger evidence.
    filler = [f"aaa/model-{i:04d}" for i in range(550)]
    ids = sorted([*filler, target])
    models = tuple(
        CatalogModel(
            provider_model_id=model_id,
            harbor_model_name=f"openrouter/{model_id}",
            display_name=model_id,
        )
        for model_id in ids
    )
    gateway = _RosterGateway(
        ModelCatalog(
            provider=CredentialProvider.OPENROUTER,
            credential_id=UUID(created.json()["credential_id"]),
            endpoint="https://openrouter.example/api/v1",
            freshness=CatalogFreshness.FRESH,
            models=models,
            observed_at=observed,
            fresh_until=observed + timedelta(seconds=300),
            stale_until=observed + timedelta(seconds=1800),
            provider_total=len(models),
        )
    )
    api_app.dependency_overrides[get_harness_registry] = retained_registry
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=object(),
        model_gateway=gateway,
    )
    await store_platform_catalog(session, "openrouter", gateway.catalog)

    response = await client.get("/agents?limit=200", headers=headers)

    assert response.status_code == 200, response.text
    goose = next(row for row in response.json()["items"] if row["name"] == "goose")
    catalog = goose["model_catalog"]
    assert ids.index(target) > 512
    # Past the roster's own bounded page now (ticket 169 review), not the
    # embedded choices -- reachable via search, still launchable via targets.
    assert catalog["provider_total"] == 551
    assert catalog["truncated"] is True
    assert len(catalog["choices"]) == 200
    assert catalog["choices"].count(f"openrouter/{target}") == 0

    search = await client.get(
        "/agents/openrouter/models", params={"q": "ling-3.0-flash-fin"}, headers=headers
    )
    assert search.status_code == 200, search.text
    assert [item["provider_model_id"] for item in search.json()["items"]] == [target]


@pytest.mark.parametrize("owner_keys_routes", [True, False])
async def test_retained_gateway_transport_merges_live_and_registered_catalogs(
    session: AsyncSession, owner_keys_routes: bool
) -> None:
    """A proven gateway offers live OpenRouter and provider-tagged DB rows."""
    from ge_api.services.agents import list_agent_roster
    from ge_core.ports.model_gateway import CatalogFreshness, CatalogModel, ModelCatalog

    registry = HarnessRegistryView.from_snapshot(
        {
            "freshness": "fresh",
            "generated_at": datetime.now(UTC).isoformat(),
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
                    "gateway_smoke_model": (
                        "openrouter/inclusionai/ling-3.0-flash-sante:free"
                    ),
                }
            ],
        }
    )

    observed = datetime.now(UTC)
    live_ids = (
        "anthropic/claude-sonnet-4.6",
        "inclusionai/ling-3.0-flash-sante:free",
        "openai/gpt-5-mini",
    )
    live_models = tuple(
        CatalogModel(
            provider_model_id=model_id,
            harbor_model_name=f"openrouter/{model_id}",
            display_name=model_id,
            provider="openrouter",
        )
        for model_id in live_ids
    )
    registered = CatalogModel(
        provider_model_id="cheaperinference/gpt-4.1-nano",
        harbor_model_name="openai/cheaperinference/gpt-4.1-nano",
        display_name="GPT 4.1 Nano",
        provider="cheaperinference",
    )

    class _PublicOpenRouterGateway:
        """A caller with no OpenRouter credential still gets this catalog
        (193): the row's `catalog_public` fact, not a per-user key."""

        async def list_models(self, credential, freshness) -> ModelCatalog:
            del credential, freshness
            return ModelCatalog(
                provider=CredentialProvider.OPENROUTER,
                credential_id=None,
                endpoint="fake public openrouter",
                freshness=CatalogFreshness.FRESH,
                models=live_models,
                observed_at=observed,
                fresh_until=observed + timedelta(seconds=300),
                stale_until=observed + timedelta(seconds=1800),
                provider_total=len(live_models),
            )

    catalogs = build_model_catalog_service(_PublicOpenRouterGateway())

    roster = await list_agent_roster(
        session,
        user_id="contributor-7",
        catalogs=catalogs,
        harness_registry=registry,
        platform_gateway_available=True,
        platform_gateway_models=(registered,),
        owner_keys_routes=owner_keys_routes,
    )

    goose = next(row for row in roster if row.name == "goose")
    if not owner_keys_routes:
        # Not the owner, and identities are real: the platform key is not offered.
        assert goose.state != "available"
        assert goose.reason == "This harness runs only on the owner's own key."
        assert all(route.funding_route != "platform" for route in goose.model_routes)
        # Review P2: the launcher picks gateway_models first, so it must not exist.
        assert goose.gateway_models is None
        return
    assert goose.gateway_models is not None
    assert goose.gateway_models.state == "gateway_proven"
    assert goose.gateway_models.choices == [
        "openai/cheaperinference/gpt-4.1-nano",
        "openrouter/anthropic/claude-sonnet-4.6",
        "openrouter/inclusionai/ling-3.0-flash-sante:free",
        "openrouter/openai/gpt-5-mini",
    ]
    assert [model.provider_model_id for model in goose.gateway_models.models or []] == [
        "cheaperinference/gpt-4.1-nano",
        "anthropic/claude-sonnet-4.6",
        "inclusionai/ling-3.0-flash-sante:free",
        "openai/gpt-5-mini",
    ]
    # The picker groups and labels by this field, never by parsing the Harbor
    # name (PR 412 review: "openai/cheaperinference/…" read as OpenAI).
    assert [model.provider for model in goose.gateway_models.models or []] == [
        "cheaperinference",
        "openrouter",
        "openrouter",
        "openrouter",
    ]
    assert goose.gateway_models.provider_total == len(live_ids) + 1
    assert goose.gateway_models.observed_at == observed
    assert goose.gateway_models.fresh_until == observed + timedelta(seconds=300)
    assert goose.gateway_models.stale_until == observed + timedelta(seconds=1800)
    assert goose.model_catalog == goose.gateway_models


def test_gateway_catalog_marks_only_expired_registrations_unavailable() -> None:
    from ge_api.services.agents import _platform_gateway_catalog
    from ge_core.ports.model_gateway import CatalogModel, CatalogUnavailableReason

    catalog = _platform_gateway_catalog(
        None,
        (
            CatalogModel(
                provider_model_id="cheaperinference/retired-model",
                harbor_model_name="openai/cheaperinference/retired-model",
                display_name="Retired model",
                availability_reason=CatalogUnavailableReason.CACHE_EXPIRED,
            ),
        ),
    )

    assert catalog is not None
    assert catalog.freshness == "unavailable"
    assert catalog.reason == "cache_expired"
    assert catalog.models is not None
    assert catalog.models[0].available is False


def _listed_catalog(provider: CredentialProvider, count: int):
    """A fresh listing of *count* models, sorted by id as the roster expects."""
    from ge_core.ports.model_gateway import CatalogFreshness, CatalogModel, ModelCatalog

    return ModelCatalog(
        provider=provider,
        credential_id=None,
        endpoint="https://provider.test/models",
        freshness=CatalogFreshness.FRESH,
        models=tuple(
            CatalogModel(
                provider_model_id=f"{provider.value}/model-{index:03}",
                harbor_model_name=f"{provider.value}/model-{index:03}",
                display_name=f"Model {index}",
            )
            for index in range(count)
        ),
        observed_at=datetime(2026, 10, 31, tzinfo=UTC),
        fresh_until=None,
        stale_until=None,
    )


def test_a_catalog_with_no_search_route_is_embedded_whole() -> None:
    """Only OpenRouter can reach past a page, so no other list loses rows to one."""
    from ge_api.services.agents import _live_catalog

    catalog = _listed_catalog(CredentialProvider.CHEAPERINFERENCE, 332)
    read = _live_catalog(catalog, list(catalog.models))

    assert len(read.choices) == len(read.models or []) == read.provider_total == 332
    assert read.truncated is False


def test_openrouter_keeps_its_searchable_page() -> None:
    """Search reaches OpenRouter's rows past the page, so its list stays bounded."""
    from ge_api.services.agents import _live_catalog

    catalog = _listed_catalog(CredentialProvider.OPENROUTER, 452)
    read = _live_catalog(catalog, list(catalog.models))

    assert len(read.choices) == len(read.models or []) == 200
    assert read.provider_total == 452
    assert read.truncated is True


def test_gateway_page_holds_every_registration_and_openrouters_own_page() -> None:
    """The picker lists sources from embedded rows, so registrations never crowd
    OpenRouter out: a source with no embedded row would vanish from it."""
    from ge_api.services.agents import _platform_gateway_catalog

    registered = _listed_catalog(CredentialProvider.CHEAPERINFERENCE, 332).models
    openrouter = _listed_catalog(CredentialProvider.OPENROUTER, 452)

    catalog = _platform_gateway_catalog(openrouter, registered)

    assert catalog is not None
    assert [model.provider_model_id for model in catalog.models or []] == [
        model.provider_model_id for model in (*registered, *openrouter.models[:200])
    ]
    assert len(catalog.choices) == 532
    assert catalog.provider_total == 784
    assert catalog.truncated is True


async def test_retained_gateway_transport_ignores_stale_byo_catalog(
    client: httpx.AsyncClient,
    api_app,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    from ge_api.deps import get_harness_registry
    from ge_core.ports.model_gateway import CatalogFreshness, CatalogModel, ModelCatalog

    canary = "openrouter/inclusionai/ling-3.0-flash-fin:free"
    observed = datetime.now(UTC)

    async def retained_registry() -> HarnessRegistryView:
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
                        "gateway_smoke_model": canary,
                    }
                ],
            }
        )

    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "openrouter_key",
            "secret": "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2m",
        },
        headers=as_user(users["contributor"]),
    )
    assert created.status_code == 201, created.text
    stale_catalog = ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=UUID(created.json()["credential_id"]),
        endpoint="https://openrouter.example/api/v1",
        freshness=CatalogFreshness.STALE,
        models=(
            CatalogModel(
                provider_model_id="openai/stale-model",
                harbor_model_name="openrouter/openai/stale-model",
                display_name="Stale model",
            ),
        ),
        observed_at=observed,
        fresh_until=observed,
        stale_until=observed + timedelta(seconds=300),
        provider_total=1,
    )
    api_app.dependency_overrides[get_harness_registry] = retained_registry
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=object(),
        model_gateway=_RosterGateway(stale_catalog),
    )

    response = await client.get(
        "/agents?limit=200", headers=as_user(users["contributor"])
    )

    assert response.status_code == 200, response.text
    goose = next(row for row in response.json()["items"] if row["name"] == "goose")
    assert goose["state"] == "available"
    assert goose["gateway_models"] == {
        "state": "gateway_proven",
        "choices": ["inclusionai/ling-3.0-flash-fin:free"],
    }
    assert goose["model_catalog"] == goose["gateway_models"]


async def test_claude_gateway_proof_preserves_oauth_as_an_alternative(
    client: httpx.AsyncClient,
    api_app,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    from ge_api.deps import get_harness_registry
    from ge_api.testing import seed_cli_listing

    model = "openrouter/inclusionai/ling-3.0-flash-fin:free"
    observed = datetime(2026, 9, 1, 20, tzinfo=UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)

    async def retained_registry() -> HarnessRegistryView:
        return HarnessRegistryView.from_snapshot(
            {
                "freshness": "fresh",
                "generated_at": observed.isoformat(),
                "harnesses": [
                    {
                        "name": "claude-code",
                        "classification": "subscription-cli",
                        "routing_mechanism": "external_cli",
                        "accepted_providers": ["anthropic"],
                        "model_name_separator": "/",
                        "credential_channel": "model_connection",
                        "source_sha256": "b" * 64,
                        "gateway_protocol": "anthropic_compatible",
                        "gateway_smoke_proven": True,
                        "gateway_smoke_model": model,
                    }
                ],
            }
        )

    api_app.dependency_overrides[get_harness_registry] = retained_registry
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=object(),
    )

    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "oauth_subscription",
            "label": "claude_subscription",
            "secret": "oauth-claude-subscription-token",
        },
        headers=as_user(users["contributor"]),
    )
    assert created.status_code == 201, created.text
    credential_id = created.json()["credential_id"]
    await seed_cli_listing(
        session,
        credential_id,
        harness="claude-code",
        version="*",
        slugs=["sonnet", "fable", "fable[1m]"],
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    claude = next(
        row for row in response.json()["items"] if row["name"] == "claude-code"
    )
    assert claude["state"] == "available"
    assert claude["credential_provider"] == "anthropic"
    assert claude["credential_kinds"] == ["oauth_subscription", "api_key"]
    assert claude["satisfying_credential_id"] == credential_id
    assert claude["satisfying_credential_source"] == "byo_oauth"
    assert claude["model_catalog"]["state"] == "credential_derived"
    assert "anthropic/fable[1m]" in claude["model_catalog"]["choices"]
    assert model.removeprefix("openrouter/") not in claude["model_catalog"]["choices"]
    assert claude["routing"]["gateway_smoke_model"] == model


async def test_roster_never_returns_credential_material(
    client: httpx.AsyncClient, users: dict[str, str], monkeypatch
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    secret = "sk-ant-api03-" + "Zq7Wm2p" * 8
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "anthropic_key",
            "secret": secret,
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text

    response = await client.get("/agents", headers=headers)

    assert response.status_code == 200, response.text
    _assert_private_roster(response)
    assert secret not in response.text
    assert secret[:20] not in response.text
    assert "secret_ref" not in response.text
    assert "fingerprint" not in response.text
    assert "hint" not in response.text
    assert json.dumps(created.json()["credential_id"]) in response.text


async def test_revoked_openrouter_credential_clears_satisfying_identity(
    monkeypatch,
) -> None:
    from ge_api.services import agents as agents_service
    from ge_core.models.agent_roster import AgentAvailability, ModelCatalogState
    from ge_core.models.market import CredentialSource
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
        ModelPrice,
    )

    observed = datetime(2026, 8, 23, 17, tzinfo=UTC)
    price = ModelPrice(
        input_usd_per_token=Decimal("0"),
        output_usd_per_token=Decimal("0"),
        observed_at=observed,
    )
    catalog = ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=UUID("11111111-1111-1111-1111-111111111111"),
        endpoint="https://openrouter.example/api/v1",
        freshness=CatalogFreshness.FRESH,
        models=(
            CatalogModel(
                provider_model_id="openai/gpt-4.1",
                harbor_model_name="openrouter/openai/gpt-4.1",
                display_name="GPT 4.1",
                context_length=1048576,
                input_modalities=("text",),
                output_modalities=("text",),
                supported_parameters=("tools",),
                price=price,
            ),
        ),
        observed_at=observed,
        fresh_until=observed + timedelta(seconds=300),
        stale_until=observed + timedelta(seconds=1800),
        provider_total=1,
    )
    credential = SimpleNamespace(
        credential_id=UUID("11111111-1111-1111-1111-111111111111"),
        label="fake",
        user_id="contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        secret_ref="opaque-ref",
        revoked=False,
        expires_at=None,
        revoked_at=None,
        is_default=False,
        last_used_at=None,
        created_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    definition = SimpleNamespace(
        name="aider",
        error=None,
        credential_provider=CredentialProvider.OPENROUTER,
        credential_kinds=(CredentialKind.API_KEY,),
        model_catalog_state=ModelCatalogState.CREDENTIAL_DERIVED,
        discovery_fallback=False,
        model_connection=object(),
    )

    class FakeSession:
        async def refresh(self, ref) -> None:
            ref.revoked = True

    class FakeGateway:
        def __init__(self, catalog) -> None:
            self.catalog = catalog
            self.calls = []

        async def list_models(self, credential_ref, freshness):
            self.calls.append((credential_ref, freshness))
            return self.catalog

    def fake_credential_health(ref):
        return (
            CredentialHealth.REVOKED
            if getattr(ref, "revoked", False)
            else CredentialHealth.VALID
        )

    def fake_resolves(definition, harbor_model_name: str) -> bool:
        return harbor_model_name in {
            "openrouter/__ge_catalog_probe__",
            "openrouter/openai/gpt-4.1",
        }

    async def fake_list_credentials(session, user_id):
        return [credential]

    monkeypatch.setattr(agents_service, "list_credentials", fake_list_credentials)
    monkeypatch.setattr(agents_service, "credential_health", fake_credential_health)
    # The revocation re-check moved into the shared catalog seam (138.A); the
    # fake health must rule there too or the two layers see different worlds.
    monkeypatch.setattr(catalogs_service, "credential_health", fake_credential_health)
    monkeypatch.setattr(
        agents_service,
        "credential_source_for",
        lambda kind: CredentialSource.BYO_API_KEY,
    )
    monkeypatch.setattr(
        agents_service, "native_agent_definitions", lambda: [definition]
    )
    monkeypatch.setattr(agents_service, "resolves_openrouter_model", fake_resolves)
    monkeypatch.setattr(agents_service, "routes_openrouter_model", fake_resolves)

    rows = await agents_service.list_agent_roster(
        FakeSession(),
        user_id="contributor",
        catalogs=build_model_catalog_service(FakeGateway(catalog)),
        model_catalogs=(),
    )

    row = next(item for item in rows if item.name == "aider")
    assert row.state is AgentAvailability.UNAVAILABLE
    assert row.satisfying_credential_id is None
    assert row.satisfying_credential_source is None
    # 193: the public list stays visible; only the launch identity is gone.
    assert row.model_catalog.freshness is CatalogFreshness.FRESH
    assert row.model_catalog.reason is None
    assert [m.provider_model_id for m in row.model_catalog.models] == ["openai/gpt-4.1"]
    assert row.reason == (
        "OpenRouter credential revoked during discovery; "
        "register a usable key to launch."
    )


async def test_openrouter_no_compatible_models_keeps_identity_unset(
    monkeypatch,
) -> None:
    from ge_api.services import agents as agents_service
    from ge_core.models.agent_roster import AgentAvailability, ModelCatalogState
    from ge_core.models.market import CredentialSource
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
        ModelPrice,
    )

    observed = datetime(2026, 8, 23, 17, tzinfo=UTC)
    price = ModelPrice(
        input_usd_per_token=Decimal("0"),
        output_usd_per_token=Decimal("0"),
        observed_at=observed,
    )
    catalog = ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=UUID("22222222-2222-2222-2222-222222222222"),
        endpoint="https://openrouter.example/api/v1",
        freshness=CatalogFreshness.FRESH,
        models=(
            CatalogModel(
                provider_model_id="openai/gpt-4.1",
                harbor_model_name="openrouter/openai/gpt-4.1",
                display_name="GPT 4.1",
                context_length=1048576,
                input_modalities=("text",),
                output_modalities=("text",),
                supported_parameters=("tools",),
                price=price,
            ),
        ),
        observed_at=observed,
        fresh_until=observed + timedelta(seconds=300),
        stale_until=observed + timedelta(seconds=1800),
        provider_total=1,
    )
    credential = SimpleNamespace(
        credential_id=UUID("22222222-2222-2222-2222-222222222222"),
        label="fake",
        user_id="contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        secret_ref="opaque-ref",
        revoked=False,
        expires_at=None,
        revoked_at=None,
        is_default=False,
        last_used_at=None,
        created_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    definition = SimpleNamespace(
        name="aider",
        error=None,
        credential_provider=CredentialProvider.OPENROUTER,
        credential_kinds=(CredentialKind.API_KEY,),
        model_catalog_state=ModelCatalogState.CREDENTIAL_DERIVED,
        discovery_fallback=False,
        model_connection=object(),
    )

    class FakeSession:
        async def refresh(self, ref) -> None:
            return None

    class FakeGateway:
        def __init__(self, catalog) -> None:
            self.catalog = catalog
            self.calls = []

        async def list_models(self, credential_ref, freshness):
            self.calls.append((credential_ref, freshness))
            return self.catalog

    def fake_credential_health(ref):
        return CredentialHealth.VALID

    def fake_resolves(definition, harbor_model_name: str) -> bool:
        return harbor_model_name == "openrouter/__ge_catalog_probe__"

    async def fake_list_credentials(session, user_id):
        return [credential]

    monkeypatch.setattr(agents_service, "list_credentials", fake_list_credentials)
    monkeypatch.setattr(agents_service, "credential_health", fake_credential_health)
    # The revocation re-check moved into the shared catalog seam (138.A); the
    # fake health must rule there too or the two layers see different worlds.
    monkeypatch.setattr(catalogs_service, "credential_health", fake_credential_health)
    monkeypatch.setattr(
        agents_service,
        "credential_source_for",
        lambda kind: CredentialSource.BYO_API_KEY,
    )
    monkeypatch.setattr(
        agents_service, "native_agent_definitions", lambda: [definition]
    )
    monkeypatch.setattr(agents_service, "resolves_openrouter_model", fake_resolves)
    monkeypatch.setattr(agents_service, "routes_openrouter_model", fake_resolves)

    rows = await agents_service.list_agent_roster(
        FakeSession(),
        user_id="contributor",
        catalogs=build_model_catalog_service(FakeGateway(catalog)),
        model_catalogs=(),
    )

    row = next(item for item in rows if item.name == "aider")
    assert row.state is AgentAvailability.UNAVAILABLE
    assert row.satisfying_credential_id is None
    assert row.satisfying_credential_source is None
    assert row.model_catalog.freshness is CatalogFreshness.FRESH
    assert row.model_catalog.choices == []
    assert row.reason == (
        "No model in the served OpenRouter snapshot routes through this pinned "
        "Harbor declaration."
    )


async def test_roster_bounds_a_large_catalog_to_the_documented_page(
    monkeypatch,
) -> None:
    """Ticket 169 review: embedding the full low-thousands-row catalog into
    every compatible row bloated `/agents`; the page is now bounded."""
    from ge_api.services import agents as agents_service
    from ge_core.models.agent_roster import ModelCatalogState
    from ge_core.models.market import CredentialSource
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
    )

    observed = datetime(2026, 8, 23, 17, tzinfo=UTC)
    models = tuple(
        CatalogModel(
            provider_model_id=f"vendor/model-{i:04d}",
            harbor_model_name=f"openrouter/vendor/model-{i:04d}",
            display_name=f"vendor/model-{i:04d}",
        )
        for i in range(600)
    )
    catalog = ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=UUID("33333333-3333-3333-3333-333333333333"),
        endpoint="https://openrouter.example/api/v1",
        freshness=CatalogFreshness.FRESH,
        models=models,
        observed_at=observed,
        fresh_until=observed + timedelta(seconds=300),
        stale_until=observed + timedelta(seconds=1800),
        provider_total=len(models),
    )
    credential = SimpleNamespace(
        credential_id=UUID("33333333-3333-3333-3333-333333333333"),
        label="fake",
        user_id="contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        secret_ref="opaque-ref",
        revoked=False,
        expires_at=None,
        revoked_at=None,
        is_default=False,
        last_used_at=None,
        created_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    definition = SimpleNamespace(
        name="aider",
        error=None,
        credential_provider=CredentialProvider.OPENROUTER,
        credential_kinds=(CredentialKind.API_KEY,),
        model_catalog_state=ModelCatalogState.CREDENTIAL_DERIVED,
        discovery_fallback=False,
        model_connection=object(),
    )

    class FakeSession:
        async def refresh(self, ref) -> None:
            return None

    class FakeGateway:
        def __init__(self, catalog) -> None:
            self.catalog = catalog

        async def list_models(self, credential_ref, freshness):
            return self.catalog

    def fake_credential_health(ref):
        return CredentialHealth.VALID

    def fake_routes(definition, harbor_model_name: str) -> bool:
        return True

    async def fake_list_credentials(session, user_id):
        return [credential]

    monkeypatch.setattr(agents_service, "list_credentials", fake_list_credentials)
    monkeypatch.setattr(agents_service, "credential_health", fake_credential_health)
    monkeypatch.setattr(catalogs_service, "credential_health", fake_credential_health)
    monkeypatch.setattr(
        agents_service,
        "credential_source_for",
        lambda kind: CredentialSource.BYO_API_KEY,
    )
    monkeypatch.setattr(
        agents_service, "native_agent_definitions", lambda: [definition]
    )
    monkeypatch.setattr(agents_service, "resolves_openrouter_model", fake_routes)
    monkeypatch.setattr(agents_service, "routes_openrouter_model", fake_routes)

    rows = await agents_service.list_agent_roster(
        FakeSession(),
        user_id="contributor",
        catalogs=build_model_catalog_service(FakeGateway(catalog)),
        model_catalogs=(),
    )

    row = next(item for item in rows if item.name == "aider")
    assert row.model_catalog.provider_total == 600
    assert row.model_catalog.truncated is True
    assert len(row.model_catalog.choices) == 200
    assert len(row.model_catalog.models) == 200
    assert row.model_catalog.choices[0] == "openrouter/vendor/model-0000"
    assert "openrouter/vendor/model-0599" not in row.model_catalog.choices


def test_adapter_uses_every_factory_entry_and_retains_import_failures(
    monkeypatch,
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from harbor.agents.factory import AgentFactory

    from ge_api.adapters.harbor_roster import load_native_agent_definitions

    original = AgentFactory.get_agent_class.__func__

    def one_broken(cls, name):
        if name.value == "codex":
            raise ImportError("synthetic missing optional module")
        return original(cls, name)

    monkeypatch.setattr(AgentFactory, "get_agent_class", classmethod(one_broken))

    definitions = load_native_agent_definitions()

    assert {item.name for item in definitions} == {
        name.value for name in AgentFactory._AGENT_MAP
    } | {binding.name for binding in CUSTOM_AGENT_BINDINGS}
    codex = next(item for item in definitions if item.name == "codex")
    assert codex.error is not None
    assert "ImportError" in codex.error
    assert "synthetic missing optional module" not in codex.error


def test_provider_lookup_is_derived_from_the_same_cached_roster(monkeypatch) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from ge_api.adapters.harbor_roster import provider_for_agent
    from ge_core.models.credential import CredentialProvider

    assert provider_for_agent("claude-code") is CredentialProvider.ANTHROPIC
    assert provider_for_agent("codex") is CredentialProvider.OPENAI
    assert provider_for_agent("qwen-coder") is CredentialProvider.OPENAI
    assert provider_for_agent("archipelago-loop") is CredentialProvider.OPENROUTER
    assert provider_for_agent("aider") is None
    assert provider_for_agent("not-a-harbor-agent") is None


async def test_direct_agent_accepts_its_explicit_openrouter_credential(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    credential_id = await _register(
        client,
        users,
        provider="openrouter",
        kind="api_key",
        label="direct_agent_openrouter_key",
        secret="sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2m",
    )

    selected = await select_credentials_for_job(
        session,
        user_id=users["contributor"],
        agents=["archipelago-loop"],
        agent_credential_id=credential_id,
    )

    assert str(selected[CredentialRole.AGENT].credential_id) == credential_id


def test_all_harbor_imports_absent_use_the_exact_pinned_fallback(
    monkeypatch,
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from ge_api.adapters.harbor_roster import load_native_agent_definitions
    from ge_core.models.agent_roster import HARBOR_PINNED_NATIVE_AGENT_NAMES

    confirmed = load_native_agent_definitions()
    original_import = builtins.__import__

    def fail_factory(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "harbor" or name.startswith("harbor."):
            raise ImportError("all Harbor imports are absent with unsafe detail")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fail_factory)

    definitions = load_native_agent_definitions()

    assert tuple(item.name for item in definitions) == (
        *HARBOR_PINNED_NATIVE_AGENT_NAMES,
        *(binding.name for binding in CUSTOM_AGENT_BINDINGS),
    )
    assert [
        (item.name, item.credential_provider, item.credential_kinds)
        for item in definitions
    ] == [
        (item.name, item.credential_provider, item.credential_kinds)
        for item in confirmed
    ]
    assert all("unsafe detail" not in (item.error or "") for item in definitions)
    by_name = {item.name: item for item in definitions}
    assert by_name["codex"].credential_provider is CredentialProvider.OPENAI
    assert by_name["claude-code"].credential_provider is CredentialProvider.ANTHROPIC
    assert by_name["aider"].credential_provider is None


def test_transient_degraded_discovery_retries_only_after_the_bounded_interval(
    monkeypatch,
) -> None:
    import ge_api.adapters.harbor_roster as adapter
    from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition

    degraded = (
        NativeAgentDefinition(
            name="codex",
            credential_provider=None,
            credential_kinds=(),
            model_catalog_state=ModelCatalogState.UNKNOWN,
            error="ImportError while loading the pinned Harbor agent class",
        ),
    )
    healthy = (
        NativeAgentDefinition(
            name="codex",
            credential_provider=CredentialProvider.OPENAI,
            credential_kinds=(
                CredentialKind.OAUTH_SUBSCRIPTION,
                CredentialKind.API_KEY,
            ),
            model_catalog_state=ModelCatalogState.RUNTIME_DEFAULT,
        ),
    )
    results = iter((degraded, healthy))
    loads = 0
    now = 100.0

    def load():
        nonlocal loads
        loads += 1
        return next(results)

    monkeypatch.setattr(adapter, "load_native_agent_definitions", load)
    retry_seconds = 30.0
    monkeypatch.setattr(adapter, "_monotonic", lambda: now)
    adapter.clear_native_agent_cache()
    try:
        assert adapter.native_agent_definitions() == degraded
        assert adapter.native_agent_definitions() == degraded
        assert loads == 1

        now += retry_seconds - 0.01
        assert adapter.native_agent_definitions() == degraded
        assert loads == 1

        now += 0.01
        assert adapter.native_agent_definitions() == healthy
        assert adapter.native_agent_definitions() == healthy
        assert loads == 2

        now += retry_seconds * 10
        assert adapter.native_agent_definitions() == healthy
        assert loads == 2
    finally:
        adapter.clear_native_agent_cache()


def test_clear_native_agent_cache_forces_an_immediate_degraded_retry(
    monkeypatch,
) -> None:
    import ge_api.adapters.harbor_roster as adapter
    from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition

    degraded = (
        NativeAgentDefinition(
            name="codex",
            credential_provider=None,
            credential_kinds=(),
            model_catalog_state=ModelCatalogState.UNKNOWN,
            error="ImportError while loading the pinned Harbor agent class",
        ),
    )
    healthy = (
        NativeAgentDefinition(
            name="codex",
            credential_provider=CredentialProvider.OPENAI,
            credential_kinds=(CredentialKind.API_KEY,),
            model_catalog_state=ModelCatalogState.RUNTIME_DEFAULT,
        ),
    )
    results = iter((degraded, healthy))
    monkeypatch.setattr(adapter, "load_native_agent_definitions", lambda: next(results))
    monkeypatch.setattr(adapter, "_monotonic", lambda: 100.0)
    adapter.clear_native_agent_cache()
    try:
        assert adapter.native_agent_definitions() == degraded
        adapter.clear_native_agent_cache()
        assert adapter.native_agent_definitions() == healthy
    finally:
        adapter.clear_native_agent_cache()


def test_api_app_creation_does_not_import_harbor(monkeypatch) -> None:
    """The API-only process remains startable before any roster request."""
    from ge_api.main import create_app

    original_import = builtins.__import__
    attempted: list[str] = []

    def record_harbor(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "harbor" or name.startswith("harbor."):
            attempted.append(name)
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", record_harbor)

    app = create_app()

    assert app.title
    assert attempted == []


def test_roster_import_is_local_only_without_overwriting_process_configuration(
    monkeypatch,
) -> None:
    from ge_api.adapters.harbor_roster import load_native_agent_definitions

    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "false")
    original_import = builtins.__import__
    observed: list[str | None] = []

    def observe_factory(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "harbor.agents.factory":
            import os

            observed.append(os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP"))
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", observe_factory)

    assert load_native_agent_definitions()

    assert observed == ["true"]
    import os

    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "false"


async def test_factory_import_failure_returns_the_pinned_api_roster(
    client: httpx.AsyncClient, users: dict[str, str], monkeypatch
) -> None:
    from ge_api.adapters.harbor_roster import clear_native_agent_cache
    from ge_core.models.agent_roster import HARBOR_PINNED_NATIVE_AGENT_NAMES

    original_import = builtins.__import__
    attempted_factory_imports = 0
    secret = "sk-proj-" + "Unsafe9x" * 7

    def fail_factory(name, globals=None, locals=None, fromlist=(), level=0):
        nonlocal attempted_factory_imports
        if name == "harbor" or name.startswith("harbor."):
            if name == "harbor.agents.factory":
                attempted_factory_imports += 1
            raise ImportError(f"must not reach the response: {secret}")
        return original_import(name, globals, locals, fromlist, level)

    clear_native_agent_cache()
    monkeypatch.setattr(builtins, "__import__", fail_factory)
    try:
        responses = [
            await client.get("/agents?limit=100", headers=as_user(users["contributor"]))
            for _ in range(2)
        ]
    finally:
        clear_native_agent_cache()

    assert attempted_factory_imports == 1
    assert all(response.status_code == 200 for response in responses)
    assert [entry["name"] for entry in responses[0].json()["items"]] == [
        *HARBOR_PINNED_NATIVE_AGENT_NAMES,
        *(binding.name for binding in CUSTOM_AGENT_BINDINGS),
    ]
    by_name = {entry["name"]: entry for entry in responses[0].json()["items"]}
    assert by_name["nop"]["state"] == "available"
    assert by_name["codex"]["state"] == "unavailable"
    assert all(secret not in response.text for response in responses)


async def _register(
    client: httpx.AsyncClient,
    users: dict[str, str],
    *,
    provider: str,
    kind: str,
    label: str,
    secret: str,
) -> str:
    response = await client.post(
        "/settings/credentials",
        json={
            "provider": provider,
            "kind": kind,
            "label": label,
            "secret": secret,
        },
        headers=as_user(users["contributor"]),
    )
    assert response.status_code == 201, response.text
    return response.json()["credential_id"]


async def test_roster_page_is_bounded_and_reports_the_unpaged_total(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    from ge_core.models.agent_roster import HARBOR_PINNED_NATIVE_AGENT_NAMES

    response = await client.get(
        "/agents?limit=2&offset=1", headers=as_user(users["contributor"])
    )

    assert response.status_code == 200, response.text
    page = response.json()
    assert len(page["items"]) == 2
    # Against the pinned fallback rather than a literal, which also asserts the
    # invariant that made this line wrong once: live discovery and the offline
    # fallback have to name the same roster. A Harbor bump that adds an agent
    # moves both, and a bump that moves only one is the bug worth catching.
    assert page["total"] == len(HARBOR_PINNED_NATIVE_AGENT_NAMES) + len(
        CUSTOM_AGENT_BINDINGS
    )
    assert page["limit"] == 2
    assert page["offset"] == 1
    assert [item["name"] for item in page["items"]] == ["nop", "acp"]

    oversized = await client.get(
        "/agents?limit=999", headers=as_user(users["contributor"])
    )
    assert oversized.status_code == 200, oversized.text
    # The clamp is the configured cap, not a literal: the route reads
    # `settings.max_page_size`, and pinning its then-value (200) made this
    # test fail when the cap moved to 500 for the task tree work.
    from ge_api.settings import get_api_settings

    assert oversized.json()["limit"] == get_api_settings().max_page_size


def test_agents_openapi_contract_is_a_page() -> None:
    from ge_api.main import create_app

    operation = create_app().openapi()["paths"]["/agents"]["get"]
    schema_ref = operation["responses"]["200"]["content"]["application/json"]["schema"][
        "$ref"
    ]

    # A Page[AgentRosterRead] plus `shared_models` (PR 236).
    assert schema_ref.endswith("/AgentRosterPage")
    assert {
        parameter["name"]
        for parameter in operation["parameters"]
        if parameter["in"] == "query"
    } == {
        "limit",
        "offset",
        "compact_models",
        # The picker's lazy reads: verdicts first, one agent's models on pick.
        "agent",
        "defer_models",
        # Plan U7: the picked CLI version that one agent's stored lists read at.
        "version",
        # Settings › Plugins: each harness judged as a plugin run is, not a trial.
        "plugin_picks",
        # Issue 1784: the choices whose model lists a read loads beside the preferred.
        "credential",
    }


async def test_oauth_licensing_is_agent_specific_not_provider_wide(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    credential_id = await _register(
        client,
        users,
        provider="openai",
        kind="oauth_subscription",
        label="codex_subscription",
        secret=json.dumps(
            {
                "tokens": {
                    "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                    "refresh_token": "rt_" + "Ab4xYz9" * 6,
                }
            }
        ),
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    by_name = {entry["name"]: entry for entry in response.json()["items"]}
    assert by_name["codex"]["state"] == "available"
    assert by_name["codex"]["satisfying_credential_id"] == credential_id
    assert by_name["codex"]["satisfying_credential_source"] == "byo_oauth"
    assert by_name["qwen-coder"]["state"] == "unavailable"
    assert by_name["qwen-coder"]["credential_kinds"] == ["api_key"]


async def test_unique_satisfying_credential_scopes_public_model_choices(
    api_app,
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
) -> None:
    """The public selector must never advertise another credential's models."""
    from ge_api.deps import get_api_config
    from ge_api.settings import ApiSettings
    from ge_api.testing import seed_cli_listing

    api_app.dependency_overrides[get_api_config] = lambda: ApiSettings(
        credential_model_catalogs=[
            {
                "provider": "openai",
                "kind": "oauth_subscription",
                "choices": ["openai/gpt-5.4-mini", "openai/gpt-5.4"],
            },
            {
                "provider": "openai",
                "kind": "api_key",
                "choices": ["openai/api-key-only-canary"],
            },
            {
                "provider": "anthropic",
                "kind": "oauth_subscription",
                "choices": ["anthropic/claude-sonnet-4-6"],
            },
        ]
    )
    credential_id = await _register(
        client,
        users,
        provider="openai",
        kind="oauth_subscription",
        label="codex_subscription",
        secret=json.dumps(
            {
                "tokens": {
                    "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                    "refresh_token": "rt_" + "Dq7Lm2v" * 6,
                }
            }
        ),
    )
    await seed_cli_listing(
        session,
        credential_id,
        harness="codex",
        version="0.159.3",
        slugs=["gpt-5.4-mini", "gpt-5.4"],
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    by_name = {entry["name"]: entry for entry in response.json()["items"]}
    assert by_name["codex"]["satisfying_credential_id"] == credential_id
    # The sign-in's own stored list, not the settings list (138.A); the settings
    # rows above scope OTHER paths and must not leak into codex.
    assert by_name["codex"]["model_catalog"]["state"] == "credential_derived"
    assert by_name["codex"]["model_catalog"]["choices"] == [
        "openai/gpt-5.4-mini",
        "openai/gpt-5.4",
    ]
    assert by_name["claude-code"]["satisfying_credential_id"] is None
    assert by_name["claude-code"]["model_catalog"]["choices"] == []


async def test_default_catalog_makes_unique_codex_credential_launchable(
    api_app,
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
) -> None:
    """A unique codex credential launches with its stored list; a listing the
    main VM recorded as failed shows unavailable-with-reason, never a pretend-list."""
    from ge_api.testing import seed_cli_listing
    from ge_core.ports.model_gateway import CatalogFreshness

    credential_id = await _register(
        client,
        users,
        provider="openai",
        kind="oauth_subscription",
        label="codex_subscription",
        secret=json.dumps(
            {
                "tokens": {
                    "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                    "refresh_token": "rt_" + "E4pLm7q" * 6,
                }
            }
        ),
    )
    await seed_cli_listing(
        session,
        credential_id,
        harness="codex",
        version="0.159.3",
        slugs=["gpt-5.6-sol"],
    )

    live = await client.get("/agents", headers=as_user(users["contributor"]))
    assert live.status_code == 200, live.text
    codex = next(item for item in live.json()["items"] if item["name"] == "codex")
    assert codex["satisfying_credential_id"] == credential_id
    assert codex["model_catalog"]["state"] == "credential_derived"
    assert codex["model_catalog"]["choices"] == ["openai/gpt-5.6-sol"]

    # A refused sign-in reads `credential_unusable`, while its group keeps the list
    # for its other sign-ins.
    await seed_cli_listing(
        session,
        credential_id,
        harness="codex",
        version="0.159.3",
        slugs=[],
        reason="credential_unusable",
    )
    down = await client.get("/agents", headers=as_user(users["contributor"]))
    codex = next(item for item in down.json()["items"] if item["name"] == "codex")
    assert codex["model_catalog"]["choices"] == []
    assert codex["model_catalog"]["freshness"] == CatalogFreshness.UNAVAILABLE.value
    assert codex["model_catalog"]["reason"] == "credential_unusable"


#: The real `agy models` output, measured against the principal's account on
#: 2026-09-22 (ticket 462) -- 14 rows, `slug<TAB>display name`.
_AGY_MODELS_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/agy-models-2026-09-22.tsv"
)


async def test_an_antigravity_token_makes_the_agy_harness_selectable(
    client: httpx.AsyncClient, api_app, session: AsyncSession, users: dict[str, str]
) -> None:
    """The whole point of the agy wiring, asserted end to end at the roster.

    `antigravity-cli` declares no `MODEL_CONNECTION`, so discovery reads no
    provider off it and the harness was permanently unselectable. It is
    annotated instead -- with Antigravity's own provider, because the token is
    not a Google API credential -- and offered only under the one credential
    kind `agy` actually has a path for.
    """
    from ge_api.testing import seed_cli_listing

    credential_id = await _register(
        client,
        users,
        provider="antigravity",
        kind="oauth_subscription",
        label="antigravity_subscription",
        secret="ya29." + "Xk3Pq7w" * 9,
    )
    # Against the measured fixture, not a restated list. The first version of
    # this assertion carried two invented slugs and passed, while a live trial
    # died on `invalid model selection`; 462 replaced the frozen list this
    # test read with a live catalog, so the fixture is what stands in for it.
    fixture_rows = [
        (row[0], row[1])
        for row in (
            line.split("\t")
            for line in _AGY_MODELS_FIXTURE.read_text().splitlines()
            if line.strip()
        )
    ]
    # The list the main VM recorded for this sign-in, never a login on the host.
    await seed_cli_listing(
        session,
        credential_id,
        harness="antigravity-cli",
        version="1.2.14",
        slugs=[slug for slug, _ in fixture_rows],
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    by_name = {entry["name"]: entry for entry in response.json()["items"]}
    agy = by_name["antigravity-cli"]
    assert agy["state"] == "available"
    assert agy["satisfying_credential_id"] == credential_id
    configured = [f"antigravity/{slug}" for slug, _ in fixture_rows]
    assert agy["model_catalog"]["state"] == "credential_derived"
    assert agy["model_catalog"]["choices"] == configured
    # The whole point of ticket 462: 3.8 is now offered, and the retired 3.5
    # tier this roster used to serve from the frozen list is gone.
    assert "antigravity/gemini-3.8-flash-high" in configured
    assert "antigravity/gemini-3.5-flash-high" not in configured
    assert all(choice.startswith("antigravity/") for choice in configured)
    # An Antigravity token drives `agy` and nothing else -- it must not make
    # Google's or anybody else's harness look launchable.
    assert by_name["gemini-cli"]["state"] == "unavailable"
    assert by_name["codex"]["state"] == "unavailable"
    assert by_name["claude-code"]["state"] == "unavailable"


async def test_agy_is_never_offered_under_an_api_key(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """`agy` has no API-key path at all, so one must not satisfy the harness.

    Offering it would put a credential in the picker that `env_for` refuses at
    launch -- a run that dies after the user chose it, rather than a choice
    that was never there.
    """
    from ge_api.adapters.harbor_roster import credential_requirement_for_agent
    from ge_core.models.credential import CredentialKind, CredentialProvider

    requirement = credential_requirement_for_agent("antigravity-cli")

    assert requirement == (
        CredentialProvider.ANTIGRAVITY,
        frozenset({CredentialKind.OAUTH_SUBSCRIPTION}),
    )


#: The chat proxy's real model list for a Grok subscription, recorded 2026-10-19.
_GROK_MODELS_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/grok-proxy-models-2026-10-19.json"
)


#: The four models `muse`'s picker shows, as the sweep stores them from the recorded
#: `/muse-code/models` body (2026-11-28).
_MUSE_LISTED = [
    ("muse-ember-1.0", ["minimal", "low", "medium", "high", "xhigh"], "high"),
    ("muse-wonder-1.0", ["minimal", "low", "medium", "high", "xhigh"], "high"),
    ("muse-spark-1.3", ["minimal", "low", "medium", "high", "xhigh"], "high"),
    ("muse-spark-1.2", ["minimal", "low", "medium", "high", "xhigh"], "high"),
]


@pytest.mark.parametrize(
    ("kind", "secret"),
    [
        ("api_key", "meta_" + "Ab3" * 12),
        (
            "oauth_subscription",
            '{"providers":{"meta":{"mechanism":"oauth",'
            '"access_token":"fake-sign-in-token","api_key":"fake-listing-key",'
            '"expires_at":4102444800}}}',
        ),
    ],
    ids=["key", "sign_in"],
)
async def test_a_meta_credential_offers_the_muse_models_it_listed(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    kind: str,
    secret: str,
) -> None:
    """A Meta key or `muse login` sign-in makes muse-code available with the models
    its stored list holds, under `meta/`, as every other listed harness does."""
    from ge_api.testing import seed_cli_listing

    credential_id = await _register(
        client, users, provider="meta", kind=kind, label="muse_cred", secret=secret
    )
    await seed_cli_listing(
        session, credential_id, harness="muse-code", version="*", slugs=_MUSE_LISTED
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    muse = next(e for e in response.json()["items"] if e["name"] == "muse-code")
    assert muse["state"] == "available"
    assert muse["satisfying_credential_id"] == credential_id
    assert muse["model_catalog"]["choices"] == [
        f"meta/{slug}" for slug, _, _ in _MUSE_LISTED
    ]
    assert "prefix" not in muse["model_catalog"]


async def test_a_meta_sign_in_with_no_stored_list_offers_no_muse_model(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """A sign-in makes muse-code available, but until the sweep lists it the catalog
    reads `listing` with no model to pick, as grok's does."""
    from ge_api.adapters import harbor_roster

    by_name = {d.name: d for d in harbor_roster.load_native_agent_definitions()}
    assert by_name["muse-code"].credential_kinds == (
        CredentialKind.OAUTH_SUBSCRIPTION,
        CredentialKind.API_KEY,
    )
    await _register(
        client,
        users,
        provider="meta",
        kind="oauth_subscription",
        label="muse_sign_in",
        secret=(
            '{"providers":{"meta":{"mechanism":"oauth",'
            '"access_token":"fake-sign-in-token","expires_at":4102444800}}}'
        ),
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    muse = next(e for e in response.json()["items"] if e["name"] == "muse-code")
    assert muse["state"] == "available"
    assert muse["model_catalog"]["state"] == "credential_derived"
    assert muse["model_catalog"]["reason"] == "listing"
    assert [c["model_catalog"]["reason"] for c in muse["credential_choices"]] == [
        "listing"
    ]
    assert muse["model_catalog"]["choices"] == []
    assert "prefix" not in muse["model_catalog"]


def test_every_harness_the_runner_hands_a_sign_in_file_offers_a_sign_in() -> None:
    """A harness in AGENT_CREDENTIAL_FILES lists a sign-in in the roster; without it
    the roster offers only a key and the file's credential is never picked."""
    from ge_api.adapters import harbor_roster
    from ge_core.models.credential import AGENT_CREDENTIAL_FILES

    by_name = {d.name: d for d in harbor_roster.load_native_agent_definitions()}
    assert AGENT_CREDENTIAL_FILES
    for row in AGENT_CREDENTIAL_FILES:
        kinds = by_name[row.harness].credential_kinds
        assert CredentialKind.OAUTH_SUBSCRIPTION in kinds, row.harness


@pytest.mark.parametrize(
    ("row_id", "harness", "kinds"),
    [
        ("muse", "muse-code", (CredentialKind.API_KEY,)),
        (
            "grok",
            "grok-build",
            (CredentialKind.OAUTH_SUBSCRIPTION, CredentialKind.API_KEY),
        ),
    ],
)
def test_a_harness_offers_the_kinds_its_provider_row_lists(
    monkeypatch: pytest.MonkeyPatch,
    row_id: str,
    harness: str,
    kinds: tuple[CredentialKind, ...],
) -> None:
    """The roster reads a harness's credential kinds off its provider row, so a row
    that drops or adds a kind changes the roster with no second table to edit."""
    from dataclasses import replace
    from types import MappingProxyType

    from ge_api.adapters import harbor_roster
    from ge_core.models import model_providers

    rows = dict(model_providers.MODEL_PROVIDERS)
    # A row lists only with kinds it launches, so dropping one drops its listing too.
    listed = rows[row_id].catalog_credential_kinds
    rows[row_id] = replace(
        rows[row_id],
        credential_kinds=kinds,
        catalog_credential_kinds=tuple(kind for kind in listed if kind in kinds),
    )
    monkeypatch.setattr(model_providers, "MODEL_PROVIDERS", MappingProxyType(rows))

    provider = rows[row_id].credential_provider
    assert harbor_roster._credential_kinds(harness, provider) == kinds


async def test_a_grok_session_makes_grok_build_selectable_with_its_listed_models(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """An uploaded `grok login` session satisfies grok-build, offers the models the
    proxy listed for it under `xai/`, and makes no other harness launchable."""
    from ge_api.testing import seed_cli_listing

    grok_login = {
        "key": "eyJhbGciOiJSUzI1NiJ9.eyJleHAiOjE3OTAwMDAwMDB9.sig",
        "refresh_token": "rt-" + "x" * 83,
        "expires_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        "oidc_issuer": "https://auth.x.ai",
        "oidc_client_id": "b1a00492-073a-47ea-816f-4c329264a828",
    }
    credential_id = await _register(
        client,
        users,
        provider="xai",
        kind="oauth_subscription",
        label="grok_subscription",
        secret=json.dumps({"https://auth.x.ai::b1a00492": grok_login}),
    )
    listed = json.loads(_GROK_MODELS_FIXTURE.read_text())["data"]
    await seed_cli_listing(
        session,
        credential_id,
        harness="grok-build",
        version="*",
        slugs=[
            (
                item["id"],
                [effort["value"] for effort in item["reasoning_efforts"]],
                item["reasoning_effort"],
            )
            for item in listed
        ],
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    by_name = {entry["name"]: entry for entry in response.json()["items"]}
    grok = by_name["grok-build"]
    assert grok["state"] == "available"
    assert grok["satisfying_credential_id"] == credential_id
    assert grok["model_catalog"]["choices"] == [f"xai/{item['id']}" for item in listed]
    # Each choice names its provider: the launcher offers it even when the
    # agent's primary route is another provider's (OpenRouter for grok-build).
    assert [choice["provider"] for choice in grok["credential_choices"]] == ["xai"]
    assert by_name["codex"]["state"] == "unavailable"
    assert by_name["claude-code"]["state"] == "unavailable"


async def test_the_roster_serves_grok_context_windows_from_the_stored_list(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """The roster carries each grok model's `context_windows` from its stored list."""
    from ge_api.db.tables import UserCredential
    from ge_api.services.user_cli_models import ListingGroup, record_listing
    from ge_core.cli_listing import model_to_json
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.ports.model_gateway import CatalogModel

    grok_login = {
        "key": "eyJhbGciOiJSUzI1NiJ9.eyJleHAiOjE3OTAwMDAwMDB9.sig",
        "refresh_token": "rt-" + "x" * 83,
        "expires_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        "oidc_issuer": "https://auth.x.ai",
        "oidc_client_id": "b1a00492-073a-47ea-816f-4c329264a828",
    }
    credential_id = await _register(
        client,
        users,
        provider="xai",
        kind="oauth_subscription",
        label="grok_subscription",
        secret=json.dumps({"https://auth.x.ai::b1a00492": grok_login}),
    )
    credential = await session.get(UserCredential, UUID(credential_id))
    provider = MODEL_PROVIDERS["grok"]
    await record_listing(
        session,
        group=ListingGroup(
            user_id=credential.user_id, harness="grok-build", kind=credential.kind
        ),
        version="*",
        models=[
            model_to_json(
                CatalogModel(
                    provider_model_id="grok-4.7",
                    harbor_model_name=provider.harbor_model_name("grok-4.7"),
                    display_name="Grok 4.7",
                    context_length=256_000,
                    context_windows=(256_000, 500_000),
                    efforts=("low", "medium", "high", "xhigh"),
                    default_effort="high",
                )
            )
        ],
        reason=None,
        reported_version=None,
        listed_with=credential.credential_id,
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    grok = {entry["name"]: entry for entry in response.json()["items"]}["grok-build"]
    models = {m["provider_model_id"]: m for m in grok["model_catalog"]["models"]}
    assert models["grok-4.7"]["context_windows"] == [256_000, 500_000]
    assert models["grok-4.7"]["context_length"] == 256_000


def test_grok_build_takes_an_xai_session_only() -> None:
    """grok-build declares no MODEL_CONNECTION; a native xAI slug signs in with a
    `grok login` session, its only vault path for now."""
    from ge_api.adapters.harbor_roster import credential_requirement_for_agent
    from ge_core.models.credential import CredentialKind, CredentialProvider

    assert credential_requirement_for_agent("grok-build") == (
        CredentialProvider.XAI,
        frozenset({CredentialKind.OAUTH_SUBSCRIPTION}),
    )


#: 192: a real recorded `GET /v1/models` response, obtained with the Claude
#: Code OAuth token -- 11 models; extra fields are ignored by the parser.
_ANTHROPIC_OAUTH_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/anthropic-v1-models-oauth-2026-09-08.json"
)


def _claude_http_service(handler, *, catalog_keys=None):
    """191/192: the real Anthropic adapter over a fake transport, so caching
    and header shape are the production path's; `catalog_keys={}` means none."""
    from ge_core.adapters.provider_http_catalogs import AnthropicModelsCatalog

    def claude_adapter(provider, secret_store, *, refresh_seconds, platform_key):
        del secret_store
        return AnthropicModelsCatalog(
            provider,
            _FakeSecretStore(),
            refresh_seconds=refresh_seconds,
            transport=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            platform_key=platform_key,
        )

    return build_model_catalog_service(
        _NoOpenRouterGateway(),
        secret_store=_FakeSecretStore(),
        http_adapters={"claude-code": claude_adapter},
        catalog_keys=(
            {CredentialProvider.ANTHROPIC: "sk-ant-operator"}
            if catalog_keys is None
            else catalog_keys
        ),
    )


#: Kept as the pre-192 name so existing call sites below need no edits.
_platform_claude_service = _claude_http_service


async def test_oauth_only_user_with_no_platform_key_sees_the_recorded_list(
    api_app,
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
) -> None:
    """192: an OAuth-only caller, no platform key anywhere, sees the live
    Anthropic models the main VM listed with their own OAuth sign-in."""
    from ge_api.testing import seed_cli_listing

    credential_id = await _register(
        client,
        users,
        provider="anthropic",
        kind="oauth_subscription",
        label="claude_subscription",
        secret="sk-ant-oat01-" + "A9x_Kd3" * 8,
    )
    fixture = json.loads(_ANTHROPIC_OAUTH_FIXTURE.read_bytes())
    await seed_cli_listing(
        session,
        credential_id,
        harness="claude-code",
        version="*",
        slugs=[item["id"] for item in fixture["data"]],
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    by_name = {entry["name"]: entry for entry in response.json()["items"]}
    assert by_name["claude-code"]["state"] == "available"
    assert by_name["claude-code"]["model_catalog"]["choices"] == [
        f"anthropic/{item['id']}" for item in fixture["data"]
    ]
    assert len(by_name["claude-code"]["model_catalog"]["choices"]) == 11


async def test_two_users_roster_reads_trigger_exactly_one_fetch(
    api_app,
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
) -> None:
    """191 round-2 finding 1(b) is now structural: a roster read lists nothing,
    so two users' reads fetch nothing and each sees only their own sign-in's list."""
    from ge_api.deps import get_model_catalogs
    from ge_api.testing import seed_cli_listing

    contributor = await _register(
        client,
        users,
        provider="anthropic",
        kind="oauth_subscription",
        label="claude_subscription_contributor",
        secret="sk-ant-oat01-" + "A9x_Kd3" * 8,
    )
    reviewer_registration = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "oauth_subscription",
            "label": "claude_subscription_reviewer",
            "secret": "sk-ant-oat01-" + "B7y_Le4" * 8,
        },
        headers=as_user(users["reviewer"]),
    )
    assert reviewer_registration.status_code == 201, reviewer_registration.text
    reviewer = reviewer_registration.json()["credential_id"]
    await seed_cli_listing(
        session, contributor, harness="claude-code", version="*", slugs=["claude-a"]
    )
    await seed_cli_listing(
        session, reviewer, harness="claude-code", version="*", slugs=["claude-b"]
    )
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    service = _platform_claude_service(handler)
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        first = await client.get("/agents", headers=as_user(users["contributor"]))
        second = await client.get("/agents", headers=as_user(users["reviewer"]))
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert calls == 0

    def claude(response: httpx.Response) -> list[str]:
        """The claude-code row's model choices in one roster response."""
        items = {e["name"]: e for e in response.json()["items"]}
        return items["claude-code"]["model_catalog"]["choices"]

    assert claude(first) == ["anthropic/claude-a"]
    assert claude(second) == ["anthropic/claude-b"]


async def test_platform_keyed_providers_are_the_ones_holding_a_platform_key() -> None:
    """191 item 3: openrouter is always platform-keyed (193); the CLI rows read stored
    lists, so an Anthropic catalog key adds none."""
    from ge_core.adapters.provider_http_catalogs import OpenAIModelsCatalog

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps({"data": []}).encode())

    def openai_adapter(provider, secret_store, *, refresh_seconds, platform_key):
        """An OpenAI catalog over the mock transport, keyed by the platform key."""
        del secret_store
        return OpenAIModelsCatalog(
            provider,
            _FakeSecretStore(),
            refresh_seconds=refresh_seconds,
            transport=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            platform_key=platform_key,
        )

    keyed = build_model_catalog_service(
        _NoOpenRouterGateway(),
        secret_store=_FakeSecretStore(),
        http_adapters={"openai": openai_adapter},
        catalog_keys={
            CredentialProvider.OPENAI: "sk-proj-operator",
            CredentialProvider.ANTHROPIC: "sk-ant-operator",
        },
    )
    unkeyed = build_model_catalog_service(
        _NoOpenRouterGateway(), secret_store=_FakeSecretStore(), catalog_keys={}
    )

    assert set(keyed.platform_keyed_provider_ids()) == {"openai", "openrouter"}
    assert unkeyed.platform_keyed_provider_ids() == ("openrouter",)


async def test_qwen_coder_reads_the_live_openai_catalog_not_a_literal(
    api_app,
    client: httpx.AsyncClient,
    users: dict[str, str],
) -> None:
    """191: no enums -- `qwen-coder`'s choices come from the `openai` provider
    row's live fetch, not `settings.credential_model_catalogs` (now empty)."""
    from ge_api.deps import get_model_catalogs

    await _register(
        client,
        users,
        provider="openai",
        kind="api_key",
        label="openai_api",
        secret="sk-proj-" + "Nq2Fz8w" * 7,
    )

    api_app.dependency_overrides[get_model_catalogs] = lambda: (
        _service_with_fake_http_provider("openai", ["gpt-5.4-mini"])
    )
    try:
        response = await client.get("/agents", headers=as_user(users["contributor"]))
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    by_name = {entry["name"]: entry for entry in response.json()["items"]}
    assert by_name["qwen-coder"]["state"] == "available"
    assert by_name["qwen-coder"]["model_catalog"]["choices"] == ["openai/gpt-5.4-mini"]
    assert by_name["qwen-coder"]["model_catalog"]["state"] == "credential_derived"


async def test_gemini_cli_with_no_stored_google_key_says_why(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """191 acceptance: a provider with no key on file shows why, not a list."""
    response = await client.get("/agents", headers=as_user(users["contributor"]))

    by_name = {entry["name"]: entry for entry in response.json()["items"]}
    assert by_name["gemini-cli"]["state"] == "unavailable"
    assert by_name["gemini-cli"]["model_catalog"]["choices"] == []
    assert "google" in by_name["gemini-cli"]["reason"]


async def test_gemini_cli_reports_the_live_catalogs_unavailable_reason(
    api_app,
    client: httpx.AsyncClient,
    users: dict[str, str],
) -> None:
    """A registered key that the fetch itself cannot use still says why."""
    from ge_api.deps import get_model_catalogs

    await _register(
        client,
        users,
        provider="google",
        kind="api_key",
        label="gemini_api",
        secret="AIza" + "Yb3Kx9m" * 5,
    )

    api_app.dependency_overrides[get_model_catalogs] = lambda: (
        _service_with_fake_http_provider("google", [])
    )
    try:
        response = await client.get("/agents", headers=as_user(users["contributor"]))
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    by_name = {entry["name"]: entry for entry in response.json()["items"]}
    assert by_name["gemini-cli"]["state"] == "available"
    assert by_name["gemini-cli"]["model_catalog"]["choices"] == []
    # `credential_derived` (not `runtime_default`) proves the live `google`
    # provider row served this, not the absence of any catalog at all.
    assert by_name["gemini-cli"]["model_catalog"]["state"] == "credential_derived"


async def test_api_keys_only_satisfy_matching_declared_providers(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    await _register(
        client,
        users,
        provider="openai",
        kind="api_key",
        label="openai_api",
        secret="sk-proj-" + "Lb4Rt8v" * 7,
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))
    by_name = {entry["name"]: entry for entry in response.json()["items"]}

    assert by_name["codex"]["state"] == "available"
    assert by_name["qwen-coder"]["state"] == "available"
    assert by_name["claude-code"]["state"] == "unavailable"
    assert by_name["gemini-cli"]["state"] == "unavailable"


async def test_ambiguous_credentials_never_publish_configured_model_choices(
    api_app,
    client: httpx.AsyncClient,
    users: dict[str, str],
) -> None:
    from ge_api.deps import get_api_config
    from ge_api.settings import ApiSettings

    api_app.dependency_overrides[get_api_config] = lambda: ApiSettings(
        credential_model_catalogs=[
            {
                "provider": "openai",
                "kind": "api_key",
                "choices": ["openai/ambiguity-canary"],
            }
        ]
    )
    for label, suffix in (("first", "A1b2C3d"), ("second", "Z9y8X7w")):
        await _register(
            client,
            users,
            provider="openai",
            kind="api_key",
            label=label,
            secret="sk-proj-" + suffix * 7,
        )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    by_name = {entry["name"]: entry for entry in response.json()["items"]}
    codex = by_name["codex"]
    # No silent selection: the agent-level catalog stays empty and nothing is
    # picked, but each runnable credential is offered with its own catalog.
    assert codex["satisfying_credential_id"] is None
    assert codex["credential_choice_required"] is True
    assert codex["model_catalog"] == {"state": "runtime_default", "choices": []}
    assert sorted(c["label"] for c in codex["credential_choices"]) == [
        "first",
        "second",
    ]
    # Each choice carries the catalog its own path derives (the provider's live
    # row outranks the static list), and none is marked preferred.
    assert all(
        c["model_catalog"]["state"] and c["preferred"] is False
        for c in codex["credential_choices"]
    )
    assert "ambiguity-canary" not in json.dumps(codex["model_catalog"])


async def test_multiple_satisfying_credentials_disable_without_silent_selection(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    await _register(
        client,
        users,
        provider="anthropic",
        kind="api_key",
        label="first",
        secret="sk-ant-api03-" + "A1b2C3d" * 8,
    )
    await _register(
        client,
        users,
        provider="anthropic",
        kind="api_key",
        label="second",
        secret="sk-ant-api03-" + "Z9y8X7w" * 8,
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))
    claude = next(
        entry for entry in response.json()["items"] if entry["name"] == "claude-code"
    )

    # Runnable, but the caller picks: two choices, none preferred, no guess.
    assert claude["state"] == "available"
    assert claude["reason"] is None
    assert claude["satisfying_credential_id"] is None
    assert claude["credential_choice_required"] is True
    assert sorted(c["label"] for c in claude["credential_choices"]) == [
        "first",
        "second",
    ]
    assert {c["kind"] for c in claude["credential_choices"]} == {"api_key"}


async def test_designated_default_makes_an_ambiguous_roster_path_available(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    await _register(
        client,
        users,
        provider="anthropic",
        kind="api_key",
        label="first",
        secret="sk-ant-api03-" + "A1b2C3d" * 8,
    )
    chosen_id = await _register(
        client,
        users,
        provider="anthropic",
        kind="api_key",
        label="chosen",
        secret="sk-ant-api03-" + "Z9y8X7w" * 8,
    )
    designated = await client.put(
        f"/settings/credentials/{chosen_id}/default",
        headers=as_user(users["contributor"]),
    )
    assert designated.status_code == 200, designated.text

    response = await client.get("/agents", headers=as_user(users["contributor"]))
    claude = next(
        entry for entry in response.json()["items"] if entry["name"] == "claude-code"
    )

    assert claude["state"] == "available"
    assert claude["satisfying_credential_id"] == chosen_id
    assert claude["credential_choice_required"] is False
    preferred = [c for c in claude["credential_choices"] if c["preferred"]]
    assert [c["credential_id"] for c in preferred] == [chosen_id]
    assert len(claude["credential_choices"]) == 2


async def test_mixed_kind_credentials_are_offered_as_distinct_choices(
    api_app, client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """2026-09-14: a subscription and an API key for OpenAI, no default, left codex
    with only the platform gateway. Both must be offered, with their own catalogs."""
    from ge_api.deps import get_api_config
    from ge_api.settings import ApiSettings

    api_app.dependency_overrides[get_api_config] = lambda: ApiSettings(
        credential_model_catalogs=[
            {"provider": "openai", "kind": "api_key", "choices": ["openai/key-model"]},
            {
                "provider": "openai",
                "kind": "oauth_subscription",
                "choices": ["openai/sub-model"],
            },
        ]
    )
    await _register(
        client,
        users,
        provider="openai",
        kind="oauth_subscription",
        label="main_sub",
        secret=json.dumps(
            {
                "tokens": {
                    "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                    "refresh_token": "rt_" + "Wx5pQr8" * 6,
                }
            }
        ),
    )
    await _register(
        client,
        users,
        provider="openai",
        kind="api_key",
        label="openai_api_key",
        secret="sk-proj-" + "A1b2C3d" * 7,
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    codex = next(e for e in response.json()["items"] if e["name"] == "codex")
    assert codex["state"] == "available"
    assert codex["satisfying_credential_id"] is None
    assert codex["credential_choice_required"] is True
    by_kind = {c["kind"]: c for c in codex["credential_choices"]}
    assert set(by_kind) == {"oauth_subscription", "api_key"}
    assert by_kind["oauth_subscription"]["label"] == "main_sub"
    assert by_kind["oauth_subscription"]["source"] == "byo_oauth"
    assert by_kind["api_key"]["source"] == "byo_api_key"
    # 429: the subscription choice carries the launcher's "max concurrent
    # trials" default; the API-key choice never does (no rate limiter to cap).
    assert by_kind["oauth_subscription"]["default_max_concurrency"] == 2
    assert by_kind["api_key"]["default_max_concurrency"] is None
    # Each choice carries its own catalog object; whether it is populated depends
    # on the catalog service, which the unit test below pins per credential.
    assert all("model_catalog" in c for c in codex["credential_choices"])
    assert all(c["preferred"] is False for c in codex["credential_choices"])


async def test_dynamic_selection_refuses_explicit_cross_agent_credential(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    credential_id = await _register(
        client,
        users,
        provider="openai",
        kind="oauth_subscription",
        label="codex_only",
        secret=json.dumps(
            {
                "tokens": {
                    "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                    "refresh_token": "rt_" + "Wx5pQr8" * 6,
                }
            }
        ),
    )

    with pytest.raises(CredentialUnusable, match="qwen-coder"):
        await select_credentials_for_job(
            session,
            user_id=users["contributor"],
            agents=["qwen-coder"],
            agent_credential_id=credential_id,
        )


async def test_mixed_mapped_and_unmapped_agents_refuse_instead_of_dropping_byo(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    await _register(
        client,
        users,
        provider="openai",
        kind="api_key",
        label="openai_api",
        secret="sk-proj-" + "Ju7Lm3q" * 7,
    )

    with pytest.raises(CredentialUnusable, match="aider") as excinfo:
        await select_credentials_for_job(
            session,
            user_id=users["contributor"],
            agents=["codex", "aider"],
        )

    assert "sk-proj" not in str(excinfo.value)


async def test_explicit_credential_ignores_spendless_siblings(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    credential_id = await _register(
        client,
        users,
        provider="openai",
        kind="api_key",
        label="openai_explicit",
        secret="sk-proj-" + "Kf6Vn2w" * 7,
    )

    selected = await select_credentials_for_job(
        session,
        user_id=users["contributor"],
        agents=["nop", "codex"],
        agent_credential_id=credential_id,
    )

    assert str(selected[CredentialRole.AGENT].credential_id) == credential_id


async def test_automatic_credential_counts_spendless_siblings_as_satisfied(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    credential_id = await _register(
        client,
        users,
        provider="openai",
        kind="api_key",
        label="openai_automatic",
        secret="sk-proj-" + "Pw8Jc4m" * 7,
    )

    selected = await select_credentials_for_job(
        session,
        user_id=users["contributor"],
        agents=["nop", "codex"],
    )

    assert str(selected[CredentialRole.AGENT].credential_id) == credential_id


@pytest.mark.parametrize("explicit", [False, True])
async def test_multi_agent_selection_resolves_the_native_roster_once(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch,
    explicit: bool,
) -> None:
    import ge_api.services.credentials as credential_service
    from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition

    credential_id = await _register(
        client,
        users,
        provider="openai",
        kind="api_key",
        label=f"openai_{'explicit' if explicit else 'automatic'}_multi_agent",
        secret="sk-proj-" + ("Rx8Vm3q" if explicit else "Pt7Kn4w") * 7,
    )
    definitions = tuple(
        NativeAgentDefinition(
            name=name,
            credential_provider=CredentialProvider.OPENAI,
            credential_kinds=(CredentialKind.API_KEY,),
            model_catalog_state=ModelCatalogState.RUNTIME_DEFAULT,
        )
        for name in ("codex", "qwen-coder")
    )
    roster_reads = 0

    def read_roster():
        nonlocal roster_reads
        roster_reads += 1
        return definitions

    monkeypatch.setattr(credential_service, "native_agent_definitions", read_roster)

    selected = await select_credentials_for_job(
        session,
        user_id=users["contributor"],
        agents=["codex", "qwen-coder"],
        agent_credential_id=credential_id if explicit else None,
    )

    assert str(selected[CredentialRole.AGENT].credential_id) == credential_id
    assert roster_reads == 1


async def test_import_failed_agent_refuses_instead_of_dropping_byo(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch,
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from harbor.agents.factory import AgentFactory

    from ge_api.adapters.harbor_roster import clear_native_agent_cache

    await _register(
        client,
        users,
        provider="openai",
        kind="api_key",
        label="openai_api",
        secret="sk-proj-" + "Ca7Vw2m" * 7,
    )
    original = AgentFactory.get_agent_class.__func__

    def broken_codex(cls, name):
        if name.value == "codex":
            raise ImportError("detail must not reach the caller")
        return original(cls, name)

    clear_native_agent_cache()
    monkeypatch.setattr(AgentFactory, "get_agent_class", classmethod(broken_codex))
    try:
        with pytest.raises(
            CredentialUnusable, match="credential mapping unavailable for agent codex"
        ) as excinfo:
            await select_credentials_for_job(
                session,
                user_id=users["contributor"],
                agents=["codex"],
            )
    finally:
        clear_native_agent_cache()

    assert "detail must not reach" not in str(excinfo.value)


async def test_pinned_fallback_keeps_job_credential_selection_working_without_harbor(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch,
) -> None:
    from ge_api.adapters.harbor_roster import clear_native_agent_cache

    credential_id = await _register(
        client,
        users,
        provider="openai",
        kind="oauth_subscription",
        label="codex_subscription",
        secret=json.dumps(
            {
                "tokens": {
                    "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                    "refresh_token": "rt_" + "Nz8Qr4w" * 6,
                }
            }
        ),
    )
    original_import = builtins.__import__

    def no_harbor(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "harbor" or name.startswith("harbor."):
            raise ImportError("Harbor Python package absent")
        return original_import(name, globals, locals, fromlist, level)

    clear_native_agent_cache()
    monkeypatch.setattr(builtins, "__import__", no_harbor)
    try:
        selected = await select_credentials_for_job(
            session,
            user_id=users["contributor"],
            agents=["codex"],
        )
    finally:
        clear_native_agent_cache()

    assert str(selected[CredentialRole.AGENT].credential_id) == credential_id


class _RosterGateway:
    def __init__(self, catalog) -> None:
        self.catalog = catalog
        self.calls = []

    async def list_models(self, credential, freshness):
        self.calls.append((credential, freshness))
        # 193: the public row is fetched with no credential, like production.
        return dataclasses.replace(
            self.catalog,
            credential_id=credential.credential_id if credential is not None else None,
        )


async def test_openrouter_live_catalog_merges_only_into_harbor_resolved_harnesses(
    client: httpx.AsyncClient, api_app, session, users: dict[str, str], monkeypatch
) -> None:
    """The stored OpenRouter list reaches only the harnesses Harbor resolves to it,
    and a roster read makes no gateway call."""
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from ge_api.adapters.harbor_roster import clear_native_agent_cache
    from ge_api.deps import get_harness_registry
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
        ModelPrice,
    )

    async def retained_registry() -> HarnessRegistryView:
        return HarnessRegistryView.from_snapshot(
            harness_registry.discover_harness_registry(generated_at=datetime.now(UTC))
        )

    api_app.dependency_overrides[get_harness_registry] = retained_registry

    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "openrouter_key",
            "secret": "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2m",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    observed = datetime(2026, 8, 23, 17, tzinfo=UTC)
    price = ModelPrice(
        input_usd_per_token=Decimal("0"),
        output_usd_per_token=Decimal("0"),
        observed_at=observed,
    )
    model = CatalogModel(
        provider_model_id="openai/gpt-4.1",
        harbor_model_name="openrouter/openai/gpt-4.1",
        display_name="GPT 4.1",
        context_length=1048576,
        input_modalities=("text",),
        output_modalities=("text",),
        supported_parameters=("tools",),
        price=price,
    )
    gateway = _RosterGateway(
        ModelCatalog(
            provider=CredentialProvider("openrouter"),
            credential_id=created.json()["credential_id"],
            endpoint="https://openrouter.example/api/v1",
            freshness=CatalogFreshness.FRESH,
            models=(model,),
            observed_at=observed,
            fresh_until=observed + timedelta(seconds=300),
            stale_until=observed + timedelta(seconds=1800),
            provider_total=1,
        )
    )
    api_app.state.services = dataclasses.replace(
        api_app.state.services, model_gateway=gateway
    )
    await store_platform_catalog(session, "openrouter", gateway.catalog)
    clear_native_agent_cache()
    try:
        response = await client.get("/agents?limit=200", headers=headers)
    finally:
        clear_native_agent_cache()

    assert response.status_code == 200, response.text
    _assert_private_roster(response)
    by_name = {item["name"]: item for item in response.json()["items"]}
    # trae-agent resolves the connection declaratively *and* accepts the
    # provider in run(); aider resolves the connection and then refuses it.
    assert by_name["trae-agent"]["state"] == "available"
    assert by_name["trae-agent"]["credential_provider"] == "openrouter"
    assert by_name["trae-agent"]["model_catalog"]["choices"] == [
        "openrouter/openai/gpt-4.1"
    ]
    assert by_name["trae-agent"]["model_catalog"]["freshness"] == "fresh"
    assert (
        _catalog_models(response.json(), by_name["trae-agent"]["model_catalog"])[0][
            "is_free"
        ]
        is True
    )
    assert by_name["aider"]["state"] == "unavailable"
    assert by_name["aider"]["model_catalog"]["choices"] == []
    assert by_name["claude-code"]["model_catalog"]["choices"] == []
    assert "secret_ref" not in response.text
    # 37: the public list is the stored row, so a roster read never reaches OpenRouter.
    assert gateway.calls == []


async def test_pinned_provider_support_gates_the_openrouter_roster(
    client: httpx.AsyncClient, api_app, session, users: dict[str, str], monkeypatch
) -> None:
    """Harbor 0.22 enforces provider support inside each agent's ``run()``.

    The declarative ``ModelConnectionSpec`` answers only whether an
    ``openrouter/<id>`` name *can* be plumbed to OpenRouter.  Nine harnesses
    passed that test and then died at launch with
    ``ValueError: Unsupported provider: openrouter`` from a hardcoded set in
    ``run()``, while the harnesses that genuinely configure OpenRouter declare
    no ``MODEL_CONNECTION`` at all and were reported unavailable.
    """
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from ge_api.adapters.harbor_roster import clear_native_agent_cache
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
        ModelPrice,
    )

    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "openrouter_key",
            "secret": "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2m",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    observed = datetime(2026, 8, 23, 17, tzinfo=UTC)
    price = ModelPrice(
        input_usd_per_token=Decimal("0"),
        output_usd_per_token=Decimal("0"),
        observed_at=observed,
    )
    model = CatalogModel(
        provider_model_id="stealth/ox-alpha",
        harbor_model_name="openrouter/stealth/ox-alpha",
        display_name="Ox Alpha",
        context_length=1048576,
        input_modalities=("text",),
        output_modalities=("text",),
        supported_parameters=("tools",),
        price=price,
    )
    gateway = _RosterGateway(
        ModelCatalog(
            provider=CredentialProvider("openrouter"),
            credential_id=created.json()["credential_id"],
            endpoint="https://openrouter.example/api/v1",
            freshness=CatalogFreshness.FRESH,
            models=(model,),
            observed_at=observed,
            fresh_until=observed + timedelta(seconds=300),
            stale_until=observed + timedelta(seconds=1800),
            provider_total=1,
        )
    )
    api_app.state.services = dataclasses.replace(
        api_app.state.services, model_gateway=gateway
    )
    await store_platform_catalog(session, "openrouter", gateway.catalog)
    clear_native_agent_cache()
    try:
        response = await client.get("/agents?limit=200", headers=headers)
    finally:
        clear_native_agent_cache()

    assert response.status_code == 200, response.text
    by_name = {item["name"]: item for item in response.json()["items"]}

    # Harnesses that accept openrouter AND resolve the key through a path the
    # platform can populate -- Harbor's `extra_env`, reached via `_get_env` or
    # a MODEL_CONNECTION. These are the only ones that can actually launch.
    for harness in ("trae-agent", "grok-build", "deerflow", "goose", "openclaw"):
        assert by_name[harness]["state"] == "available", harness
        assert by_name[harness]["reason"] is None, harness
        assert by_name[harness]["credential_provider"] == "openrouter", harness
        assert by_name[harness]["credential_kinds"] == ["api_key"], harness
        assert (
            by_name[harness]["satisfying_credential_id"]
            == (created.json()["credential_id"])
        ), harness
        assert by_name[harness]["model_catalog"]["choices"] == [
            "openrouter/stealth/ox-alpha"
        ], harness

    for binding in CUSTOM_AGENT_BINDINGS:
        direct = by_name[binding.name]
        assert direct["state"] == "available", binding.name
        assert direct["credential_provider"] == "openrouter", binding.name
        assert direct["satisfying_credential_id"] == created.json()["credential_id"], (
            binding.name
        )

    # aider's handoff names its providers (goose took OpenRouter in Harbor 0.25);
    # opencode, mini-swe-agent and openhands have no static gate and fail closed.
    for harness in ("aider", "opencode", "mini-swe-agent", "openhands"):
        assert by_name[harness]["state"] == "unavailable", harness
        assert by_name[harness]["model_catalog"]["choices"] == [], harness
        assert by_name[harness]["satisfying_credential_id"] is None, harness
    for harness in ("aider",):
        assert by_name[harness]["reason"] == (
            f"Pinned Harbor {HARBOR_PINNED_VERSION} {harness} does not accept provider "
            "openrouter, and declares no supported credential provider of its "
            "own; provider-selectable models are not offered until their "
            "credential path can be proven."
        ), harness

    # The credential-declared path is untouched by the provider table.
    assert by_name["claude-code"]["credential_provider"] == "anthropic"
    assert by_name["claude-code"]["model_catalog"]["choices"] == []


def test_pinned_provider_support_is_rederived_from_installed_harbor(
    monkeypatch,
) -> None:
    """Re-derive every pinned row from the installed Harbor source.

    The table is a measurement of Harbor 0.22.0, not an opinion about it.  A
    Harbor bump must fail here rather than silently keep answering with a
    stale measurement.
    """
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from importlib.metadata import version as metadata_version

    from harbor.agents.agent_auth_resolution import PROVIDERS
    from harbor.agents.factory import AgentFactory

    from ge_core.harbor.provider_support import (
        HARBOR_PINNED_VERSION,
        OPENROUTER_API_KEY_ENV,
        PINNED_HARNESS_PROVIDER_SUPPORT,
        KeyResolution,
        harness_accepts_provider,
        harness_key_path_is_reachable,
        provider_support_drift,
        rederive_harness_provider_support,
    )

    assert metadata_version("harbor") == HARBOR_PINNED_VERSION
    assert PROVIDERS["openrouter"].api_key_candidate_names[0] == OPENROUTER_API_KEY_ENV
    assert set(PINNED_HARNESS_PROVIDER_SUPPORT) == {
        name.value for name in AgentFactory._AGENT_MAP
    } | {binding.name for binding in CUSTOM_AGENT_BINDINGS}

    rederived = rederive_harness_provider_support()
    assert provider_support_drift(rederived) == ()

    accepts = {
        name
        for name in PINNED_HARNESS_PROVIDER_SUPPORT
        if harness_accepts_provider(name, "openrouter")
    }
    assert accepts == {
        "cline-cli",
        "deerflow",
        "goose",
        "grok-build",
        "hermes",
        "junie",
        "kimi-cli",
        "kimi-code",
        "openclaw",
        "trae-agent",
    } | {binding.name for binding in CUSTOM_AGENT_BINDINGS}
    assert harness_accepts_provider("goose", "anthropic") is True
    assert harness_accepts_provider("aider", "openrouter") is False
    assert harness_accepts_provider("not-a-harbor-agent", "openrouter") is False

    # Accepting the provider is one half. Our credential reaches Harbor only
    # through the agent's configured env (`extra_env`); an agent that reads
    # `os.environ` directly never sees it, so it cannot launch either.
    by_resolution = {
        name: row.key_resolution
        for name, row in PINNED_HARNESS_PROVIDER_SUPPORT.items()
    }
    # Harbor 0.25 reads these five through the model connection, not `_get_env`.
    assert by_resolution["kimi-cli"] is KeyResolution.MODEL_CONNECTION
    assert by_resolution["hermes"] is KeyResolution.MODEL_CONNECTION
    assert by_resolution["deerflow"] is KeyResolution.MODEL_CONNECTION
    assert by_resolution["grok-build"] is KeyResolution.MODEL_CONNECTION
    assert by_resolution["junie"] is KeyResolution.MODEL_CONNECTION
    assert by_resolution["kimi-code"] is KeyResolution.SCOPED_ENV
    assert by_resolution["trae-agent"] is KeyResolution.MODEL_CONNECTION
    assert by_resolution["goose"] is KeyResolution.MODEL_CONNECTION
    assert by_resolution["opencode"] is KeyResolution.MODEL_CONNECTION
    assert harness_key_path_is_reachable("deerflow") is True
    assert harness_key_path_is_reachable("kimi-cli") is True
    assert harness_key_path_is_reachable("not-a-harbor-agent") is False

    launchable = {
        name
        for name in PINNED_HARNESS_PROVIDER_SUPPORT
        if harness_accepts_provider(name, "openrouter")
        and harness_key_path_is_reachable(name)
    }
    assert launchable == {
        "trae-agent",
        "grok-build",
        "deerflow",
        "junie",
        "hermes",
        "kimi-cli",
        "cline-cli",
        "goose",
        "openclaw",
    } | {binding.name for binding in CUSTOM_AGENT_BINDINGS}


def test_degraded_discovery_never_offers_an_openrouter_harness(monkeypatch) -> None:
    """A roster Harbor could not confirm cannot promise a launch.

    `_pinned_fallback_definitions` carries no MODEL_CONNECTION for any agent,
    so the pinned table alone would decide -- in a process where Harbor is not
    importable and nothing can launch at all.
    """
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from ge_api.adapters.harbor_roster import (
        _pinned_fallback_definitions,
        routes_openrouter_model,
    )

    fallback = _pinned_fallback_definitions()
    assert {item.name for item in fallback} >= {"trae-agent", "grok-build", "deerflow"}
    assert all(item.discovery_fallback for item in fallback)
    assert not any(
        routes_openrouter_model(item, "openrouter/stealth/ox-alpha")
        for item in fallback
    )


async def test_choice_catalogs_enumerate_with_their_own_credential_on_scoped_rows() -> (
    None
):
    """Devin (PR 379): on an account-scoped catalog row, a non-preferred credential
    must not inherit the preferred credential's catalog."""
    from ge_api.services import agents as agents_service
    from ge_core.models.model_providers import (
        ModelProvider,
        ModelSurface,
        providers_for_surface,
    )
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        FreshnessRequirement,
        ModelCatalog,
    )

    observed = datetime(2026, 9, 14, 14, tzinfo=UTC)

    def catalog_for(credential_id: UUID, model: str) -> ModelCatalog:
        return ModelCatalog(
            provider=CredentialProvider.OPENAI,
            credential_id=credential_id,
            endpoint="https://api.openai.example/v1",
            freshness=CatalogFreshness.FRESH,
            models=(
                CatalogModel(
                    provider_model_id=model,
                    harbor_model_name=f"openai/{model}",
                    display_name=model,
                    context_length=128_000,
                    input_modalities=("text",),
                    output_modalities=("text",),
                    supported_parameters=(),
                    price=None,
                ),
            ),
            observed_at=observed,
            fresh_until=observed + timedelta(seconds=300),
            stale_until=observed + timedelta(seconds=1800),
            provider_total=1,
        )

    preferred_id = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    other_id = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
    # The real registry row: `openai` enumerates its catalog per API key.
    row = next(p for p in providers_for_surface(ModelSurface.RUN) if p.id == "openai")
    assert CredentialKind.API_KEY in row.catalog_credential_kinds
    fetched: list[tuple[str, UUID | None]] = []

    class FakeCatalogs:
        def provider_for_harness(self, name: str) -> ModelProvider | None:
            return None

        def reading(self, _stored_account):
            """This service: the fake lists no stored account."""
            return self

        async def catalog(self, provider_id, *, credential=None, freshness=None):
            fetched.append(
                (provider_id, credential.credential_id if credential else None)
            )
            assert freshness is FreshnessRequirement.DISPLAY_ALLOW_STALE
            return catalog_for(credential.credential_id, "other-account-model")

    def credential(credential_id: UUID) -> SimpleNamespace:
        # The fields credential_ref() and credential_health() read off a row.
        return SimpleNamespace(
            credential_id=credential_id,
            label="key",
            provider=CredentialProvider.OPENAI,
            kind=CredentialKind.API_KEY,
            user_id="contributor",
            secret_ref=f"vault://{credential_id}",
            expires_at=None,
            revoked_at=None,
        )

    class QuietSession:
        async def refresh(self, _row) -> None:
            return None

    served = {"openai": catalog_for(preferred_id, "preferred-account-model")}
    definition = SimpleNamespace(name="qwen-coder", model_catalog_state=None)
    common = dict(
        session=QuietSession(),
        definition=definition,
        catalogs=FakeCatalogs(),
        served=served,
        provider_by_credential_path={
            (CredentialProvider.OPENAI, CredentialKind.API_KEY): row
        },
        catalog_by_credential_path={},
    )

    preferred = await agents_service._native_catalog_for(
        credential(preferred_id), **common
    )
    other = await agents_service._native_catalog_for(credential(other_id), **common)

    assert preferred.choices == ["openai/preferred-account-model"]
    assert other.choices == ["openai/other-account-model"]
    assert fetched == [("openai", other_id)]


async def test_a_revocation_during_the_catalog_fetch_yields_an_unusable_catalog() -> (
    None
):
    """Devin (PR 379 round 2): the per-credential fetch rechecks health after the
    await, like surface_catalogs, so a concurrent revocation cannot publish models."""
    from ge_api.services import agents as agents_service
    from ge_core.models.model_providers import ModelSurface, providers_for_surface
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        CatalogUnavailableReason,
        ModelCatalog,
    )

    observed = datetime(2026, 9, 14, 15, tzinfo=UTC)
    credential_id = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
    row = next(p for p in providers_for_surface(ModelSurface.RUN) if p.id == "openai")
    credential = SimpleNamespace(
        credential_id=credential_id,
        label="key",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        user_id="contributor",
        secret_ref=f"vault://{credential_id}",
        expires_at=None,
        revoked_at=None,
    )

    class FakeCatalogs:
        def provider_for_harness(self, name: str):
            return None

        def reading(self, _stored_account):
            """This service: the fake lists no stored account."""
            return self

        async def catalog(self, provider_id, *, credential=None, freshness=None):
            return ModelCatalog(
                provider=CredentialProvider.OPENAI,
                credential_id=credential_id,
                endpoint="https://api.openai.example/v1",
                freshness=CatalogFreshness.FRESH,
                models=(
                    CatalogModel(
                        provider_model_id="leaked",
                        harbor_model_name="openai/leaked",
                        display_name="leaked",
                        context_length=1,
                        input_modalities=("text",),
                        output_modalities=("text",),
                        supported_parameters=(),
                        price=None,
                    ),
                ),
                observed_at=observed,
                fresh_until=observed + timedelta(seconds=300),
                stale_until=observed + timedelta(seconds=1800),
                provider_total=1,
            )

    class RevokingSession:
        async def refresh(self, target) -> None:
            target.revoked_at = observed  # revoked while provider I/O was in flight

    result = await agents_service._native_catalog_for(
        credential,
        session=RevokingSession(),
        definition=SimpleNamespace(name="qwen-coder", model_catalog_state=None),
        catalogs=FakeCatalogs(),
        served={},
        provider_by_credential_path={
            (CredentialProvider.OPENAI, CredentialKind.API_KEY): row
        },
        catalog_by_credential_path={},
    )

    assert result.freshness is CatalogFreshness.UNAVAILABLE
    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert result.choices == [] and not result.models


async def test_choice_catalogs_never_touch_the_session_concurrently(
    client: httpx.AsyncClient, users: dict[str, str], monkeypatch
) -> None:
    """Devin (PR 379 round 3): two account-scoped fetches per roster call must
    refresh() one at a time; an AsyncSession refuses overlapping operations."""
    from ge_api.services import agents as agents_service

    real = agents_service._native_catalog_for
    active = 0
    overlaps = 0

    async def guarded(*args, **kwargs):
        nonlocal active, overlaps
        active += 1
        if active > 1:
            overlaps += 1
        try:
            await asyncio.sleep(0)  # yield so a gather would interleave here
            return await real(*args, **kwargs)
        finally:
            active -= 1

    monkeypatch.setattr(agents_service, "_native_catalog_for", guarded)
    for label, suffix in (("first", "A1b2C3d"), ("second", "Z9y8X7w")):
        await _register(
            client,
            users,
            provider="openai",
            kind="api_key",
            label=label,
            secret="sk-proj-" + suffix * 7,
        )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    codex = next(e for e in response.json()["items"] if e["name"] == "codex")
    assert len(codex["credential_choices"]) == 2
    assert overlaps == 0


async def test_every_runnable_credential_is_offered(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """The roster once offered eight credentials per agent, so a newer key was left
    off and no page could read its model list; every runnable one is offered now."""
    for index in range(10):
        await _register(
            client,
            users,
            provider="openai",
            kind="api_key",
            label=f"key_{index}",
            secret="sk-proj-" + f"Cap{index}Key9" * 7,
        )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    codex = next(e for e in response.json()["items"] if e["name"] == "codex")
    labels = {choice["label"] for choice in codex["credential_choices"]}
    assert labels == {f"key_{index}" for index in range(10)}
    assert "credential_choice_overflow" not in codex


async def test_the_roster_reads_only_the_preferred_and_named_lists(
    client: httpx.AsyncClient, users: dict[str, str], monkeypatch
) -> None:
    """Issue 1784: every key is still offered, but a read derives the model list of
    the preferred credential and the ones it names, whatever the key count."""
    from ge_api.services import agents as agents_service

    real = agents_service._native_catalog_for
    derived: set[str] = set()

    async def recorded(selected, **kwargs):
        """Note the credential whose list is derived, then derive it."""
        derived.add(str(selected.credential_id))
        return await real(selected, **kwargs)

    monkeypatch.setattr(agents_service, "_native_catalog_for", recorded)
    ids = [
        await _register(
            client,
            users,
            provider="openai",
            kind="api_key",
            label=f"key_{index}",
            secret="sk-proj-" + f"Rd{index}Lst9" * 7,
        )
        for index in range(6)
    ]
    designated = await client.put(
        f"/settings/credentials/{ids[0]}/default",
        headers=as_user(users["contributor"]),
    )
    assert designated.status_code == 200, designated.text

    response = await client.get(
        "/agents",
        params={"credential": ids[4]},
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    codex = next(e for e in response.json()["items"] if e["name"] == "codex")
    assert {c["credential_id"] for c in codex["credential_choices"]} == set(ids)
    assert derived == {ids[0], ids[4]}
    unread = [c for c in codex["credential_choices"] if c["credential_id"] in ids[1:4]]
    assert [c["model_catalog"]["choices"] for c in unread] == [[], [], []]


async def test_several_openrouter_keys_without_a_default_offer_a_choice(
    monkeypatch,
) -> None:
    """Devin (PR 379 r5): two usable OpenRouter keys and no default used to leave
    the agent unavailable; now the caller picks one and each choice carries the
    public catalog filtered through the pinned Harbor route."""
    from ge_api.services import agents as agents_service
    from ge_core.models.agent_roster import AgentAvailability, ModelCatalogState
    from ge_core.models.market import CredentialSource
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
    )

    observed = datetime(2026, 9, 14, 15, tzinfo=UTC)
    catalog = ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=None,
        endpoint="https://openrouter.example/api/v1",
        freshness=CatalogFreshness.FRESH,
        models=(
            CatalogModel(
                provider_model_id="openai/gpt-4.1",
                harbor_model_name="openrouter/openai/gpt-4.1",
                display_name="GPT 4.1",
            ),
            CatalogModel(
                provider_model_id="vendor/unrouted",
                harbor_model_name="openrouter/vendor/unrouted",
                display_name="Unrouted",
            ),
        ),
        observed_at=observed,
        fresh_until=observed + timedelta(seconds=300),
        stale_until=observed + timedelta(seconds=1800),
        provider_total=2,
    )

    def key(n: int):
        return SimpleNamespace(
            credential_id=UUID(
                f"{n}{n}{n}{n}{n}{n}{n}{n}-{n}{n}{n}{n}-{n}{n}{n}{n}-{n}{n}{n}{n}-{n}{n}{n}{n}{n}{n}{n}{n}{n}{n}{n}{n}"
            ),
            label=f"key_{n}",
            user_id="contributor",
            provider=CredentialProvider.OPENROUTER,
            kind=CredentialKind.API_KEY,
            secret_ref="opaque-ref",
            revoked=False,
            expires_at=None,
            revoked_at=None,
            is_default=False,
            last_used_at=None,
            created_at=datetime(2026, 9, n, tzinfo=UTC),
        )

    keys = [key(4), key(5)]
    definition = SimpleNamespace(
        name="aider",
        error=None,
        credential_provider=CredentialProvider.OPENROUTER,
        credential_kinds=(CredentialKind.API_KEY,),
        model_catalog_state=ModelCatalogState.CREDENTIAL_DERIVED,
        discovery_fallback=False,
        model_connection=object(),
    )

    class FakeSession:
        async def refresh(self, ref) -> None:
            return None

    class FakeGateway:
        async def list_models(self, credential_ref, freshness):
            return catalog

    def routes(definition, harbor_model_name: str) -> bool:
        return harbor_model_name in {
            "openrouter/__ge_catalog_probe__",
            "openrouter/openai/gpt-4.1",
        }

    async def fake_list_credentials(session, user_id):
        return keys

    monkeypatch.setattr(agents_service, "list_credentials", fake_list_credentials)
    monkeypatch.setattr(
        agents_service, "credential_health", lambda ref: CredentialHealth.VALID
    )
    monkeypatch.setattr(
        catalogs_service, "credential_health", lambda ref: CredentialHealth.VALID
    )
    monkeypatch.setattr(
        agents_service,
        "credential_source_for",
        lambda kind: CredentialSource.BYO_API_KEY,
    )
    monkeypatch.setattr(
        agents_service, "native_agent_definitions", lambda: [definition]
    )
    monkeypatch.setattr(agents_service, "resolves_openrouter_model", routes)
    monkeypatch.setattr(agents_service, "routes_openrouter_model", routes)

    rows = await agents_service.list_agent_roster(
        FakeSession(),
        user_id="contributor",
        catalogs=build_model_catalog_service(FakeGateway()),
        model_catalogs=(),
        # With no default, a choice's list is read once the page names it (#1784).
        credential_ids=frozenset(k.credential_id for k in keys),
    )

    row = next(item for item in rows if item.name == "aider")
    assert row.state is AgentAvailability.AVAILABLE
    assert row.reason is None
    assert row.credential_choice_required is True
    assert row.satisfying_credential_id is None
    assert row.model_catalog.choices == []
    assert [choice.label for choice in row.credential_choices] == ["key_5", "key_4"]
    for choice in row.credential_choices:
        assert choice.preferred is False
        assert choice.model_catalog.choices == ["openrouter/openai/gpt-4.1"]


async def test_roster_publishes_launch_options_from_harbor_declarations(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """Launch options (layer 2): each item lists the pinned agent's user-facing
    tunables read from Harbor's own flag declarations; denied names never appear."""
    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    by_name = {item["name"]: item for item in response.json()["items"]}
    codex = {o["name"]: o for o in by_name["codex"]["launch_options"]}
    assert codex["reasoning_effort"]["kind"] == "enum"
    assert codex["reasoning_effort"]["catalog_field"] == "efforts"
    assert codex["reasoning_effort"]["required"] is True
    assert codex["reasoning_effort"]["gateway_providers"] == ["openrouter"]
    assert {"low", "xhigh"} <= set(codex["reasoning_effort"]["choices"])
    assert codex["web_search"] == {
        "name": "web_search",
        "kind": "enum",
        "choices": ["disabled", "cached", "live"],
        "default": None,
        "source": "cli_flag",
        "catalog_field": None,
        "required": False,
        "gateway_providers": [],
    }
    claude = {o["name"]: o for o in by_name["claude-code"]["launch_options"]}
    assert claude["reasoning_effort"]["catalog_field"] is None
    assert claude["reasoning_effort"]["required"] is True
    assert claude["reasoning_effort"]["gateway_providers"] == ["openrouter"]
    # Upstream #3073 dropped "ultracode": Claude Code never accepted it.
    assert "max" in claude["reasoning_effort"]["choices"]
    assert claude["max_turns"]["kind"] == "int"
    # A free-string effort the agent forwards untouched lists the model's tiers only.
    mini = {o["name"]: o for o in by_name["mini-swe-agent"]["launch_options"]}
    assert mini["reasoning_effort"] == {
        "name": "reasoning_effort",
        "kind": "enum",
        "choices": [],
        "default": None,
        "source": "agent_option",
        "catalog_field": "efforts",
        "required": True,
        "gateway_providers": ["openrouter"],
    }
    cline = {o["name"] for o in by_name["cline-cli"]["launch_options"]}
    assert "reasoning_effort" not in cline
    assert by_name["oracle"]["launch_options"] == []
    denied = {"test_cmd", "config_file", "permission_mode", "max_budget_usd"}
    for item in by_name.values():
        names = {o["name"] for o in item["launch_options"]}
        assert denied.isdisjoint(names), (item["name"], names)


def test_roster_launch_options_degrade_with_the_definition(monkeypatch) -> None:
    """Codex (PR 387): a degraded definition skips option discovery, and a loader
    failure yields no options instead of turning `/agents` into a 500."""
    from ge_api.services import agents as agents_service
    from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition

    degraded = NativeAgentDefinition(
        name="codex",
        credential_provider=None,
        credential_kinds=(),
        model_catalog_state=ModelCatalogState.UNKNOWN,
        error="ImportError while loading the pinned Harbor agent class",
    )
    healthy = NativeAgentDefinition(
        name="codex",
        credential_provider=CredentialProvider.OPENAI,
        credential_kinds=(CredentialKind.API_KEY,),
        model_catalog_state=ModelCatalogState.RUNTIME_DEFAULT,
    )
    calls: list[str] = []

    def must_not_load(harness: str):
        calls.append(harness)
        raise RuntimeError("a degraded definition must not retry the import")

    monkeypatch.setattr(agents_service, "user_facing_launch_options", must_not_load)
    assert agents_service._launch_options(degraded) == []
    assert calls == []
    for failure in (ModuleNotFoundError("harbor"), ValueError("custom class missing")):

        def loader_fails(harness: str, failure=failure):
            raise failure

        monkeypatch.setattr(agents_service, "user_facing_launch_options", loader_fails)
        assert agents_service._launch_options(healthy) == []


async def test_roster_says_which_agents_accept_a_model_effort(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """Agent model effort (2026-09-14): the flag follows the provider row's
    effort kwarg, so the launcher offers the control only where launch honours it."""
    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    by_name = {item["name"]: item for item in response.json()["items"]}
    assert by_name["codex"]["accepts_model_effort"] is True
    assert by_name["aider"]["accepts_model_effort"] is False
    assert by_name["claude-code"]["accepts_model_effort"] is False


async def test_an_oauth_choice_keeps_its_cli_catalog_when_a_sibling_key_is_rejected(
    api_app,
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
) -> None:
    """Codex (PR 391 r3), now per group: the API key group's listing failed, and the
    OAuth choice still shows its group's list while the key's choice shows why."""
    from ge_api.testing import seed_cli_listing

    key_id = await _register(
        client,
        users,
        provider="openai",
        kind="api_key",
        label="dead_key",
        secret="sk-proj-" + "Vx3Kq9m" * 7,
    )
    oauth_id = await _register(
        client,
        users,
        provider="openai",
        kind="oauth_subscription",
        label="codex_subscription",
        secret=json.dumps(
            {
                "tokens": {
                    "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                    "refresh_token": "rt_" + "E4pLm7q" * 6,
                }
            }
        ),
    )
    await seed_cli_listing(
        session, oauth_id, harness="codex", version="0.159.3", slugs=["gpt-5.5"]
    )
    await seed_cli_listing(
        session,
        key_id,
        harness="codex",
        version="0.159.3",
        slugs=[],
        reason="credential_unusable",
    )

    # Neither is the default, so the page names both to read their lists (#1784).
    live = await client.get(
        "/agents",
        params={"credential": [key_id, oauth_id]},
        headers=as_user(users["contributor"]),
    )

    assert live.status_code == 200, live.text
    codex_item = next(i for i in live.json()["items"] if i["name"] == "codex")
    by_kind = {c["kind"]: c for c in codex_item["credential_choices"]}
    assert by_kind["oauth_subscription"]["credential_id"] == oauth_id
    assert by_kind["oauth_subscription"]["model_catalog"]["choices"] == [
        "openai/gpt-5.5"
    ]
    assert by_kind["api_key"]["model_catalog"]["choices"] == []
    assert by_kind["api_key"]["model_catalog"]["reason"] == "credential_unusable"


async def _catalog_releases(
    session: AsyncSession, harness: str, rows, *, source: str = "npm"
) -> None:
    """Insert catalog rows with release dates and optional withdrawal."""
    from ge_api.db.tables.harness_releases import HarnessReleaseRow

    now = datetime.now(UTC)
    for version, days_old, withdrawn in rows:
        session.add(
            HarnessReleaseRow(
                harness=harness,
                version=version,
                published_at=now - timedelta(days=days_old),
                source=source,
                first_seen_at=now,
                last_seen_at=now,
                withdrawn_at=now if withdrawn else None,
            )
        )
    await session.flush()


def _enable_harness_versions(api_app) -> None:
    """Expose the release catalog through the fixture's roster."""
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        services,
        settings=services.settings.model_copy(
            update={"harness_versions_enabled": True}
        ),
    )


async def _roster_items(client: httpx.AsyncClient, user_id: str) -> dict[str, dict]:
    response = await client.get("/agents", headers=as_user(user_id))
    assert response.status_code == 200, response.text
    return {row["name"]: row for row in response.json()["items"]}


async def test_the_roster_lists_every_live_release_newest_first(
    client: httpx.AsyncClient, api_app, session: AsyncSession, users: dict[str, str]
) -> None:
    """A prior release stays available as more releases are cataloged."""
    await _catalog_releases(
        session,
        "antigravity-cli",
        [("1.5.19", 0, True)]
        + [(f"1.5.{patch}", 19 - patch, False) for patch in range(8, 19)],
    )
    _enable_harness_versions(api_app)

    items = await _roster_items(client, users["contributor"])

    versions = items["antigravity-cli"]["harness_versions"]
    # The withdrawn newest is skipped by the list and by the frozen default alike.
    assert versions["versions"] == [
        "1.5.18",
        "1.5.17",
        "1.5.16",
        "1.5.15",
        "1.5.14",
        "1.5.13",
        "1.5.12",
        "1.5.11",
        "1.5.10",
        "1.5.9",
        "1.5.8",
    ]
    assert versions["newest_version"] == "1.5.18"
    assert versions["synced_at"] is not None


async def test_a_harness_without_a_release_row_offers_no_versions(
    client: httpx.AsyncClient, api_app, session: AsyncSession, users: dict[str, str]
) -> None:
    _enable_harness_versions(api_app)

    items = await _roster_items(client, users["contributor"])

    # aider's pinned installer never reads a version, so it has no release row.
    assert items["aider"]["harness_versions"] is None


@pytest.mark.parametrize("query", ["", "?defer_models=true&compact_models=true"])
async def test_the_roster_flags_exactly_the_harnesses_with_a_release_row(
    client: httpx.AsyncClient, users: dict[str, str], query: str
) -> None:
    """A campaign locks a release, so every row says whether one can be locked: on
    the picker's deferred list read as on a full one, with version picking off."""
    response = await client.get(
        f"/agents{query}", headers=as_user(users["contributor"])
    )
    assert response.status_code == 200, response.text
    items = {row["name"]: row for row in response.json()["items"]}

    pinnable = {name for name, row in items.items() if row["release_pinnable"]}
    assert pinnable == set(HARNESS_RELEASES) & set(items)
    assert items["antigravity-cli"]["release_pinnable"] is True
    assert items["aider"]["release_pinnable"] is False


async def test_roster_release_suggestions_select_only_version_strings(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The roster query projects versions without reading installer artifacts."""
    from ge_api.services.agents import _harness_versions

    await _catalog_releases(session, "antigravity-cli", [("1.5.18", 0, False)])
    query = AsyncMock(wraps=session.scalars)
    monkeypatch.setattr(session, "scalars", query)

    await _harness_versions(session, "antigravity-cli")

    query.assert_awaited_once()
    assert list(query.await_args.args[0].selected_columns.keys()) == ["version"]


async def test_roster_checks_the_pin_before_reading_an_unversioned_model_list(
    client: httpx.AsyncClient,
    api_app,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate exact releases before any model read, including withdrawn rows."""
    from ge_api.routers import agents as agents_router

    _enable_harness_versions(api_app)
    await _catalog_releases(
        session, "grok-build", [("1.0.62", 1, True)], source="channel"
    )
    read_roster = AsyncMock(wraps=agents_router.list_agent_roster)
    monkeypatch.setattr(agents_router, "list_agent_roster", read_roster)
    headers = as_user(users["contributor"])
    known = await client.get(
        "/agents", params={"agent": "grok-build", "version": "1.0.62"}, headers=headers
    )
    assert known.status_code == 200, known.text
    read_roster.assert_awaited_once()
    read_roster.reset_mock()
    unknown = await client.get(
        "/agents", params={"agent": "grok-build", "version": "9.9.9"}, headers=headers
    )
    assert unknown.status_code == 422, unknown.text
    assert unknown.json()["detail"] == "grok-build has no release '9.9.9'"
    read_roster.assert_not_awaited()


@pytest.mark.parametrize(("agent", "enabled"), [("grok-build", False), ("aider", True)])
async def test_roster_keeps_existing_reads_when_a_harness_has_no_picker(
    client: httpx.AsyncClient, api_app, users: dict[str, str], agent: str, enabled: bool
) -> None:
    """Preserve the roster row when exact release picking does not apply."""
    if enabled:
        _enable_harness_versions(api_app)

    response = await client.get(
        "/agents",
        params={"agent": agent, "version": "9.9.9"},
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    (item,) = response.json()["items"]
    assert item["name"] == agent
    assert item["harness_versions"] is None


async def test_agy_offers_its_cataloged_github_releases_newest_first(
    client: httpx.AsyncClient, api_app, session: AsyncSession, users: dict[str, str]
) -> None:
    """Harbor's agy installer pins a release since harbor-patches #17, so a round
    recorded at 1.1.28 can be completed at 1.1.28."""
    _enable_harness_versions(api_app)
    await _catalog_releases(
        session, "antigravity-cli", [("1.2.14", 1, False), ("1.1.28", 22, False)]
    )

    items = await _roster_items(client, users["contributor"])

    versions = items["antigravity-cli"]["harness_versions"]
    assert versions["versions"] == ["1.2.14", "1.1.28"]
    assert versions["newest_version"] == "1.2.14"


async def test_cursor_offers_its_cataloged_lab_versions_newest_first(
    client: httpx.AsyncClient, api_app, session: AsyncSession, users: dict[str, str]
) -> None:
    """A cataloged Cursor lab version is offered, newest first."""
    _enable_harness_versions(api_app)
    await _catalog_releases(
        session,
        "cursor-cli",
        [("2026.11.13-eacade1", 1, False), ("2026.11.01-aaaaaaa", 13, False)],
    )

    items = await _roster_items(client, users["contributor"])

    versions = items["cursor-cli"]["harness_versions"]
    assert versions["versions"] == ["2026.11.13-eacade1", "2026.11.01-aaaaaaa"]
    assert versions["newest_version"] == "2026.11.13-eacade1"


async def test_a_release_row_with_no_catalog_rows_has_an_empty_list(
    client: httpx.AsyncClient, api_app, session: AsyncSession, users: dict[str, str]
) -> None:
    _enable_harness_versions(api_app)

    items = await _roster_items(client, users["contributor"])

    assert items["gemini-cli"]["harness_versions"] == {
        "versions": [],
        "newest_version": None,
        "synced_at": None,
    }


async def test_versions_stay_hidden_while_the_feature_is_off(
    client: httpx.AsyncClient, api_app, session: AsyncSession, users: dict[str, str]
) -> None:
    await _catalog_releases(session, "codex", [("0.156.1", 1, False)])

    items = await _roster_items(client, users["contributor"])

    assert all(row["harness_versions"] is None for row in items.values())


#: `codex debug models` from codex-cli 0.159.2 against the principal's
#: subscription (2026-09-30), trimmed to the fields the reader parses.
_CODEX_CLI_MODELS = json.loads(
    (
        Path(__file__).resolve().parents[3]
        / "packages/ge-core/tests/fixtures/codex-debug-models-0.159.2.json"
    ).read_text()
)


async def _register_codex_key_and_subscription(
    client: httpx.AsyncClient, users: dict[str, str]
) -> tuple[str, str]:
    subscription = await _register(
        client,
        users,
        provider="openai",
        kind="oauth_subscription",
        label="main_sub",
        secret=json.dumps(
            {
                "tokens": {
                    "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                    "refresh_token": "rt_" + "Wx5pQr8" * 6,
                }
            }
        ),
    )
    key = await _register(
        client,
        users,
        provider="openai",
        kind="api_key",
        label="openai_api_key",
        secret="sk-proj-" + "A1b2C3d" * 7,
    )
    return subscription, key


def _codex_cli_listed() -> list[str]:
    return [m["slug"] for m in _CODEX_CLI_MODELS["models"] if m["visibility"] == "list"]


async def test_a_codex_subscription_choice_lists_its_cli_models_not_the_api_keys(
    api_app,
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
) -> None:
    """2026-09-30: a subscription beside an OpenAI key borrowed the key's `/v1/models`;
    each choice now shows the list its own sign-in got from the CLI."""
    from ge_api.testing import seed_cli_listing

    subscription, key = await _register_codex_key_and_subscription(client, users)
    await seed_cli_listing(
        session,
        subscription,
        harness="codex",
        version="0.159.3",
        slugs=_codex_cli_listed(),
    )
    await seed_cli_listing(
        session,
        key,
        harness="codex",
        version="0.159.3",
        slugs=["gpt-5.4-mini", "gpt-5.5"],
    )

    # Neither is the default, so the page names both to read their lists (#1784).
    response = await client.get(
        "/agents",
        params={"credential": [subscription, key]},
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    codex = next(e for e in response.json()["items"] if e["name"] == "codex")
    by_id = {c["credential_id"]: c for c in codex["credential_choices"]}
    assert by_id[subscription]["model_catalog"]["choices"] == [
        f"openai/{slug}" for slug in _codex_cli_listed()
    ]
    assert "openai/gpt-5.4-mini" not in by_id[subscription]["model_catalog"]["choices"]
    assert "openai/gpt-5.4-mini" in by_id[key]["model_catalog"]["choices"]


def test_the_api_refreshes_provider_model_lists_on_the_shared_window() -> None:
    """2026-09-30: `catalog_refresh_days=7` kept a direct-API list a week old."""
    from ge_api.settings import ApiSettings
    from ge_core.ports.model_gateway import MODEL_LIST_REFRESH_SECONDS

    assert ApiSettings().catalog_refresh_seconds == MODEL_LIST_REFRESH_SECONDS


def test_own_key_choices_keep_openrouters_bare_ids() -> None:
    """Review of the own-key branch (P2): an OpenRouter own-key route offered
    `openrouter/<id>`, which `ModelTarget` refuses; it offers the bare id now."""
    from ge_api.schemas import AgentModelCatalogRead, ModelCatalogState
    from ge_api.services.agents import _own_key_choices

    catalog = AgentModelCatalogRead(
        state=ModelCatalogState.GATEWAY_PROVEN,
        choices=["openrouter/anthropic/claude-haiku-5.5", "anthropic/claude-haiku-5-5"],
    )

    assert _own_key_choices(catalog).choices == [
        "anthropic/claude-haiku-5.5",
        "anthropic/claude-haiku-5-5",
    ]


def test_harbors_gemini_provider_is_our_google_credential_provider() -> None:
    """Harbor 0.25 names Google's API `gemini`; the roster still finds our provider."""
    from ge_api.adapters import harbor_roster

    assert harbor_roster._provider("gemini") is CredentialProvider.GOOGLE
    assert harbor_roster._provider("google") is CredentialProvider.GOOGLE
    assert harbor_roster._provider("no-such-provider") is None
    by_name = {d.name: d for d in harbor_roster.load_native_agent_definitions()}
    assert by_name["gemini-cli"].credential_provider is CredentialProvider.GOOGLE


def test_an_annotated_provider_outranks_the_default_harbor_declares() -> None:
    """Harbor 0.25 declares `gemini` for agy; ours is its own sign-in provider."""
    from ge_api.adapters import harbor_roster

    by_name = {d.name: d for d in harbor_roster.load_native_agent_definitions()}
    agy = by_name["antigravity-cli"]
    assert agy.model_connection.default_provider == "gemini"
    assert agy.credential_provider is CredentialProvider.ANTIGRAVITY
    assert by_name["grok-build"].credential_provider is CredentialProvider.XAI
    cursor = by_name["cursor-cli"]
    assert cursor.credential_provider is CredentialProvider.CURSOR
    assert cursor.credential_kinds == (
        CredentialKind.OAUTH_SUBSCRIPTION,
        CredentialKind.API_KEY,
    )
