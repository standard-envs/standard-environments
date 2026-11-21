"""/judges/models and the agent roster serve ONE catalog (138.A acceptance)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import NoReturn

import httpx
import pytest
from test_agents_roster import _register
from test_credential_models_api import (
    _recorded_catalog_now,
    _register_cheaperinference_credential,
    _service_with_real_cheaperinference,
)

from ge_api.routers.judges import OWN_KEY_JUDGE_OFF_REASON
from ge_api.testing import as_user
from ge_core.models.model_providers import (
    MODEL_PROVIDERS,
    CatalogSource,
    JudgeSelector,
    ModelSurface,
)
from ge_core.models.model_shapes import OWN_KEY_JUDGE_WRAPPER


async def test_judges_endpoint_serves_every_judge_row_with_metadata(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    response = await client.get("/judges/models", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    sources = {row["id"]: row for row in response.json()["sources"]}
    expected = {
        provider.id: provider
        for provider in MODEL_PROVIDERS.values()
        if provider.serves(ModelSurface.JUDGE)
    }
    assert set(sources) == set(expected)
    for provider_id, provider in expected.items():
        row = sources[provider_id]
        assert row["label"] == provider.label
        assert row["credential_provider"] == provider.credential_provider.value
        assert row["access_mode"] == provider.access_mode.value
        assert row["judge_selector"] == provider.judge_selector.value
        assert row["credential_required"] is (
            bool(provider.credential_kinds) and not provider.judge_via_platform_gateway
        )
        assert row["judge_route_prefix"] == (
            provider.judge_route_prefix
            if provider.judge_selector is JudgeSelector.PROVIDER_ROUTE
            else None
        )
        # A row with only the own-key route cannot run with this suite's gateway off.
        assert row["disabled_reason"] == (
            OWN_KEY_JUDGE_OFF_REASON
            if provider.judge_route_wrapper == OWN_KEY_JUDGE_WRAPPER
            else provider.disabled_reason
        )
        # Every judge but a self-hosted endpoint names the selector carrying its level.
        assert (provider.judge_effort_env is None) is (provider.id == "self-hosted")
        assert row["effort_selector"] == provider.judge_effort_env
        # agy's slugs carry their own tier, so a slug listing none takes no level.
        assert row["effort_values"] == (
            [] if provider.id == "agy" else sorted(provider.judge_effort_values)
        )
        assert row["default_effort"] == (
            "medium" if provider.judge_effort_env else None
        )
        if provider.catalog_source is CatalogSource.FROZEN_PROBED:
            assert {model["slug"] for model in row["models"]} == provider.model_values
            assert row["state"] == "static"
    # No credentials here: the live CLI enumeration is SKIPPED, never spawned
    # for a caller who cannot launch it (Devin, PR 103).
    assert sources["codex"]["state"] == "unavailable"
    assert sources["codex"]["reason"] == "credential_unusable"


async def test_judges_and_roster_serve_the_same_codex_catalog(
    api_app, client: httpx.AsyncClient, session, users: dict[str, str]
) -> None:
    """The parity acceptance: one stored list, both surfaces, same models."""
    from ge_api.testing import seed_cli_listing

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
                    "refresh_token": "rt_" + "Qk9Xw2z" * 6,
                }
            }
        ),
    )
    slugs = ["gpt-5.6-sol", "gpt-5.4"]
    await seed_cli_listing(
        session,
        credential_id,
        harness="codex",
        version="0.159.3",
        slugs=[("gpt-5.6-sol", ["low", "ultra"], "low"), "gpt-5.4"],
    )

    judges = await client.get("/judges/models", headers=as_user(users["contributor"]))
    roster = await client.get("/agents", headers=as_user(users["contributor"]))

    assert judges.status_code == 200, judges.text
    assert roster.status_code == 200, roster.text
    codex_judge = next(row for row in judges.json()["sources"] if row["id"] == "codex")
    assert codex_judge["state"] == "live"
    assert [model["slug"] for model in codex_judge["models"]] == slugs
    assert codex_judge["models"][0] == {
        "slug": "gpt-5.6-sol",
        "efforts": ["low", "ultra"],
        "default_effort": "low",
    }
    assert codex_judge["judge_selector"] == JudgeSelector.CLI_NAME.value

    codex_run = next(row for row in roster.json()["items"] if row["name"] == "codex")
    assert codex_run["satisfying_credential_id"] == credential_id
    # Same stored list, run-side spelled in Harbor's provider/slug shape.
    row = MODEL_PROVIDERS["codex"]
    assert codex_run["model_catalog"]["choices"] == [
        row.harbor_model_name(slug) for slug in slugs
    ]


async def test_claude_oauth_judge_serves_the_live_cli_catalog(
    api_app, client: httpx.AsyncClient, session, users: dict[str, str]
) -> None:
    from ge_api.testing import seed_cli_listing

    credential_id = await _register(
        client,
        users,
        provider="anthropic",
        kind="oauth_subscription",
        label="claude_subscription",
        secret="sk-ant-oat01-" + "A9x_Kd3" * 8,
    )
    await seed_cli_listing(
        session,
        credential_id,
        harness="claude-code",
        version="*",
        slugs=["sonnet", "haiku", "fable", "fable[1m]"],
    )

    response = await client.get("/judges/models", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    claude = next(
        source for source in response.json()["sources"] if source["id"] == "claude-code"
    )
    assert claude["state"] == "live"
    assert [model["slug"] for model in claude["models"]] == [
        "sonnet",
        "haiku",
        "fable",
        "fable[1m]",
    ]


async def test_a_selected_judge_subscription_lists_past_a_refused_sibling_key(
    api_app, client: httpx.AsyncClient, session, users: dict[str, str]
) -> None:
    """The API key is the path's pick; its listing failed (an unscoped
    organization key), and the judge credential picked still shows its own list."""
    from ge_api.testing import seed_cli_listing

    key = await _register(
        client,
        users,
        provider="anthropic",
        kind="api_key",
        label="organization_key",
        secret="sk-ant-api03-" + "K1mZ7pLx" * 8,
    )
    subscription = await _register(
        client,
        users,
        provider="anthropic",
        kind="oauth_subscription",
        label="claude_subscription",
        secret="sk-ant-oat01-" + "A9x_Kd3" * 8,
    )
    await seed_cli_listing(
        session,
        key,
        harness="claude-code",
        version="*",
        slugs=[],
        reason="credential_unusable",
    )
    await seed_cli_listing(
        session,
        subscription,
        harness="claude-code",
        version="*",
        slugs=["claude-sonnet-5"],
    )

    unselected = await client.get(
        "/judges/models", headers=as_user(users["contributor"])
    )
    selected = await client.get(
        "/judges/models",
        params={"credential_id": subscription},
        headers=as_user(users["contributor"]),
    )

    def claude(response: httpx.Response) -> dict:
        assert response.status_code == 200, response.text
        return next(s for s in response.json()["sources"] if s["id"] == "claude-code")

    assert claude(unselected)["reason"] == "credential_unusable"
    assert claude(selected)["state"] == "live"
    assert [m["slug"] for m in claude(selected)["models"]] == ["claude-sonnet-5"]


async def _store_cheaperinference(
    session, *models, gateway_id: str = "http://127.0.0.1:4000"
) -> None:
    """Store *models* as cheaperinference's gateway listing, as the sync does."""
    from datetime import UTC, datetime

    from ge_api.services.platform_catalogs import store_gateway_catalog
    from ge_core.models.credential import CredentialProvider
    from ge_core.ports.model_gateway import CatalogFreshness, ModelCatalog

    await store_gateway_catalog(
        session,
        gateway_id,
        "cheaperinference",
        ModelCatalog(
            provider=CredentialProvider("cheaperinference"),
            credential_id=None,
            endpoint="platform-gateway",
            freshness=CatalogFreshness.FRESH,
            models=models,
            observed_at=datetime.now(UTC),
            fresh_until=None,
            stale_until=None,
            provider_total=len(models),
        ),
    )


def _platform_model(name: str, **fields):
    """One gateway model `cheaperinference/<name>` with *fields* set on it."""
    from ge_core.ports.model_gateway import CatalogModel

    return CatalogModel(
        provider_model_id=f"cheaperinference/{name}",
        harbor_model_name=f"openai/cheaperinference/{name}",
        display_name=name,
        **fields,
    )


async def test_cheaperinference_judge_serves_the_platform_gateway_catalog(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """425 Codex: red before -- the picker listed the caller's own account
    catalog, but the judge grades on the operator's synced platform rows."""
    import dataclasses
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal

    from ge_api.deps import get_model_catalogs
    from ge_core.ports.model_gateway import CatalogUnavailableReason, ModelPrice

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_recorded_catalog_now())

    aged = ModelPrice(
        input_usd_per_token=Decimal("0.000001"),
        output_usd_per_token=Decimal("0.000002"),
        observed_at=datetime.now(UTC) - timedelta(hours=25),
    )
    await _store_cheaperinference(
        session,
        _platform_model("glm-5.3-flash"),
        _platform_model(
            "gpt-4.1-nano", availability_reason=CatalogUnavailableReason.CACHE_EXPIRED
        ),
        # Stored as admissible: listed though its price aged past 24 hours, and
        # refused at launch.
        _platform_model("aged-after-sync", price=aged),
    )
    await _register_cheaperinference_credential(client, users, monkeypatch, api_app)
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        litellm_proxy=SimpleNamespace(base_url="http://127.0.0.1:4000"),
    )
    api_app.dependency_overrides[get_model_catalogs] = lambda: (
        _service_with_real_cheaperinference(respond)
    )
    try:
        response = await client.get(
            "/judges/models", headers=as_user(users["contributor"])
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    source = next(
        row for row in response.json()["sources"] if row["id"] == "cheaperinference"
    )
    assert source["state"] == "live"
    assert source["judge_route_prefix"] == "openai/cheaperinference"
    assert source["credential_required"] is False
    # Only the platform rows the sync marked admissible, never the account list.
    assert [model["slug"] for model in source["models"]] == [
        "glm-5.3-flash",
        "aged-after-sync",
    ]


async def test_judge_picker_reads_only_the_configured_gateway_rows(
    client: httpx.AsyncClient, api_app, session, monkeypatch: pytest.MonkeyPatch, users
) -> None:
    """A judge picker never borrows another gateway's stored models."""
    import dataclasses

    from ge_api.deps import get_model_catalogs

    first = "https://gateway-one.example"
    second = "https://gateway-two.example"
    await _store_cheaperinference(session, _platform_model("first"), gateway_id=first)
    await _store_cheaperinference(session, _platform_model("second"), gateway_id=second)
    await _register_cheaperinference_credential(client, users, monkeypatch, api_app)
    api_app.dependency_overrides[get_model_catalogs] = lambda: (
        _service_with_real_cheaperinference(
            lambda request: httpx.Response(200, json=_recorded_catalog_now())
        )
    )
    try:
        for gateway_id, expected in ((first, "first"), (second, "second")):
            api_app.state.services = dataclasses.replace(
                api_app.state.services,
                litellm_proxy=SimpleNamespace(base_url=gateway_id),
            )
            response = await client.get(
                "/judges/models", headers=as_user(users["contributor"])
            )
            assert response.status_code == 200, response.text
            source = next(
                row
                for row in response.json()["sources"]
                if row["id"] == "cheaperinference"
            )
            assert [model["slug"] for model in source["models"]] == [expected]
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)


async def test_a_platform_billed_judge_is_the_owners_when_identities_are_real(
    client: httpx.AsyncClient,
    api_app,
    session,
    users: dict[str, str],
) -> None:
    import dataclasses

    # A stored row a non-owner's picker must not list: the owner's rows are theirs.
    await _store_cheaperinference(session, _platform_model("glm-5.3-flash"))
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        litellm_proxy=SimpleNamespace(base_url="http://127.0.0.1:4000"),
        settings=api_app.state.services.settings.model_copy(
            update={"environment_name": "dev-hosted"}
        ),
    )

    response = await client.get("/judges/models", headers=as_user(users["dev"]))

    assert response.status_code == 200, response.text
    source = next(
        row for row in response.json()["sources"] if row["id"] == "cheaperinference"
    )
    assert source["models"] == []
    assert "owner" in source["disabled_reason"]


async def test_judge_picker_makes_no_cheaperinference_account_request(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """441: red before -- the picker fetched the caller's account catalog and
    then discarded it for the platform rows."""
    import dataclasses

    from ge_api.deps import get_model_catalogs

    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_recorded_catalog_now())

    await _store_cheaperinference(session, _platform_model("glm-5.3-flash"))
    await _register_cheaperinference_credential(client, users, monkeypatch, api_app)
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        litellm_proxy=SimpleNamespace(base_url="http://127.0.0.1:4000"),
    )
    api_app.dependency_overrides[get_model_catalogs] = lambda: (
        _service_with_real_cheaperinference(respond)
    )
    try:
        response = await client.get(
            "/judges/models", headers=as_user(users["contributor"])
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    source = next(
        row for row in response.json()["sources"] if row["id"] == "cheaperinference"
    )
    assert [model["slug"] for model in source["models"]] == ["glm-5.3-flash"]
    assert [str(request.url) for request in requests] == []


class _UntouchedGateway:
    """A gateway stand-in that records every attribute the code reaches for."""

    def __init__(self) -> None:
        """Start with nothing reached for."""
        self.base_url = "http://127.0.0.1:4000"
        self.reached: list[str] = []

    def __getattr__(self, name: str) -> NoReturn:
        """Record *name*, then fail as a missing attribute does."""
        self.reached.append(name)
        raise AttributeError(name)


async def test_a_configured_gateway_before_its_first_sync_is_unavailable_and_quiet(
    client: httpx.AsyncClient,
    api_app,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """Start-up, a gateway set and no row stored: the picker is unavailable with no
    models, and neither the account catalog nor the gateway is asked."""
    import dataclasses

    from ge_api.deps import get_model_catalogs

    requests: list[httpx.Request] = []
    gateway = _UntouchedGateway()

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the account catalog request and answer with the recorded catalog."""
        requests.append(request)
        return httpx.Response(200, json=_recorded_catalog_now())

    await _register_cheaperinference_credential(client, users, monkeypatch, api_app)
    api_app.state.services = dataclasses.replace(
        api_app.state.services, litellm_proxy=gateway
    )
    api_app.dependency_overrides[get_model_catalogs] = lambda: (
        _service_with_real_cheaperinference(respond)
    )
    try:
        response = await client.get(
            "/judges/models", headers=as_user(users["contributor"])
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    source = next(
        row for row in response.json()["sources"] if row["id"] == "cheaperinference"
    )
    assert source["state"] == "unavailable"
    assert source["models"] == []
    assert [str(request.url) for request in requests] == []
    assert gateway.reached == []


async def test_cheaperinference_judge_is_unavailable_without_a_platform_gateway(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    response = await client.get("/judges/models", headers=as_user(users["contributor"]))

    source = next(
        row for row in response.json()["sources"] if row["id"] == "cheaperinference"
    )
    assert source["state"] == "unavailable"
    assert source["models"] == []


async def test_a_judge_model_is_served_only_the_levels_its_selector_admits(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """DeepSeek's recorded catalog lists `max`, which the routed judge's selector
    refuses, so the launcher is never offered it (review 2026-11-11)."""
    from test_credential_models_api import (
        DEEPSEEK_MODELS_BODY,
        _FakeSecretStore,
        _register_cheaperinference_credential,
        _store_listing,
    )

    from ge_api.deps import get_model_catalogs
    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.adapters.provider_http_catalogs import OpenAICompatibleModelsCatalog

    credential_id = await _register_cheaperinference_credential(
        client, users, monkeypatch, api_app, provider="deepseek"
    )
    source = OpenAICompatibleModelsCatalog(
        MODEL_PROVIDERS["deepseek"],
        _FakeSecretStore(),
        transport=httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(200, content=DEEPSEEK_MODELS_BODY)
            )
        ),
    )
    service = ModelCatalogService({"deepseek": source}, MODEL_PROVIDERS)
    await _store_listing(session, credential_id, service, "deepseek")
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        response = await client.get(
            "/judges/models", headers=as_user(users["contributor"])
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    deepseek = next(r for r in response.json()["sources"] if r["id"] == "deepseek")
    assert deepseek["models"], deepseek
    for model in deepseek["models"]:
        assert model["efforts"] == ["low", "high"]
        assert model["default_effort"] == "high"


def _with_gateway(api_app, *, on: bool, **settings: object) -> None:
    """Turn the deployment's gateway route lifecycle and own-key routing on or off."""
    import dataclasses

    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=object() if on else None,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": on, **settings}
        ),
    )


async def test_api_key_rows_offer_the_gateway_route_for_a_saved_key(
    client: httpx.AsyncClient, api_app, users: dict[str, str]
) -> None:
    """With own-key routing on, each API-key row offers its own-key route prefix."""
    _with_gateway(api_app, on=True)

    response = await client.get("/judges/models", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    sources = {row["id"]: row for row in response.json()["sources"]}
    for provider_id in ("anthropic", "openai", "deepseek"):
        assert sources[provider_id]["credential_kinds"] == ["api_key"]
        assert sources[provider_id]["credential_required"] is True
        assert (
            sources[provider_id]["judge_route_prefix"] == f"openai/byok/{provider_id}"
        )
    assert sources["openrouter"]["own_key_route_prefix"] == "openai/byok/openrouter"
    assert sources["openrouter"]["judge_route_prefix"] == "openrouter"
    assert (
        sources["cheaperinference"]["own_key_route_prefix"]
        == "openai/byok/cheaperinference"
    )
    assert sources["codex"]["own_key_route_prefix"] is None
    assert "google" not in sources


async def test_the_own_key_only_rows_say_why_when_the_gateway_is_off(
    client: httpx.AsyncClient, api_app, users: dict[str, str]
) -> None:
    """With routing off, own-key-only rows are disabled with a reason."""
    _with_gateway(api_app, on=False)

    response = await client.get("/judges/models", headers=as_user(users["contributor"]))

    sources = {row["id"]: row for row in response.json()["sources"]}
    assert "gateway" in sources["anthropic"]["disabled_reason"]
    assert sources["anthropic"]["own_key_route_prefix"] is None
    assert sources["openrouter"]["disabled_reason"] is None


async def test_a_non_owner_with_their_own_key_can_pick_the_platform_billed_row(
    client: httpx.AsyncClient,
    api_app,
    session,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With routing on, a non-owner's own CheaperInference key opens the row."""
    import dataclasses

    # A stored row a non-owner's picker must not list: the owner's rows are theirs.
    await _store_cheaperinference(session, _platform_model("owner-only-model"))
    await _register_cheaperinference_credential(
        client, users, monkeypatch, api_app, user_key="dev"
    )
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        litellm_proxy=SimpleNamespace(base_url="http://127.0.0.1:4000"),
    )
    _with_gateway(api_app, on=True, environment_name="dev-hosted")

    response = await client.get("/judges/models", headers=as_user(users["dev"]))

    assert response.status_code == 200, response.text
    source = next(
        row for row in response.json()["sources"] if row["id"] == "cheaperinference"
    )
    assert source["disabled_reason"] is None
    assert "owner-only-model" not in [model["slug"] for model in source["models"]]


async def test_a_non_owner_key_keeps_the_platform_row_locked_without_own_key_routing(
    client: httpx.AsyncClient,
    api_app,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no own-key route their key cannot grade, so the owner-only lock stays."""
    from ge_api.routers.judges import OWNERS_JUDGE_REASON

    await _register_cheaperinference_credential(
        client, users, monkeypatch, api_app, user_key="dev"
    )
    _with_gateway(api_app, on=False, environment_name="dev-hosted")

    response = await client.get("/judges/models", headers=as_user(users["dev"]))

    assert response.status_code == 200, response.text
    source = next(
        row for row in response.json()["sources"] if row["id"] == "cheaperinference"
    )
    assert source["own_key_route_prefix"] is None
    assert source["disabled_reason"] == OWNERS_JUDGE_REASON


def test_cheaperinference_judge_route_is_an_approved_selector_shape() -> None:
    """The REWARDKIT_JUDGE value the web picker builds from `judge_route_prefix`
    plus a catalog slug is exactly the shape the job_env CHECK admits."""
    from ge_core.models import job_env

    provider = MODEL_PROVIDERS["cheaperinference"]
    value = f"{provider.judge_route_prefix}/glm-5.3-flash"
    assert value == "openai/cheaperinference/glm-5.3-flash"
    assert job_env.is_approved_job_env_selector("REWARDKIT_JUDGE", value)
    assert job_env.judge_provider_for_selector(value) is provider
    # A self-hosted alias never resolves to cheaperinference, and vice versa:
    # both share the `openai/` outer prefix, so the shapes must stay disjoint.
    assert (
        job_env.judge_provider_for_selector("openai/sh-deadbeef-qwen2.5-coder")
        is MODEL_PROVIDERS["self-hosted"]
    )
    assert not job_env.is_approved_job_env_selector(
        "REWARDKIT_JUDGE", "openai/cheaperinference/sk-leak"
    )
    assert not job_env.is_approved_job_env_selector(
        "REWARDKIT_JUDGE", "cheaperinference/glm-5.3-flash"
    )


async def test_a_picked_codex_judge_subscription_lists_its_cli_models(
    api_app, client: httpx.AsyncClient, session, users: dict[str, str]
) -> None:
    """2026-09-30 review: the judge picker kept a subscription on the OpenAI key's
    `/v1/models` list; a picked subscription shows the list its CLI gave it."""
    from test_agents_roster import (
        _codex_cli_listed,
        _register_codex_key_and_subscription,
    )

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
        session, key, harness="codex", version="0.159.3", slugs=["gpt-5.4-mini"]
    )

    response = await client.get(
        "/judges/models",
        params={"credential_id": subscription},
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    codex = next(s for s in response.json()["sources"] if s["id"] == "codex")
    assert [m["slug"] for m in codex["models"]] == _codex_cli_listed()
