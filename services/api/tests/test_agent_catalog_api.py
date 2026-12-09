from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from ge_api import deps
from ge_api.deps import get_current_user
from ge_api.routers import agents
from ge_api.schemas import (
    AgentCatalogModelRead,
    AgentModelCatalogRead,
    AgentRosterRead,
    HarnessRoutingRead,
)
from ge_api.services import agent_catalog as catalog_service
from ge_api.services import agents as agents_service
from ge_api.services.agent_catalog import list_agent_catalog
from ge_api.services.harness_releases import (
    HarnessSyncOutcome,
    HarnessSyncReport,
    UncatalogedHarnessVersion,
)
from ge_api.services.model_catalogs import ListingVersionRefused
from ge_core.agent_catalog import load_agent_catalog
from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal, Role
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    ModelCatalog,
    ModelPrice,
)


@pytest.fixture
def native_catalog_rows(monkeypatch: pytest.MonkeyPatch) -> list[NativeAgentDefinition]:
    """Supply discovered native and direct agents to the catalog merge."""
    rows = [
        NativeAgentDefinition("nop", None, (), ModelCatalogState.UNKNOWN),
        NativeAgentDefinition("oracle", None, (), ModelCatalogState.UNKNOWN),
        NativeAgentDefinition(
            "codex",
            CredentialProvider.OPENAI,
            (CredentialKind.API_KEY, CredentialKind.OAUTH_SUBSCRIPTION),
            ModelCatalogState.RUNTIME_DEFAULT,
        ),
        NativeAgentDefinition(
            "archipelago-loop",
            CredentialProvider.OPENROUTER,
            (CredentialKind.API_KEY,),
            ModelCatalogState.RUNTIME_DEFAULT,
        ),
    ]
    monkeypatch.setattr(
        catalog_service, "native_agent_definitions", lambda: tuple(rows)
    )
    return rows


def test_catalog_combines_native_discovery_and_maintained_sources(native_catalog_rows):
    """Merge native and maintained source rows with their proper origins."""
    catalog = list_agent_catalog()
    ids = {item.id for item in catalog.items}
    assert {item.id for item in load_agent_catalog().items} <= ids
    assert {"nop", "oracle", "codex"} <= ids
    assert all(
        item.origin == "benchmark_native"
        for item in catalog.items
        if item.id.startswith("archipelago-")
    )


def test_catalog_preserves_a_direct_agent_import_failure(native_catalog_rows):
    """A maintained direct agent surfaces its discovery failure."""
    failed_name = "archipelago-loop"
    native_catalog_rows[:] = [
        row for row in native_catalog_rows if row.name != failed_name
    ]
    native_catalog_rows.append(
        NativeAgentDefinition(
            name=failed_name,
            credential_provider=None,
            credential_kinds=(),
            model_catalog_state=ModelCatalogState.UNKNOWN,
            error="ValueError while loading the pinned Harbor agent class",
        )
    )
    item = next(item for item in list_agent_catalog().items if item.id == failed_name)

    assert item.status == "blocked"
    assert item.blockers[0] == (
        "ValueError while loading the pinned Harbor agent class"
    )


def test_catalog_blocks_native_and_direct_fallback_discovery(native_catalog_rows):
    """Both catalog origins surface the pinned fallback as a blocker."""
    fallback_names = {"nop", "archipelago-loop"}
    native_catalog_rows[:] = [
        replace(item, discovery_fallback=True) if item.name in fallback_names else item
        for item in native_catalog_rows
    ]

    by_id = {item.id: item for item in list_agent_catalog().items}

    for name in fallback_names:
        assert by_id[name].status == "blocked"
        assert by_id[name].blockers[0] == (
            "Harbor agent discovery used the pinned fallback"
        )


def test_catalog_route_has_documented_response_and_requires_identity(
    native_catalog_rows,
):
    """The catalog route requires identity and declares its response schema."""
    app = FastAPI()
    app.include_router(agents.router)

    def unauthenticated():
        raise HTTPException(status_code=401)

    app.dependency_overrides[get_current_user] = unauthenticated
    client = TestClient(app)
    assert client.get("/agents/catalog").status_code == 401
    app.dependency_overrides[get_current_user] = lambda: object()
    response = client.get("/agents/catalog")
    assert response.status_code == 200
    assert response.json()["schema_version"] == 1
    response_schema = app.openapi()["paths"]["/agents/catalog"]["get"]["responses"][
        "200"
    ]["content"]["application/json"]["schema"]
    assert response_schema == {"$ref": "#/components/schemas/HarnessCatalogRead"}


def test_harness_refresh_requires_admin_and_refreshes_only_requested_feed(monkeypatch):
    """Only an administrator can request a refresh for one harness."""
    app = FastAPI()
    app.include_router(agents.router)
    app.state.sessionmaker = object()
    sync = AsyncMock(return_value=HarnessSyncReport((HarnessSyncOutcome("codex", 1),)))
    monkeypatch.setattr(agents, "sync_harness_releases", sync)
    app.dependency_overrides[get_current_user] = lambda: Principal(
        user_id="a", role=Role.CONTRIBUTOR
    )
    client = TestClient(app)
    assert client.post("/agents/harness-releases/codex/refresh").status_code == 403
    sync.assert_not_awaited()
    app.dependency_overrides[get_current_user] = lambda: Principal(
        user_id="a", role=Role.ADMIN
    )
    assert client.post("/agents/harness-releases/codex/refresh").status_code == 204
    assert sync.await_args.kwargs["harnesses"] == ("codex",)
    app.dependency_overrides[get_current_user] = lambda: Principal(
        user_id="d", role=Role.DEV
    )
    assert client.post("/agents/harness-releases/codex/refresh").status_code == 204


def _named_agent(name: str) -> SimpleNamespace:
    """Return a minimal native-agent stub exposing `.name`."""
    return SimpleNamespace(name=name)


def _agent_principal(user_id: str = "contrib-1") -> Principal:
    """Build a contributor principal for direct router calls."""
    return Principal(user_id=user_id, role=Role.CONTRIBUTOR)


def _agent_request(**state: object) -> Request:
    """Build a minimal Starlette Request whose app.state exposes *state*."""
    return Request(
        {"type": "http", "app": SimpleNamespace(state=SimpleNamespace(**state))}
    )


def _agent_services(
    *,
    harness_versions_enabled: bool = True,
    cheaperinference_byok_enabled: bool = True,
    gateway_route_lifecycle: object | None = object(),
    litellm_proxy: object | None = None,
    has_proxy: bool = True,
) -> SimpleNamespace:
    """Build a CoreServices stand-in for agents router calls."""
    proxy = (
        litellm_proxy
        if litellm_proxy is not None
        else (SimpleNamespace(base_url="http://gateway.test") if has_proxy else None)
    )
    return SimpleNamespace(
        secrets=SimpleNamespace(),
        gateway_route_lifecycle=gateway_route_lifecycle,
        litellm_proxy=proxy,
        settings=SimpleNamespace(
            harness_versions_enabled=harness_versions_enabled,
            cheaperinference_byok_enabled=cheaperinference_byok_enabled,
        ),
    )


def _agent_settings(*, max_page_size: int = 25) -> SimpleNamespace:
    """Build an ApiConfig stand-in with configurable max_page_size."""
    return SimpleNamespace(
        max_page_size=max_page_size,
        credential_model_catalogs={"openrouter": "catalog"},
    )


def _roster_entry(name: str, model_count: int = 0) -> AgentRosterRead:
    """Build a valid AgentRosterRead entry with *model_count* models."""
    models = [
        AgentCatalogModelRead(
            provider_model_id=f"acme/m-{index}",
            harbor_model_name=f"openrouter/acme/m-{index}",
            display_name=f"M {index}",
            is_free=False,
            available=True,
        )
        for index in range(model_count)
    ]
    return AgentRosterRead(
        name=name,
        state="available",
        credential_provider=None,
        credential_kinds=[],
        satisfying_credential_id=None,
        satisfying_credential_source=None,
        reason=None,
        model_catalog=AgentModelCatalogRead(
            state="gateway_proven",
            choices=[m.harbor_model_name for m in models],
            models=models,
            provider_total=len(models),
        ),
        routing=HarnessRoutingRead(
            classification="shared-routing",
            routing_mechanism="resolved_model_connection",
            accepted_providers=["openrouter"],
            model_name_separator="/",
            credential_channel="model_connection",
            source_sha256="proof",
            gateway_blocker=None,
            gateway_smoke_proven=True,
            gateway_smoke_model=None,
            evidence_freshness="fresh",
            evidence_error=None,
        ),
    )


def _catalog_model(slug: str, *, free: bool = False) -> CatalogModel:
    """Build a CatalogModel domain object for gateway/OpenRouter tests."""
    price = ModelPrice(
        input_usd_per_token=Decimal(0 if free else "0.001"),
        output_usd_per_token=Decimal(0 if free else "0.002"),
        observed_at=datetime(2026, 11, 2, tzinfo=UTC),
    )
    return CatalogModel(
        provider_model_id=slug,
        harbor_model_name=f"openrouter/{slug}",
        display_name=slug,
        price=price,
    )


def test_agent_catalog_handler_calls_harness_catalog(monkeypatch) -> None:
    """agent_catalog answers with `harness_catalog`: entries and their view reasons."""
    sentinel = object()
    monkeypatch.setattr(agents, "harness_catalog", lambda: sentinel)

    assert agents.agent_catalog(_agent_principal()) is sentinel


async def test_list_agents_validation_errors(monkeypatch) -> None:
    """Unknown agent raises 404 and version without agent raises 422."""
    monkeypatch.setattr(
        agents,
        "native_agent_definitions",
        lambda: (_named_agent("codex"),),
    )

    with pytest.raises(HTTPException) as not_found:
        await agents.list_agents(
            _agent_principal(),
            object(),
            _agent_settings(),
            object(),
            object(),
            _agent_services(),
            _agent_request(),
            BackgroundTasks(),
            agent="missing-agent",
        )
    assert not_found.value.status_code == 404
    assert not_found.value.detail == "no native agent 'missing-agent'"

    with pytest.raises(HTTPException) as need_agent:
        await agents.list_agents(
            _agent_principal(),
            object(),
            _agent_settings(),
            object(),
            object(),
            _agent_services(),
            _agent_request(),
            BackgroundTasks(),
            version="1.0.0",
        )
    assert need_agent.value.status_code == 422
    assert need_agent.value.detail == "version needs the agent it picks"


async def test_list_agents_freeze_versions_and_errors(monkeypatch) -> None:
    """Version picks freeze eligible harnesses and map bad versions to 422."""
    monkeypatch.setattr(
        agents, "native_agent_definitions", lambda: (_named_agent("codex"),)
    )
    monkeypatch.setattr(agents, "harness_release", lambda name: object())
    monkeypatch.setattr(deps, "get_sessionmaker", lambda: "default-maker")
    seen_refresh: list[tuple[object, object, bool]] = []

    async def fake_refresh(sess, picks, *, enabled):
        """Record the typed release check before the catalog freeze."""
        seen_refresh.append((sess, picks, enabled))

    monkeypatch.setattr(agents, "refresh_missing_picks", fake_refresh)

    seen_freeze: dict[str, object] = {}

    async def fake_freeze(sess, *, harnesses, requested, enabled):
        """Record harness freeze parameters passed from list_agents."""
        seen_freeze.update(
            {
                "sess": sess,
                "harnesses": harnesses,
                "requested": requested,
                "enabled": enabled,
            }
        )

    seen_reprobe: dict[str, object] = {}

    async def fake_reprobe(
        sess, secrets, cfg, proxy, *, user_id, defer, sessions, transport, resolver
    ):
        """Record fallback sessionmaker passed to reprobe_stale_endpoints."""
        del sess, secrets, cfg, proxy, user_id, defer, transport, resolver
        seen_reprobe["sessions"] = sessions

    async def fake_endpoint_catalog(*args, **kwargs):
        """Return a dummy self-hosted endpoint catalog."""
        del args, kwargs
        return object()

    seen_roster: dict[str, object] = {}

    async def fake_roster(*args, **kwargs):
        """Record roster filter kwargs and return a single-entry roster."""
        del args
        seen_roster["only"] = kwargs["only"]
        seen_roster["harness_version"] = kwargs["harness_version"]
        return [_roster_entry("codex")]

    monkeypatch.setattr(agents, "freeze_harness_versions", fake_freeze)
    monkeypatch.setattr(deps, "reprobe_stale_endpoints", fake_reprobe)
    monkeypatch.setattr(agents_service, "may_spend_owner_keys", lambda p, s: False)
    monkeypatch.setattr(agents_service, "endpoint_catalog", fake_endpoint_catalog)
    monkeypatch.setattr(agents_service, "list_agent_roster", fake_roster)

    out = await agents.list_agents(
        _agent_principal(),
        "sess",
        _agent_settings(),
        object(),
        object(),
        _agent_services(harness_versions_enabled=True),
        _agent_request(),
        BackgroundTasks(),
        agent="codex",
        version="2.0.0",
    )
    assert seen_freeze == {
        "sess": "sess",
        "harnesses": ("codex",),
        "requested": {"codex": "2.0.0"},
        "enabled": True,
    }
    assert seen_refresh == [("sess", [{"codex": "2.0.0"}], True)]
    assert seen_roster == {"only": "codex", "harness_version": "2.0.0"}
    assert seen_reprobe == {"sessions": "default-maker"}
    assert [item.name for item in out.items] == ["codex"]

    async def fail_freeze(*args, **kwargs):
        """Raise UncatalogedHarnessVersion to verify 422 mapping."""
        del args, kwargs
        raise UncatalogedHarnessVersion("codex", "9.9.9")

    monkeypatch.setattr(agents, "freeze_harness_versions", fail_freeze)
    with pytest.raises(HTTPException) as bad_release:
        await agents.list_agents(
            _agent_principal(),
            "sess",
            _agent_settings(),
            object(),
            object(),
            _agent_services(harness_versions_enabled=True),
            _agent_request(),
            BackgroundTasks(),
            agent="codex",
            version="9.9.9",
        )
    assert bad_release.value.status_code == 422
    assert bad_release.value.detail == "codex has no release '9.9.9'"

    async def fail_roster(*args, **kwargs):
        """Raise ListingVersionRefused to verify 422 mapping."""
        del args, kwargs
        raise ListingVersionRefused("pinned release refused")

    # Independent guards: versions_enabled=False, harness_release=None, version=None
    monkeypatch.setattr(agents_service, "list_agent_roster", fake_roster)
    for cfg_versions, release_val, req_version in (
        (False, object(), "1.0.0"),
        (True, None, "1.0.0"),
        (True, object(), None),
    ):
        monkeypatch.setattr(agents, "harness_release", lambda name, _v=release_val: _v)
        page_guard = await agents.list_agents(
            _agent_principal(),
            "sess",
            _agent_settings(max_page_size=50),
            object(),
            object(),
            _agent_services(
                harness_versions_enabled=cfg_versions,
                cheaperinference_byok_enabled=False,
            ),
            _agent_request(),
            BackgroundTasks(),
            agent="codex",
            version=req_version,
            limit=5,
        )
        assert page_guard.limit == 5

    monkeypatch.setattr(agents_service, "list_agent_roster", fail_roster)
    with pytest.raises(HTTPException) as listing_refused:
        await agents.list_agents(
            _agent_principal(),
            "sess",
            _agent_settings(),
            object(),
            object(),
            _agent_services(harness_versions_enabled=False),
            _agent_request(),
            BackgroundTasks(),
            agent="codex",
            version="1.0.0",
        )
    assert listing_refused.value.status_code == 422
    assert listing_refused.value.detail == "pinned release refused"


async def test_the_reprobe_post_queues_only_the_callers_endpoints(monkeypatch) -> None:
    """`POST /agents/reprobe` hands the caller's id and the response's background tasks
    to the shared re-probe, so it starts after a 204 and never for another account."""
    recorded: dict[str, object] = {}
    maker = object()

    async def fake_reprobe(
        sess, secrets, cfg, proxy, *, user_id, defer, sessions, transport, resolver
    ):
        """Record what the route forwarded."""
        del secrets, cfg, proxy, transport, resolver
        recorded.update(sess=sess, user_id=user_id, defer=defer, sessions=sessions)

    monkeypatch.setattr(deps, "reprobe_stale_endpoints", fake_reprobe)
    background = BackgroundTasks()

    answered = await agents.reprobe_endpoints(
        _agent_principal("owner-1"),
        "db",
        _agent_services(),
        _agent_request(sessionmaker=maker),
        background,
    )

    assert answered is None
    assert recorded == {
        "sess": "db",
        "user_id": "owner-1",
        "defer": background.add_task,
        "sessions": maker,
    }
    (route,) = [r for r in agents.router.routes if r.path == "/agents/reprobe"]
    assert (route.methods, route.status_code) == ({"POST"}, 204)


@pytest.mark.parametrize(
    ("path", "refused"), [("/agents/reprobe", False), ("/runs", True)]
)
def test_a_nameless_account_may_ask_for_a_reprobe(monkeypatch, path, refused) -> None:
    """The re-probe POST creates nothing, so the profile gate lets a nameless OIDC
    account send it, as it lets it read the roster; other POSTs stay refused."""
    oidc = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(backend="oidc"))
    )
    monkeypatch.setattr(deps, "get_services", lambda request: oidc)
    nameless = Principal(user_id="u-1", role=Role.CONTRIBUTOR, profile_complete=False)
    request = SimpleNamespace(method="POST", url=SimpleNamespace(path=path))

    if refused:
        with pytest.raises(HTTPException) as gate:
            deps.require_complete_profile(request, nameless)
        assert gate.value.status_code == 403
    else:
        assert deps.require_complete_profile(request, nameless) is None


@pytest.mark.parametrize(("caller", "answered"), [(None, 401), ("u-1", 204)])
def test_the_reprobe_route_needs_an_identity_and_no_name(
    monkeypatch, caller, answered
) -> None:
    """Through FastAPI's real identity dependency, a request with no identity is 401 and
    queues nothing; a nameless OIDC account gets the 204 and queues only its own."""
    nameless = caller and Principal(
        user_id=caller, role=Role.CONTRIBUTOR, profile_complete=False
    )

    async def authenticate(_headers):
        """The provider's answer for this request."""
        return nameless

    services = SimpleNamespace(
        identity=SimpleNamespace(authenticate=authenticate),
        settings=SimpleNamespace(identity=SimpleNamespace(backend="oidc")),
        secrets=object(),
        litellm_proxy=None,
    )
    queued: list[str] = []

    async def fake_reprobe(_session, *_args, user_id, **_kwargs):
        """Record whose endpoints the route queued."""
        queued.append(user_id)

    app = FastAPI()
    app.include_router(agents.router)
    app.state.sessionmaker = object()
    app.dependency_overrides[deps.get_services] = lambda: services
    app.dependency_overrides[deps.get_session] = lambda: "db"
    monkeypatch.setattr(deps, "get_services", lambda request: services)
    monkeypatch.setattr(deps, "reprobe_stale_endpoints", fake_reprobe)

    response = TestClient(app).post("/agents/reprobe")

    assert response.status_code == answered
    assert queued == ([caller] if caller else [])


async def test_list_agents_gateway_models_paging_compact_and_defer(
    monkeypatch,
) -> None:
    """list_agents clamps limit, gathers gateway rows, and dedupes models."""
    gw_model = _catalog_model("acme/gw")
    self_hosted = object()
    state_maker = object()
    transport = object()
    resolver = object()
    cred_id = UUID(int=7)
    recorded: dict[str, object] = {}

    async def fake_reprobe(
        sess,
        secrets,
        cfg,
        proxy,
        *,
        user_id,
        defer,
        sessions,
        transport,
        resolver,
    ):
        """Record reprobe parameters forwarded from list_agents."""
        del secrets, cfg, proxy
        recorded["reprobe"] = {
            "sess": sess,
            "user_id": user_id,
            "defer": defer,
            "sessions": sessions,
            "transport": transport,
            "resolver": resolver,
        }

    async def fake_stored_gateway(sess, provider_id: str, *, gateway_id: str):
        """Record stored gateway provider queries and return one sample model."""
        del sess
        recorded.setdefault("gw_providers", []).append((provider_id, gateway_id))
        return [gw_model] if provider_id == "openrouter" else None

    async def fake_endpoint_catalog(sess, *, user_id: str):
        """Return sentinel self-hosted catalog."""
        del sess, user_id
        return self_hosted

    async def fake_roster(sess, **kwargs):
        """Record roster kwargs and return three entries with shared models."""
        recorded["roster_call"] = (sess, kwargs)
        shared = _roster_entry("codex", model_count=2)
        second = _roster_entry("goose", model_count=2)
        third = _roster_entry("nop", model_count=2)
        return [shared, second, third]

    monkeypatch.setattr(deps, "reprobe_stale_endpoints", fake_reprobe)
    monkeypatch.setattr(agents_service, "may_spend_owner_keys", lambda p, s: True)
    monkeypatch.setattr(
        agents_service, "gateway_providers", lambda: ("openrouter", "cheaperinference")
    )
    monkeypatch.setattr(agents_service, "stored_gateway_models", fake_stored_gateway)
    monkeypatch.setattr(agents_service, "endpoint_catalog", fake_endpoint_catalog)
    monkeypatch.setattr(agents_service, "list_agent_roster", fake_roster)
    monkeypatch.setattr(
        deps,
        "get_sessionmaker",
        lambda: pytest.fail("get_sessionmaker called with app.state.sessionmaker set"),
    )

    bg = BackgroundTasks()
    page = await agents.list_agents(
        _agent_principal("owner-1"),
        "db",
        _agent_settings(max_page_size=2),
        "cats",
        "reg",
        _agent_services(
            harness_versions_enabled=False,
            cheaperinference_byok_enabled=True,
        ),
        _agent_request(
            sessionmaker=state_maker,
            endpoint_transport=transport,
            endpoint_resolver=resolver,
        ),
        bg,
        limit=10,
        offset=1,
        compact_models=True,
        defer_models=False,
        plugin_picks=False,
        credential=[cred_id],
    )

    assert recorded["reprobe"] == {
        "sess": "db",
        "user_id": "owner-1",
        "defer": bg.add_task,
        "sessions": state_maker,
        "transport": transport,
        "resolver": resolver,
    }
    assert recorded["gw_providers"] == [
        ("openrouter", "http://gateway.test"),
        ("cheaperinference", "http://gateway.test"),
    ]
    _, roster_kw = recorded["roster_call"]
    assert roster_kw["platform_gateway_available"] is True
    assert roster_kw["platform_gateway_models"] == (gw_model,)
    assert roster_kw["self_hosted_catalog"] is self_hosted
    assert roster_kw["cheaperinference_byok_enabled"] is True
    assert roster_kw["harness_versions_enabled"] is False
    assert roster_kw["include_models"] is True
    assert roster_kw["credential_ids"] == frozenset({cred_id})
    assert page.limit == 2
    assert page.offset == 1
    assert page.total == 3
    assert [item.name for item in page.items] == ["goose", "nop"]
    assert "shared_models" in page.model_fields_set
    assert len(page.shared_models) == 1
    (shared_key,) = page.shared_models
    assert [m.provider_model_id for m in page.shared_models[shared_key]] == [
        "acme/m-0",
        "acme/m-1",
    ]
    for item in page.items:
        assert item.model_catalog.models == []
        assert item.model_catalog.models_ref == shared_key
    assert "models_deferred" not in page.model_fields_set


@pytest.mark.parametrize(
    ("defer_models", "owner_keys", "plugin_picks", "has_lc", "has_proxy"),
    [
        (True, True, False, True, True),
        (False, False, False, True, True),
        (False, True, True, True, True),
        (False, True, False, False, True),
        (False, True, False, True, False),
    ],
)
async def test_list_agents_skips_platform_gateway_when_gated_off(
    monkeypatch,
    defer_models: bool,
    owner_keys: bool,
    plugin_picks: bool,
    has_lc: bool,
    has_proxy: bool,
) -> None:
    """Platform gateway models are skipped when any gating flag is false."""
    seen_kw: dict[str, object] = {}

    async def no_stored(*args, **kwargs):
        """Fail if platform gateway models are queried when gated off."""
        raise AssertionError("stored_gateway_models must not be called")

    async def fake_roster(sess, **kwargs):
        """Record roster kwargs and return an empty-model agent."""
        del sess
        seen_kw.update(kwargs)
        return [_roster_entry("nop", model_count=0)]

    monkeypatch.setattr(deps, "get_sessionmaker", lambda: "maker")
    monkeypatch.setattr(
        deps, "reprobe_stale_endpoints", lambda *a, **kw: _async_val(None)
    )
    monkeypatch.setattr(agents_service, "may_spend_owner_keys", lambda p, s: owner_keys)
    monkeypatch.setattr(agents_service, "stored_gateway_models", no_stored)
    monkeypatch.setattr(
        agents_service, "endpoint_catalog", lambda *a, **kw: _async_val(object())
    )
    monkeypatch.setattr(agents_service, "list_agent_roster", fake_roster)

    page = await agents.list_agents(
        _agent_principal(),
        "db",
        _agent_settings(max_page_size=50),
        "cats",
        "reg",
        _agent_services(
            gateway_route_lifecycle=object() if has_lc else None,
            has_proxy=has_proxy,
        ),
        _agent_request(),
        BackgroundTasks(),
        compact_models=True,
        defer_models=defer_models,
        plugin_picks=plugin_picks,
    )
    assert seen_kw["platform_gateway_models"] == ()
    assert seen_kw["platform_gateway_available"] is has_lc
    assert seen_kw["include_models"] is (not defer_models)
    assert "shared_models" not in page.model_fields_set
    if defer_models:
        assert page.models_deferred is True
        assert "models_deferred" in page.model_fields_set
    else:
        assert "models_deferred" not in page.model_fields_set


async def test_search_openrouter_models_clamps_filters_and_pages(monkeypatch) -> None:
    """search_openrouter_models clamps limit, filters models, and keeps metadata."""
    observed = datetime(2026, 11, 2, tzinfo=UTC)
    fresh_until = datetime(2026, 11, 2, 1, tzinfo=UTC)
    stale_until = datetime(2026, 11, 2, 2, tzinfo=UTC)
    models = (
        _catalog_model("acme/paid", free=False),
        _catalog_model("acme/free-a", free=True),
        _catalog_model("acme/free-b", free=True),
        _catalog_model("acme/free-c", free=True),
    )
    catalog = ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=None,
        endpoint="https://openrouter.ai/api/v1/models",
        freshness=CatalogFreshness.STALE,
        models=models,
        observed_at=observed,
        fresh_until=fresh_until,
        stale_until=stale_until,
        provider_total=99,
        reason=CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
    )
    seen: dict[str, object] = {}

    async def fake_single(sess, catalogs, provider: str, *, user_id: str):
        """Record provider catalog lookup args and return test snapshot."""
        seen["single"] = (sess, catalogs, provider, user_id)
        return catalog

    monkeypatch.setattr(agents, "single_provider_catalog", fake_single)

    out = await agents.search_openrouter_models(
        _agent_principal("u-or"),
        "db",
        _agent_settings(max_page_size=2),
        "cat-svc",
        q="free",
        free_only=True,
        limit=50,
        offset=1,
    )

    assert seen["single"] == ("db", "cat-svc", "openrouter", "u-or")
    assert out.limit == 2
    assert out.offset == 1
    assert out.total == 3
    assert out.provider_total == 99
    assert out.freshness == CatalogFreshness.STALE
    assert out.reason == CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    assert out.observed_at == observed
    assert out.fresh_until == fresh_until
    assert out.stale_until == stale_until
    assert len(out.items) == 2
    assert [item.provider_model_id for item in out.items] == [
        "acme/free-b",
        "acme/free-c",
    ]
    assert out.has_more is False

    unclamped = await agents.search_openrouter_models(
        _agent_principal("u-or"),
        "db",
        _agent_settings(max_page_size=25),
        "cat-svc",
        limit=1,
        offset=0,
    )
    assert unclamped.limit == 1
    assert len(unclamped.items) == 1
    assert unclamped.has_more is True


async def _async_val(value):
    """Awaitable helper returning *value* for terse monkeypatches."""
    return value
