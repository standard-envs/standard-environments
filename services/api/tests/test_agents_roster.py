"""Credential-derived Harbor roster (ticket 102).

The roster is deliberately tested against the pinned Harbor package.  A copied
list can have excellent unit coverage while drifting from the executable that
actually launches trials, which is precisely the failure this endpoint exists
to prevent.
"""

from __future__ import annotations

import builtins
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from ge_api.main import create_app
from ge_api.routers import agents as agents_router
from ge_api.services import agents as agents_service
from ge_api.services import model_catalogs as catalogs_service
from ge_api.testing import InertOpenRouterGateway as _NoOpenRouterGateway
from ge_api.testing import as_user
from ge_core.adapters.model_catalogs import build_model_catalog_service
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)

# Pre-load Harbor's LiteLLM module at collection so the one-time import is not
# charged to the first roster discovery test.
with local_litellm_model_cost_map():
    import harbor.llms.litellm_config as _harbor_litellm_config  # noqa: F401


class _FakeSecretStore:
    async def get(self, ref: str) -> str:
        del ref
        return "fake-key"


def test_gateway_catalog_marks_only_expired_registrations_unavailable() -> None:
    from ge_api.services.agent_catalog_reads import _platform_gateway_catalog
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
    from ge_api.services.agent_catalog_reads import _live_catalog

    catalog = _listed_catalog(CredentialProvider.CHEAPERINFERENCE, 332)
    read = _live_catalog(catalog, list(catalog.models))

    assert len(read.choices) == len(read.models or []) == read.provider_total == 332
    assert read.truncated is False


def test_openrouter_keeps_its_searchable_page() -> None:
    """Search reaches OpenRouter's rows past the page, so its list stays bounded."""
    from ge_api.services.agent_catalog_reads import _live_catalog

    catalog = _listed_catalog(CredentialProvider.OPENROUTER, 452)
    read = _live_catalog(catalog, list(catalog.models))

    assert len(read.choices) == len(read.models or []) == 200
    assert read.provider_total == 452
    assert read.truncated is True


def test_gateway_page_holds_every_registration_and_openrouters_own_page() -> None:
    """The picker lists sources from embedded rows, so registrations never crowd
    OpenRouter out: a source with no embedded row would vanish from it."""
    from ge_api.services.agent_catalog_reads import _platform_gateway_catalog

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


async def test_revoked_openrouter_credential_clears_satisfying_identity(
    monkeypatch,
) -> None:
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


def test_agents_openapi_contract_is_a_page() -> None:
    app = FastAPI()
    app.include_router(agents_router.router)
    operation = app.openapi()["paths"]["/agents"]["get"]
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

    from ge_cli_core.models import model_providers
    from ge_core.harbor.provider_support import harness_credential_kinds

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
    expected = (*kinds, CredentialKind.API_PROXY) if harness == "grok-build" else kinds
    assert harness_credential_kinds(harness, provider) == expected


def test_grok_build_takes_an_xai_session_or_cli_proxy() -> None:
    """Grok accepts a login or CLI proxy, but no direct xAI API key."""
    from ge_api.adapters.harbor_roster import credential_requirement_for_agent
    from ge_core.models.credential import CredentialKind, CredentialProvider

    assert credential_requirement_for_agent("grok-build") == (
        CredentialProvider.XAI,
        frozenset({CredentialKind.OAUTH_SUBSCRIPTION, CredentialKind.API_PROXY}),
    )


#: 192: a real recorded `GET /v1/models` response, obtained with the Claude
#: Code OAuth token -- 11 models; extra fields are ignored by the parser.
_ANTHROPIC_OAUTH_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/anthropic-v1-models-oauth-2026-09-08.json"
)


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
    from ge_cli_core.models.model_providers import (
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
    from ge_cli_core.models.model_providers import ModelSurface, providers_for_surface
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


async def test_several_openrouter_keys_without_a_default_offer_a_choice(
    monkeypatch,
) -> None:
    """Devin (PR 379 r5): two usable OpenRouter keys and no default used to leave
    the agent unavailable; now the caller picks one and each choice carries the
    public catalog filtered through the pinned Harbor route."""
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


def _openrouter_key(n: int, **more):
    """A saved key, shaped like a `UserCredential` row."""
    fields = {
        "credential_id": UUID(int=n),
        "label": f"key_{n}",
        "user_id": "contributor",
        "provider": CredentialProvider.OPENROUTER,
        "kind": CredentialKind.API_KEY,
        "secret_ref": "opaque-ref",
        "expires_at": None,
        "revoked_at": None,
        "is_default": False,
        "last_used_at": None,
        "created_at": datetime(2026, 9, n, tzinfo=UTC),
    }
    return SimpleNamespace(**{**fields, **more})


async def _roster_row(
    monkeypatch, name: str, keys, *, listed=("openai/gpt-4.1",), health=None, **read
):
    """One pinned Harbor harness's row, over a served OpenRouter list of `listed`."""
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
    )

    observed = datetime.now(UTC)
    catalog = ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=None,
        endpoint="https://openrouter.example/api/v1",
        freshness=CatalogFreshness.FRESH,
        models=tuple(
            CatalogModel(
                provider_model_id=model,
                harbor_model_name=f"openrouter/{model}",
                display_name=model,
            )
            for model in listed
        ),
        observed_at=observed,
        fresh_until=observed + timedelta(seconds=300),
        stale_until=observed + timedelta(seconds=1800),
        provider_total=len(listed),
    )

    class Session:
        """A session whose only call is the refresh after a model list read."""

        async def refresh(self, ref) -> None:
            """Nothing to reload."""

    class Gateway:
        """OpenRouter, serving the one list."""

        async def list_models(self, credential_ref, freshness):
            """The served list, whatever key asks."""
            return catalog

    async def saved(session, user_id):
        """The caller's saved keys."""
        return keys

    monkeypatch.setattr(agents_service, "list_credentials", saved)
    for module in (agents_service, catalogs_service):
        monkeypatch.setattr(
            module,
            "credential_health",
            health or (lambda ref: CredentialHealth.VALID),
        )
    (row,) = await agents_service.list_agent_roster(
        Session(),
        user_id="contributor",
        catalogs=build_model_catalog_service(Gateway()),
        only=name,
        **read,
    )
    return row


@pytest.mark.parametrize("name", ["grok-build", "junie"])
async def test_openrouter_keys_are_choices_for_a_harness_that_signs_in_elsewhere(
    monkeypatch, name
) -> None:
    """STA-1471: with several keys and no default the row asked for a pick and
    offered no key, so the picker listed no model."""
    keys = [_openrouter_key(4), _openrouter_key(5)]

    row = await _roster_row(
        monkeypatch,
        name,
        keys,
        credential_ids=frozenset(key.credential_id for key in keys),
    )

    assert row.credential_choice_required is True
    assert row.satisfying_credential_id is None
    assert [(c.label, c.preferred) for c in row.credential_choices] == [
        ("key_5", False),
        ("key_4", False),
    ]
    for choice in row.credential_choices:
        assert choice.model_catalog.choices == ["openrouter/openai/gpt-4.1"]
    # A list is read for the keys the page names (#1784).
    unnamed = await _roster_row(monkeypatch, name, keys)
    assert [c.model_catalog.choices for c in unnamed.credential_choices] == [[], []]


@pytest.mark.parametrize("name", ["grok-build", "junie"])
@pytest.mark.parametrize(
    "keys",
    [
        [_openrouter_key(4)],
        [_openrouter_key(4), _openrouter_key(5, is_default=True)],
    ],
    ids=["one key", "a default among two"],
)
async def test_one_key_or_a_default_needs_no_pick(monkeypatch, name, keys) -> None:
    """The row still names the one key it will use, as before the pick was offered."""
    row = await _roster_row(monkeypatch, name, keys)

    assert row.credential_choice_required is False
    assert row.satisfying_credential_id == keys[-1].credential_id
    assert row.credential_choices == []
    assert row.model_catalog.choices == ["openrouter/openai/gpt-4.1"]


@pytest.mark.parametrize("count", [1, 2])
async def test_a_plugin_pick_offers_grok_build_no_openrouter_key(
    monkeypatch, count
) -> None:
    """STA-1471: saving refuses the key, so the card must not offer it or its models."""
    keys = [_openrouter_key(n) for n in range(1, count + 1)]

    row = await _roster_row(monkeypatch, "grok-build", keys, plugin_picks=True)

    assert row.credential_provider is CredentialProvider.XAI
    assert row.credential_choices == []
    assert row.satisfying_credential_id is None
    assert row.model_catalog.choices == []


@pytest.mark.parametrize(
    "name",
    ["codex", "claude-code", "opencode", "pi", "langgraph", "antigravity-cli"],
)
async def test_a_plugin_read_offers_no_pinned_cli_an_openrouter_key_directly(
    monkeypatch, name
) -> None:
    """STA-1471: a plugin takes the key only through the gateway, whatever Harbor
    declares for a trial of that harness."""
    monkeypatch.setattr(agents_service, "routes_openrouter_model", lambda *_: True)
    keys = [_openrouter_key(4), _openrouter_key(5)]

    row = await _roster_row(monkeypatch, name, keys, plugin_picks=True)

    assert row.credential_choice_required is False
    assert row.credential_choices == []
    assert row.satisfying_credential_id is None


async def test_a_sign_in_stays_a_choice_beside_the_openrouter_keys(monkeypatch) -> None:
    """STA-1471: the added keys join the harness's own sign-in, never replace it."""
    sign_in = _openrouter_key(
        1,
        label="xai_sign_in",
        provider=CredentialProvider.XAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        is_default=True,
    )
    keys = [sign_in, _openrouter_key(4), _openrouter_key(5)]

    row = await _roster_row(monkeypatch, "grok-build", keys, include_models=False)

    assert [(c.label, c.preferred) for c in row.credential_choices] == [
        ("xai_sign_in", True),
        ("key_5", False),
        ("key_4", False),
    ]
    # STA-1482: the default sign-in is the pick; no key is.
    assert row.satisfying_credential_id == sign_in.credential_id


def _xai_sign_in(**more):
    """A saved xAI sign-in, default unless a case says otherwise."""
    fields = {
        "label": "xai_sign_in",
        "provider": CredentialProvider.XAI,
        "kind": CredentialKind.OAUTH_SUBSCRIPTION,
        "is_default": True,
    }
    return _openrouter_key(1, **{**fields, **more})


@pytest.mark.parametrize(
    ("keys", "preferred_keys"),
    [
        ([_openrouter_key(4)], [("key_4", True)]),
        (
            [_openrouter_key(4), _openrouter_key(5)],
            [("key_5", False), ("key_4", False)],
        ),
        (
            [_openrouter_key(4, is_default=True), _openrouter_key(5)],
            [("key_5", False), ("key_4", True)],
        ),
    ],
    ids=["one key", "two keys", "two keys, one default"],
)
async def test_a_default_sign_in_wins_over_saved_openrouter_keys(
    monkeypatch, keys, preferred_keys
) -> None:
    """STA-1482: a saved key was picked, or a pick asked, over the default sign-in."""
    sign_in = _xai_sign_in()

    row = await _roster_row(
        monkeypatch, "grok-build", [sign_in, *keys], include_models=False
    )

    assert row.credential_provider is CredentialProvider.XAI
    assert row.satisfying_credential_id == sign_in.credential_id
    assert row.credential_choice_required is False
    assert [(c.label, c.preferred) for c in row.credential_choices] == [
        ("xai_sign_in", True),
        *preferred_keys,
    ]


@pytest.mark.parametrize(
    ("sign_ins", "keys", "picked", "asks"),
    [
        ([], [_openrouter_key(4)], 4, False),
        ([], [_openrouter_key(4), _openrouter_key(5)], None, True),
        (
            [_xai_sign_in(revoked_at=datetime(2026, 9, 2, tzinfo=UTC))],
            [_openrouter_key(4)],
            4,
            False,
        ),
    ],
    ids=["no sign-in, one key", "no sign-in, two keys", "a revoked sign-in"],
)
async def test_with_no_xai_credential_to_run_on_the_openrouter_keys_lead(
    monkeypatch, sign_ins, keys, picked, asks
) -> None:
    """STA-1482: a revoked sign-in does not move the row off the saved keys."""

    def health(credential):
        """Revoked rows are not runnable."""
        return (
            CredentialHealth.REVOKED
            if credential.revoked_at
            else CredentialHealth.VALID
        )

    row = await _roster_row(
        monkeypatch,
        "grok-build",
        [*sign_ins, *keys],
        health=health,
        include_models=False,
    )

    assert row.credential_provider is CredentialProvider.OPENROUTER
    assert row.satisfying_credential_id == (UUID(int=picked) if picked else None)
    assert row.credential_choice_required is asks


_PROXY = {"kind": CredentialKind.API_PROXY, "label": "xai_proxy"}


@pytest.mark.parametrize(
    ("own", "picked", "asks"),
    [
        ([_xai_sign_in(is_default=False)], 1, False),
        ([_xai_sign_in(is_default=False, **_PROXY)], 1, False),
        ([_xai_sign_in(**_PROXY)], 1, False),
        (
            [_xai_sign_in(is_default=False), _xai_sign_in(is_default=False, **_PROXY)],
            None,
            True,
        ),
    ],
    ids=[
        "an unmarked sign-in",
        "an unmarked proxy",
        "a default proxy",
        "two, neither marked",
    ],
)
async def test_an_xai_sign_in_or_proxy_comes_before_the_openrouter_keys(
    monkeypatch, own, picked, asks
) -> None:
    """2026-12-24: grok-build runs on its own maker's credential first, unmarked
    or not, and asks between two of them; a saved key stays a choice."""
    own = [
        SimpleNamespace(**{**vars(credential), "credential_id": UUID(int=n)})
        for n, credential in enumerate(own, start=1)
    ]

    row = await _roster_row(
        monkeypatch, "grok-build", [*own, _openrouter_key(4)], include_models=False
    )

    assert row.credential_provider is CredentialProvider.XAI
    assert row.satisfying_credential_id == (UUID(int=picked) if picked else None)
    assert row.credential_choice_required is asks
    assert "key_4" in [choice.label for choice in row.credential_choices]


async def test_a_member_gets_a_gateway_cli_only_with_a_key_it_can_run_on(
    monkeypatch,
) -> None:
    """2026-12-24: a member with no credential saw codex open and Launch on, and
    the server then refused; the owner's key still opens it for the owner."""
    from ge_core.models.agent_roster import AgentAvailability
    from ge_core.ports.model_gateway import CatalogFreshness

    monkeypatch.setattr(
        HarnessRegistryView,
        "retained_platform_litellm_model",
        lambda *_: "cheaperinference/proven",
    )

    async def codex(keys, *, owner: bool, full: bool = False):
        """codex's verdict row for a caller holding `keys`."""
        row = await _roster_row(
            monkeypatch,
            "codex",
            keys,
            owner_keys_routes=owner,
            platform_gateway_available=True,
            cheaperinference_byok_enabled=True,
            include_models=full,
        )
        return row.state

    assert await codex([], owner=False) is AgentAvailability.UNAVAILABLE
    assert await codex([_openrouter_key(4)], owner=False) is AgentAvailability.AVAILABLE
    assert await codex([], owner=True) is AgentAvailability.AVAILABLE

    # A key whose list was read and holds no model opens nothing (local review).
    async def lists_nothing(session, catalogs, credentials, credential_ids):
        """The one saved key, with a fresh list of no models."""
        return [(credentials[0], _listed_catalog(CredentialProvider.OPENROUTER, 0))]

    monkeypatch.setattr(agents_service, "own_key_catalogs", lists_nothing)
    assert (
        await codex([_openrouter_key(4)], owner=False, full=True)
        is AgentAvailability.UNAVAILABLE
    )

    async def list_unread(session, catalogs, credentials, credential_ids):
        """The same key, its list unreadable: the route stays, to say why."""
        listed = _listed_catalog(CredentialProvider.OPENROUTER, 0)
        down = replace(listed, freshness=CatalogFreshness.UNAVAILABLE)
        return [(credentials[0], down)]

    monkeypatch.setattr(agents_service, "own_key_catalogs", list_unread)
    assert (
        await codex([_openrouter_key(4)], owner=False, full=True)
        is AgentAvailability.AVAILABLE
    )


async def test_the_only_sign_in_is_the_pick_where_no_key_is_usable(monkeypatch) -> None:
    """STA-1482: with nothing else to run on, the sign-in needs no mark."""
    sign_in = _xai_sign_in(is_default=False)

    def health(credential):
        """The key has expired."""
        return (
            CredentialHealth.EXPIRED
            if credential.provider is CredentialProvider.OPENROUTER
            else CredentialHealth.VALID
        )

    row = await _roster_row(
        monkeypatch,
        "grok-build",
        [sign_in, _openrouter_key(4)],
        health=health,
        include_models=False,
    )

    assert row.credential_provider is CredentialProvider.XAI
    assert row.satisfying_credential_id == sign_in.credential_id
    assert row.credential_choice_required is False


async def test_the_preferred_key_beside_a_sign_in_comes_with_its_models(
    monkeypatch,
) -> None:
    """STA-1482: a stored OpenRouter target is filled from the key that lists it."""

    async def sign_in_list(selected, *, definition, **_):
        """The sign-in's own stored list, which the database holds."""
        return agents_service.AgentModelCatalogRead(
            state=definition.model_catalog_state, choices=["xai/grok-4"]
        )

    monkeypatch.setattr(agents_service, "_native_catalog_for", sign_in_list)
    keys = [_openrouter_key(4, is_default=True), _openrouter_key(5)]
    listed = ["openrouter/openai/gpt-4.1"]

    row = await _roster_row(monkeypatch, "grok-build", [_xai_sign_in(), *keys])

    assert row.model_catalog.choices == ["xai/grok-4"]
    assert [(c.label, c.model_catalog.choices) for c in row.credential_choices] == [
        ("xai_sign_in", ["xai/grok-4"]),
        ("key_5", []),
        ("key_4", listed),
    ]
    named = await _roster_row(
        monkeypatch,
        "grok-build",
        [_xai_sign_in(), *keys],
        credential_ids=frozenset({keys[1].credential_id}),
    )
    assert [c.model_catalog.choices for c in named.credential_choices][1] == listed


async def test_a_plugin_pick_with_a_sign_in_lists_no_openrouter_key(
    monkeypatch,
) -> None:
    """STA-1482: the keys join a trial's sign-in only, never a saved plugin pick."""
    sign_in = _xai_sign_in()

    row = await _roster_row(
        monkeypatch,
        "grok-build",
        [sign_in, _openrouter_key(4)],
        plugin_picks=True,
        include_models=False,
    )

    assert row.satisfying_credential_id == sign_in.credential_id
    assert [c.label for c in row.credential_choices] == ["xai_sign_in"]


async def test_a_plugin_read_still_offers_the_keys_of_a_harness_no_plugin_runs(
    monkeypatch,
) -> None:
    """STA-1471: junie has no pinned CLI, so a plugin read judges it as a trial does."""
    keys = [_openrouter_key(4), _openrouter_key(5)]

    row = await _roster_row(monkeypatch, "junie", keys, plugin_picks=True)

    assert row.credential_provider is CredentialProvider.OPENROUTER
    assert [c.label for c in row.credential_choices] == ["key_5", "key_4"]


_LISTED = ("a/unrouted", "b/first", "c/later")
_ROUTED = ["openrouter/b/first", "openrouter/c/later"]
_BOTH_ROUTES = pytest.mark.parametrize(
    "keys",
    [[_openrouter_key(4)], [_openrouter_key(4), _openrouter_key(5)]],
    ids=["one key", "two keys, no default"],
)


def _routes_only(monkeypatch, fits) -> list[str]:
    """Route the path probe and `fits`; returns each listed model asked about."""
    asked: list[str] = []

    def routes(definition, name: str) -> bool:
        """Whether pinned Harbor routes `name`, as this test says."""
        if name == "openrouter/__ge_catalog_probe__":
            return True
        asked.append(name)
        return name in fits

    monkeypatch.setattr(agents_service, "routes_openrouter_model", routes)
    return asked


@_BOTH_ROUTES
async def test_a_list_with_no_models_stops_at_the_first_that_routes(
    monkeypatch, keys
) -> None:
    """STA-1492: each harness's whole model list was built, then dropped."""
    from ge_core.models.agent_roster import AgentAvailability

    asked = _routes_only(monkeypatch, _ROUTED)

    row = await _roster_row(
        monkeypatch, "grok-build", keys, listed=_LISTED, include_models=False
    )

    assert asked == ["openrouter/a/unrouted", "openrouter/b/first"]
    assert row.state is AgentAvailability.AVAILABLE
    assert row.model_catalog.choices == []


@pytest.mark.parametrize(
    ("keys", "reason"),
    [
        ([_openrouter_key(4)], "No model in the served OpenRouter snapshot routes"),
        (
            [_openrouter_key(4), _openrouter_key(5)],
            "More than one usable openrouter credential and no default",
        ),
    ],
    ids=["one key", "two keys, no default"],
)
async def test_a_list_with_no_models_keeps_the_reason_when_none_routes(
    monkeypatch, keys, reason
) -> None:
    """Every model is asked before the harness is refused."""
    from ge_core.models.agent_roster import AgentAvailability

    asked = _routes_only(monkeypatch, [])

    row = await _roster_row(
        monkeypatch, "grok-build", keys, listed=_LISTED, include_models=False
    )

    assert asked == [f"openrouter/{model}" for model in _LISTED]
    assert row.state is AgentAvailability.UNAVAILABLE
    assert row.reason.startswith(reason)


@_BOTH_ROUTES
async def test_a_read_with_models_lists_every_one_that_routes(
    monkeypatch, keys
) -> None:
    """The early stop is for a list with no models only."""
    _routes_only(monkeypatch, _ROUTED)

    row = await _roster_row(
        monkeypatch,
        "grok-build",
        keys,
        listed=_LISTED,
        credential_ids=frozenset(key.credential_id for key in keys),
    )

    lists = [choice.model_catalog.choices for choice in row.credential_choices]
    assert (lists or [row.model_catalog.choices]) == [_ROUTED] * len(keys)


def test_roster_launch_options_degrade_with_the_definition(monkeypatch) -> None:
    """Codex (PR 387): a degraded definition skips option discovery, and a loader
    failure yields no options instead of turning `/agents` into a 500."""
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


def test_only_a_plugin_picks_roster_lists_opencodes_effort_levels() -> None:
    """A plugin card reads the pinned row's levels; the run form lists none."""
    from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition

    opencode = NativeAgentDefinition(
        name="opencode",
        credential_provider=None,
        credential_kinds=(),
        model_catalog_state=ModelCatalogState.RUNTIME_DEFAULT,
    )
    listed = {
        picks: {
            option.name: option.choices
            for option in agents_service._launch_options(opencode, plugin_picks=picks)
        }
        for picks in (False, True)
    }

    assert "reasoning_effort" not in listed[False]
    assert listed[True]["reasoning_effort"] == ["low", "medium", "high", "xhigh", "max"]


def test_the_api_refreshes_provider_model_lists_on_the_shared_window() -> None:
    """2026-09-30: `catalog_refresh_days=7` kept a direct-API list a week old."""
    from ge_api.settings import ApiSettings
    from ge_core.ports.model_gateway import MODEL_LIST_REFRESH_SECONDS

    assert ApiSettings().catalog_refresh_seconds == MODEL_LIST_REFRESH_SECONDS


def test_own_key_choices_keep_openrouters_bare_ids() -> None:
    """Review of the own-key branch (P2): an OpenRouter own-key route offered
    `openrouter/<id>`, which `ModelTarget` refuses; it offers the bare id now."""
    from ge_api.schemas import AgentModelCatalogRead, ModelCatalogState
    from ge_api.services.agent_catalog_reads import _own_key_choices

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
    from ge_core.harbor.provider_support import credential_provider_named

    assert credential_provider_named("gemini") is CredentialProvider.GOOGLE
    assert credential_provider_named("google") is CredentialProvider.GOOGLE
    assert credential_provider_named("no-such-provider") is None
    by_name = {d.name: d for d in harbor_roster.load_native_agent_definitions()}
    assert by_name["gemini-cli"].credential_provider is CredentialProvider.GOOGLE


@pytest.mark.parametrize("name", ["copilot-sdk", "deepseek-harness", "zcode"])
def test_a_harness_our_row_blocks_takes_no_saved_key(name: str) -> None:
    """Harbor's default provider (zcode's is OpenAI) never opens a harness whose row
    accepts none; one whose row accepts it keeps its own key."""
    from ge_api.adapters.harbor_roster import (
        credential_requirement_for_agent,
        load_native_agent_definitions,
    )

    definitions = {item.name: item for item in load_native_agent_definitions()}

    assert credential_requirement_for_agent(name, definitions=definitions) is None
    assert definitions["gemini-cli"].credential_provider is CredentialProvider.GOOGLE
    assert definitions["cursor-cli"].credential_provider is CredentialProvider.CURSOR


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


@pytest.mark.parametrize("include_models", [False, True])
async def test_a_full_row_lists_the_proxies_a_launch_takes_by_name(
    monkeypatch, include_models
) -> None:
    """A Claude Code seat may run on a DeepSeek proxy, which the shared picker hides."""
    from credential_vault_support import stored_key

    def proxy(provider: CredentialProvider, model: str):
        """A saved proxy with the model its discovery recorded."""
        return stored_key(
            provider,
            CredentialKind.API_PROXY,
            secret_ref="test-key",
            proxy_url="https://proxy.example",
            proxy_models=[model],
        )

    anthropic = proxy(CredentialProvider.ANTHROPIC, "claude-haiku-5-5")
    deepseek = proxy(CredentialProvider.DEEPSEEK, "deepseek-flash")

    async def named(harness: str, **read):
        """The logins one harness's row offers, and those it lists by name."""
        row = await _roster_row(
            monkeypatch,
            harness,
            [anthropic, deepseek],
            include_models=include_models,
            **read,
        )
        offered = {c.credential_id for c in row.credential_choices}
        return offered, {
            c.credential_id: c.model_catalog.choices for c in row.named_proxies
        }

    offered, by_name = await named("claude-code")
    assert offered == {anthropic.credential_id}
    # Only a row read in full carries them, and a read that names one brings its models.
    assert by_name == ({deepseek.credential_id: []} if include_models else {})
    picked = frozenset({deepseek.credential_id})
    _, by_name = await named("claude-code", credential_ids=picked)
    listed = {deepseek.credential_id: ["deepseek/deepseek-flash"]}
    assert by_name == (listed if include_models else {})
    # Pi's shared picker offers both, so neither is listed twice.
    offered, by_name = await named("pi")
    assert offered == {anthropic.credential_id, deepseek.credential_id}
    assert by_name == {}
    # A plugin saves its pick under its own, narrower rule.
    assert (await named("claude-code", plugin_picks=True))[1] == {}
