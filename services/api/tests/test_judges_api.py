"""/judges/models and the agent roster serve ONE catalog (138.A acceptance)."""

from __future__ import annotations

import dataclasses
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks
from starlette.requests import Request

from ge_api import deps
from ge_api.db.tables import UserCredential
from ge_api.routers import judges
from ge_cli_core.models import job_env
from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    CatalogSource,
    ProviderModel,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal, Role
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    ModelCatalog,
)


def _with_gateway(api_app, *, on: bool, **settings: object) -> None:
    """Turn the deployment's gateway route lifecycle and own-key routing on or off."""
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=object() if on else None,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": on, **settings}
        ),
    )


def test_cheaperinference_judge_route_is_an_approved_selector_shape() -> None:
    """The REWARDKIT_JUDGE value the web picker builds from `judge_route_prefix`
    plus a catalog slug is exactly the shape the job_env CHECK admits."""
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


def _judge_principal(user_id: str = "contrib-1") -> Principal:
    """Return a contributor principal for judges router calls."""
    return Principal(user_id=user_id, role=Role.CONTRIBUTOR)


def _judge_request(**state: object) -> Request:
    """Build a minimal Starlette Request whose app.state exposes *state*."""
    return Request(
        {"type": "http", "app": SimpleNamespace(state=SimpleNamespace(**state))}
    )


def _judge_services(
    *,
    gateway_route_lifecycle: object | None = object(),
    cheaperinference_byok_enabled: bool = True,
    proxy: object | None = None,
    has_proxy: bool = True,
) -> SimpleNamespace:
    """Build a CoreServices stand-in for judges router tests."""
    resolved_proxy = (
        proxy
        if proxy is not None
        else (SimpleNamespace(base_url="http://gateway.test") if has_proxy else None)
    )
    return SimpleNamespace(
        secrets=SimpleNamespace(),
        gateway_route_lifecycle=gateway_route_lifecycle,
        litellm_proxy=resolved_proxy,
        settings=SimpleNamespace(
            cheaperinference_byok_enabled=cheaperinference_byok_enabled
        ),
    )


def _fake_catalogs(providers_tuple):
    """Build a ModelCatalogs stand-in returning *providers_tuple*."""
    return SimpleNamespace(
        providers=providers_tuple,
        providers_for=lambda surface: providers_tuple,
    )


def _cred_row(
    provider,
    kind,
    *,
    credential_id=None,
    revoked: bool = False,
    expires_at: datetime | None = None,
) -> UserCredential:
    """Build a detached UserCredential ORM row for runnable-key and selection tests."""
    return UserCredential(
        credential_id=credential_id or uuid4(),
        user_id="contrib-1",
        provider=provider,
        kind=kind,
        label=f"{provider.value}-{kind.value}",
        secret_ref=f"secret-{uuid4()}",
        fingerprint=f"fp-{uuid4()}",
        hint="sk-...test",
        created_at=datetime(2026, 11, 1, tzinfo=UTC),
        expires_at=expires_at,
        revoked_at=datetime(2026, 11, 2, tzinfo=UTC) if revoked else None,
    )


def _model_catalog(
    provider,
    *,
    freshness=None,
    models=(),
    credential_id=None,
    reason=None,
) -> ModelCatalog:
    """Build a ModelCatalog domain instance for a judge source."""
    return ModelCatalog(
        provider=provider.credential_provider,
        credential_id=credential_id,
        endpoint=f"https://{provider.id}.test",
        freshness=freshness or CatalogFreshness.FRESH,
        models=models,
        observed_at=None,
        fresh_until=None,
        stale_until=None,
        provider_total=len(models),
        reason=reason,
    )


def test_judge_helpers_runnable_key_effort_filter_and_disabled_reason() -> None:
    """Helpers check key predicates, filter efforts, and map disabled reasons."""
    ci = MODEL_PROVIDERS["cheaperinference"]
    wrong_provider = _cred_row(CredentialProvider.OPENAI, CredentialKind.API_KEY)
    wrong_kind = _cred_row(
        CredentialProvider.CHEAPERINFERENCE, CredentialKind.OAUTH_SUBSCRIPTION
    )
    revoked_key = _cred_row(
        CredentialProvider.CHEAPERINFERENCE, CredentialKind.API_KEY, revoked=True
    )
    valid_key = _cred_row(CredentialProvider.CHEAPERINFERENCE, CredentialKind.API_KEY)

    assert judges._holds_runnable_key(ci, []) is False
    assert (
        judges._holds_runnable_key(ci, [wrong_provider, wrong_kind, revoked_key])
        is False
    )
    assert judges._holds_runnable_key(ci, [wrong_provider, valid_key]) is True

    provider_with_efforts = MODEL_PROVIDERS["deepseek"]
    admitted = provider_with_efforts.judge_effort_values
    kept_level = next(iter(admitted))
    kept = judges._judge_model(
        provider_with_efforts,
        CatalogModel(
            provider_model_id="deepseek-chat",
            harbor_model_name="deepseek/deepseek-chat",
            display_name="DeepSeek",
            efforts=(kept_level, "ultra-unadmitted"),
            default_effort=kept_level,
        ),
    )
    rejected_default = judges._judge_model(
        provider_with_efforts,
        CatalogModel(
            provider_model_id="deepseek-reasoner",
            harbor_model_name="deepseek/deepseek-reasoner",
            display_name="DeepSeek R1",
            efforts=("ultra-unadmitted",),
            default_effort="ultra-unadmitted",
        ),
    )
    assert (kept.slug, kept.efforts, kept.default_effort) == (
        "deepseek-chat",
        [kept_level],
        kept_level,
    )
    assert (rejected_default.efforts, rejected_default.default_effort) == ([], None)

    byok_provider = replace(
        MODEL_PROVIDERS["deepseek"], disabled_reason="provider note"
    )
    assert (
        judges._disabled_reason(byok_provider, owners_only=True, own_key_routing=True)
        == judges.OWNERS_JUDGE_REASON
    )
    assert (
        judges._disabled_reason(byok_provider, owners_only=False, own_key_routing=False)
        == judges.OWN_KEY_JUDGE_OFF_REASON
    )
    assert (
        judges._disabled_reason(byok_provider, owners_only=False, own_key_routing=True)
        == "provider note"
    )


async def test_platform_and_owners_judge_catalog_helpers(monkeypatch) -> None:
    """Platform catalog strips prefixes and marks missing proxy/rows unavailable."""
    ci = MODEL_PROVIDERS["cheaperinference"]
    owners = judges._owners_judge_catalog(ci)
    assert owners.freshness is CatalogFreshness.UNAVAILABLE
    assert owners.models == ()
    assert owners.provider_total == 0
    assert owners.endpoint == "platform-gateway"

    no_proxy = await judges._platform_judge_catalog(
        ci, _judge_services(has_proxy=False), "sess"
    )
    assert no_proxy.freshness is CatalogFreshness.UNAVAILABLE
    assert no_proxy.reason is CatalogUnavailableReason.PROVIDER_UNAVAILABLE

    monkeypatch.setattr(
        judges,
        "stored_gateway_models",
        lambda sess, pid, *, gateway_id: _judge_async(None),
    )
    unlisted = await judges._platform_judge_catalog(ci, _judge_services(), "sess")
    assert unlisted.freshness is CatalogFreshness.UNAVAILABLE
    assert unlisted.reason is CatalogUnavailableReason.PROVIDER_UNAVAILABLE

    prefix = ci.harbor_model_prefix
    listed = (
        CatalogModel(
            provider_model_id=f"{prefix}/glm-5.3-flash",
            harbor_model_name=f"openai/{prefix}/glm-5.3-flash",
            display_name="GLM Flash",
        ),
        CatalogModel(
            provider_model_id=f"{prefix}/expired",
            harbor_model_name=f"openai/{prefix}/expired",
            display_name="Expired",
            availability_reason=CatalogUnavailableReason.CACHE_EXPIRED,
        ),
        CatalogModel(
            provider_model_id="other/model",
            harbor_model_name="other/model",
            display_name="Other",
        ),
    )
    seen: dict[str, object] = {}

    async def fake_stored(sess, provider_id: str, *, gateway_id: str):
        """Record stored gateway lookup args and return sample rows."""
        seen.update({"sess": sess, "pid": provider_id, "gw": gateway_id})
        return listed

    monkeypatch.setattr(judges, "stored_gateway_models", fake_stored)
    ok_cat = await judges._platform_judge_catalog(ci, _judge_services(), "sess")
    assert seen == {"sess": "sess", "pid": ci.id, "gw": "http://gateway.test"}
    assert ok_cat.freshness is CatalogFreshness.FRESH
    assert ok_cat.reason is None
    assert ok_cat.provider_total == 1
    assert [m.provider_model_id for m in ok_cat.models] == ["glm-5.3-flash"]


async def test_judge_model_catalogs_shapes_sources_owners_and_selected_key(
    monkeypatch,
) -> None:
    """judge_model_catalogs probes, loads platform rows, and overrides selected key."""
    static_provider = replace(
        MODEL_PROVIDERS["openai"],
        catalog_source=CatalogSource.FROZEN_PROBED,
        admits=None,
        frozen_models=(
            ProviderModel(
                slug="gpt-4.1",
                display_name="GPT-4.1",
            ),
        ),
    )
    providers_subset = (
        MODEL_PROVIDERS["cheaperinference"],
        MODEL_PROVIDERS["codex"],
        MODEL_PROVIDERS["deepseek"],
        static_provider,
        MODEL_PROVIDERS["self-hosted"],
    )
    selected_cred = _cred_row(
        CredentialProvider.DEEPSEEK, CredentialKind.API_KEY, credential_id=uuid4()
    )
    ci_cred = _cred_row(
        CredentialProvider.CHEAPERINFERENCE,
        CredentialKind.API_KEY,
        credential_id=uuid4(),
    )
    codex_oauth = _cred_row(
        CredentialProvider.OPENAI,
        CredentialKind.OAUTH_SUBSCRIPTION,
        credential_id=uuid4(),
    )
    fake_catalogs = _fake_catalogs(providers_subset)

    served_base = {
        "codex": _model_catalog(
            MODEL_PROVIDERS["codex"],
            models=(
                CatalogModel(
                    provider_model_id="o3",
                    harbor_model_name="o3",
                    display_name="o3",
                    efforts=("medium", "high"),
                    default_effort="medium",
                ),
            ),
        ),
        "deepseek": _model_catalog(
            MODEL_PROVIDERS["deepseek"],
            freshness=CatalogFreshness.UNAVAILABLE,
            reason=CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
        ),
        "openai": _model_catalog(
            static_provider,
            models=(
                CatalogModel(
                    provider_model_id="gpt-4.1",
                    harbor_model_name="openai/gpt-4.1",
                    display_name="GPT-4.1",
                ),
            ),
        ),
    }
    state_maker = object()
    transport = object()
    resolver = object()
    recorded: dict[str, object] = {}

    async def fake_reprobe(
        sess, secrets, cfg, proxy, *, user_id, defer, sessions, transport, resolver
    ):
        """Record reprobe invocation metadata without touching storage."""
        del secrets, cfg, proxy
        recorded["reprobe"] = {
            "sess": sess,
            "user_id": user_id,
            "defer": defer,
            "sessions": sessions,
            "transport": transport,
            "resolver": resolver,
        }

    async def fake_surface(sess, catalogs_svc, surface, *, scope, exclude):
        """Record excluded platform judges and return base surface catalogs."""
        del sess, catalogs_svc
        recorded["surface"] = (surface, scope, exclude)
        return dict(served_base), None

    async def fake_endpoint_cat(sess, *, user_id: str, judge_only: bool):
        """Record self-hosted judge catalog lookup and return empty catalog."""
        recorded["endpoint_cat"] = (sess, user_id, judge_only)
        return _model_catalog(MODEL_PROVIDERS["self-hosted"])

    async def fake_selected(sess, catalogs_svc, provider, selected):
        """Record selected credential override and return live DeepSeek catalog."""
        del sess, catalogs_svc
        recorded.setdefault("selected_calls", []).append(
            (provider.id, selected.credential_id)
        )
        return _model_catalog(
            provider,
            credential_id=selected.credential_id,
            models=(
                CatalogModel(
                    provider_model_id="deepseek-chat",
                    harbor_model_name="deepseek/deepseek-chat",
                    display_name="DeepSeek",
                ),
            ),
        )

    monkeypatch.setattr(
        deps,
        "get_sessionmaker",
        lambda: pytest.fail(
            "get_sessionmaker called when app.state.sessionmaker exists"
        ),
    )
    monkeypatch.setattr(deps, "reprobe_stale_endpoints", fake_reprobe)
    monkeypatch.setattr(
        judges,
        "list_credentials",
        lambda sess, *, user_id: _judge_async([selected_cred, ci_cred, codex_oauth]),
    )
    monkeypatch.setattr(judges, "credential_scope", lambda provs, creds: "scope-1")
    monkeypatch.setattr(judges, "may_spend_owner_keys", lambda p, s: False)
    monkeypatch.setattr(judges, "surface_catalogs", fake_surface)
    monkeypatch.setattr(judges, "endpoint_catalog", fake_endpoint_cat)
    monkeypatch.setattr(judges, "borrowed_catalog", lambda prov, cat, sel: False)
    monkeypatch.setattr(judges, "selected_account_catalog", fake_selected)

    bg = BackgroundTasks()
    out = await judges.judge_model_catalogs(
        _judge_principal("u-j1"),
        "db",
        fake_catalogs,
        _judge_services(
            gateway_route_lifecycle=object(), cheaperinference_byok_enabled=True
        ),
        _judge_request(
            sessionmaker=state_maker,
            endpoint_transport=transport,
            endpoint_resolver=resolver,
        ),
        bg,
        credential_id=selected_cred.credential_id,
    )

    assert recorded["reprobe"]["sessions"] is state_maker
    assert recorded["reprobe"]["defer"] == bg.add_task
    assert recorded["reprobe"]["transport"] is transport
    assert recorded["reprobe"]["resolver"] is resolver
    assert recorded["endpoint_cat"] == ("db", "u-j1", True)
    assert recorded["surface"][2] == frozenset({"cheaperinference"})
    assert recorded["selected_calls"] == [("deepseek", selected_cred.credential_id)]

    by_id = {source.id: source for source in out.sources}
    # Non-owner with runnable own CI key + own_key_routing unlocks cheaperinference.
    assert by_id["cheaperinference"].state == "unavailable"
    assert (
        by_id["cheaperinference"].disabled_reason
        == MODEL_PROVIDERS["cheaperinference"].disabled_reason
    )
    assert by_id["cheaperinference"].credential_required is False
    # Selected key replaced deepseek catalog, flipping it live.
    assert by_id["deepseek"].state == "live"
    assert [m.slug for m in by_id["deepseek"].models] == ["deepseek-chat"]
    assert (
        by_id["deepseek"].own_key_route_prefix
        == MODEL_PROVIDERS["deepseek"].own_key_judge_prefix
    )
    assert (
        by_id["deepseek"].judge_route_prefix
        == MODEL_PROVIDERS["deepseek"].judge_route_prefix
    )
    assert by_id["codex"].state == "live"
    assert by_id["codex"].judge_route_prefix is None
    assert by_id["codex"].credential_required is True
    assert by_id["codex"].effort_selector == MODEL_PROVIDERS["codex"].judge_effort_env
    assert by_id["codex"].effort_values == sorted(
        MODEL_PROVIDERS["codex"].judge_unlisted_levels
    )
    assert by_id["codex"].default_effort == judges.DEFAULT_JUDGE_EFFORT
    assert by_id["openai"].state == "static"
    assert by_id["self-hosted"].credential_required is False
    assert by_id["self-hosted"].default_effort is None

    ci_out = await judges.judge_model_catalogs(
        _judge_principal("u-j1"),
        "db",
        fake_catalogs,
        _judge_services(
            gateway_route_lifecycle=object(), cheaperinference_byok_enabled=True
        ),
        _judge_request(
            sessionmaker=state_maker,
            endpoint_transport=transport,
            endpoint_resolver=resolver,
        ),
        BackgroundTasks(),
        credential_id=ci_cred.credential_id,
    )
    assert recorded["selected_calls"][-1] == (
        "cheaperinference",
        ci_cred.credential_id,
    )
    by_ci_id = {source.id: source for source in ci_out.sources}
    assert by_ci_id["cheaperinference"].state == "live"
    assert by_ci_id["cheaperinference"].disabled_reason is None
    assert [m.slug for m in by_ci_id["cheaperinference"].models] == ["deepseek-chat"]


async def test_judge_model_catalogs_owner_platform_borrowed_and_disabled_paths(
    monkeypatch,
) -> None:
    """Owner fetches platform judge; borrowed_catalog overrides; non-owner locked."""
    ci = MODEL_PROVIDERS["cheaperinference"]
    ds = MODEL_PROVIDERS["deepseek"]
    oa = MODEL_PROVIDERS["openai"]
    fake_catalogs = _fake_catalogs((ci, ds, oa))
    oauth_cred = _cred_row(
        CredentialProvider.OPENAI,
        CredentialKind.OAUTH_SUBSCRIPTION,
        credential_id=uuid4(),
        expires_at=datetime(2099, 1, 1, tzinfo=UTC),
    )
    revoked_cred = _cred_row(
        CredentialProvider.DEEPSEEK,
        CredentialKind.API_KEY,
        credential_id=uuid4(),
        revoked=True,
    )
    platform_called: list[str] = []
    reprobe_seen: list[object] = []
    borrowed_calls: list[tuple[str, object]] = []

    async def record_reprobe(
        sess, secrets, cfg, proxy, *, user_id, defer, sessions, transport, resolver
    ):
        """Record fallback sessionmaker passed to reprobe_stale_endpoints."""
        del sess, secrets, cfg, proxy, user_id, defer, transport, resolver
        reprobe_seen.append(sessions)

    monkeypatch.setattr(deps, "get_sessionmaker", lambda: "fallback-maker")
    monkeypatch.setattr(deps, "reprobe_stale_endpoints", record_reprobe)
    monkeypatch.setattr(judges, "credential_scope", lambda provs, creds: "scope")
    monkeypatch.setattr(
        judges, "endpoint_catalog", lambda *a, **kw: _judge_async(_model_catalog(ci))
    )

    # Branch 1: owner fetches _platform_judge_catalog; borrowed_catalog overrides openai
    monkeypatch.setattr(judges, "may_spend_owner_keys", lambda p, s: True)
    monkeypatch.setattr(
        judges, "list_credentials", lambda *a, **kw: _judge_async([oauth_cred])
    )
    monkeypatch.setattr(
        judges,
        "surface_catalogs",
        lambda *a, **kw: _judge_async(
            ({"deepseek": _model_catalog(ds), "openai": _model_catalog(oa)}, None)
        ),
    )

    async def fake_platform_cat(prov, svc, sess):
        """Record platform catalog fetch and return a GLM-5 model."""
        del svc, sess
        platform_called.append(prov.id)
        return _model_catalog(
            prov,
            models=(
                CatalogModel(
                    provider_model_id="glm-5",
                    harbor_model_name="openai/cheaperinference/glm-5",
                    display_name="GLM-5",
                ),
            ),
        )

    async def fake_borrowed_selected(sess, cats, prov, sel):
        """Record borrowed-catalog override call and return overridden model."""
        del sess, cats
        borrowed_calls.append((prov.id, sel.credential_id))
        return _model_catalog(
            prov,
            credential_id=sel.credential_id,
            models=(
                CatalogModel(
                    provider_model_id="openai-borrowed",
                    harbor_model_name="openai/gpt-borrowed",
                    display_name="OpenAI Borrowed",
                ),
            ),
        )

    monkeypatch.setattr(judges, "_platform_judge_catalog", fake_platform_cat)
    monkeypatch.setattr(judges, "borrowed_catalog", lambda prov, cat, sel: True)
    monkeypatch.setattr(judges, "selected_account_catalog", fake_borrowed_selected)

    owner_out = await judges.judge_model_catalogs(
        _judge_principal("owner"),
        "db",
        fake_catalogs,
        _judge_services(
            gateway_route_lifecycle=None, cheaperinference_byok_enabled=True
        ),
        _judge_request(),
        BackgroundTasks(),
        credential_id=oauth_cred.credential_id,
    )
    assert reprobe_seen == ["fallback-maker"]
    owner_by_id = {s.id: s for s in owner_out.sources}
    assert platform_called == ["cheaperinference"]
    assert [m.slug for m in owner_by_id["cheaperinference"].models] == ["glm-5"]
    assert borrowed_calls == [("openai", oauth_cred.credential_id)]
    assert [m.slug for m in owner_by_id["openai"].models] == ["openai-borrowed"]
    # own_key_routing is False because gateway_route_lifecycle is None
    assert owner_by_id["deepseek"].own_key_route_prefix is None
    assert owner_by_id["deepseek"].disabled_reason == judges.OWN_KEY_JUDGE_OFF_REASON

    # Branch 2: non-owner without CI key + revoked selected key gets OWNERS_JUDGE_REASON
    async def no_revoked_override(*args, **kwargs):
        """Fail if a revoked credential triggers selected_account_catalog."""
        raise AssertionError("revoked credential must not trigger override")

    monkeypatch.setattr(judges, "may_spend_owner_keys", lambda p, s: False)
    monkeypatch.setattr(
        judges, "list_credentials", lambda *a, **kw: _judge_async([revoked_cred])
    )
    monkeypatch.setattr(judges, "borrowed_catalog", lambda prov, cat, sel: False)
    monkeypatch.setattr(judges, "selected_account_catalog", no_revoked_override)
    non_owner_out = await judges.judge_model_catalogs(
        _judge_principal("user-2"),
        "db",
        fake_catalogs,
        _judge_services(
            gateway_route_lifecycle=object(), cheaperinference_byok_enabled=False
        ),
        _judge_request(),
        BackgroundTasks(),
        credential_id=revoked_cred.credential_id,
    )
    non_owner_by_id = {s.id: s for s in non_owner_out.sources}
    assert (
        non_owner_by_id["cheaperinference"].disabled_reason
        == judges.OWNERS_JUDGE_REASON
    )
    assert non_owner_by_id["cheaperinference"].state == "unavailable"
    assert (
        non_owner_by_id["deepseek"].disabled_reason == judges.OWN_KEY_JUDGE_OFF_REASON
    )

    # Branch 3: selected key already backs served row or UUID missing -> skip override
    async def no_duplicate_override(*args, **kwargs):
        """Fail if an already-served or unknown credential overrides served row."""
        raise AssertionError("selected_account_catalog must be skipped here")

    api_key = _cred_row(
        CredentialProvider.DEEPSEEK, CredentialKind.API_KEY, credential_id=uuid4()
    )
    kept_catalog = _model_catalog(
        ds,
        credential_id=api_key.credential_id,
        models=(
            CatalogModel(
                provider_model_id="deepseek-kept",
                harbor_model_name="deepseek/deepseek-kept",
                display_name="DeepSeek Kept",
            ),
        ),
    )
    monkeypatch.setattr(judges, "selected_account_catalog", no_duplicate_override)
    monkeypatch.setattr(
        judges, "list_credentials", lambda *a, **kw: _judge_async([api_key])
    )
    monkeypatch.setattr(
        judges,
        "surface_catalogs",
        lambda *a, **kw: _judge_async(({"deepseek": kept_catalog}, None)),
    )
    for picked_id in (api_key.credential_id, uuid4()):
        out_branch3 = await judges.judge_model_catalogs(
            _judge_principal("user-3"),
            "db",
            _fake_catalogs((ds,)),
            _judge_services(),
            _judge_request(),
            BackgroundTasks(),
            credential_id=picked_id,
        )
        assert [m.slug for m in out_branch3.sources[0].models] == ["deepseek-kept"]


async def _judge_async(value):
    """Awaitable helper returning *value* for judges router monkeypatches."""
    return value


async def test_claude_cli_judge_selects_proxy_snapshot_with_gateway_off(monkeypatch):
    """The judge dropdown and its model list follow the credential the caller chose."""
    from unittest.mock import AsyncMock

    cli = MODEL_PROVIDERS["claude-code"]
    key = _cred_row(cli.credential_provider, CredentialKind.API_PROXY)
    key.proxy_url = "https://proxy.example"
    key.proxy_models = ["claude-haiku-5-5"]
    monkeypatch.setattr(judges, "list_credentials", AsyncMock(return_value=[key]))
    monkeypatch.setattr(judges, "reprobe_after_response", AsyncMock())
    monkeypatch.setattr(
        judges,
        "surface_catalogs",
        AsyncMock(return_value=({cli.id: _model_catalog(cli)}, set())),
    )
    monkeypatch.setattr(judges, "endpoint_catalog", AsyncMock())
    monkeypatch.setattr(judges, "may_spend_owner_keys", lambda *args: False)
    sources = await judges.judge_model_catalogs(
        _judge_principal(),
        AsyncMock(),
        SimpleNamespace(providers={cli.id: cli}, providers_for=lambda _: (cli,)),
        SimpleNamespace(
            settings=SimpleNamespace(cheaperinference_byok_enabled=False),
            gateway_route_lifecycle=None,
        ),
        _judge_request(),
        BackgroundTasks(),
        key.credential_id,
    )
    (source,) = sources.sources
    assert (
        CredentialKind.API_PROXY in source.credential_kinds
        and source.own_key_route_prefix is None
    )
    assert source.id == "claude-code" and source.models[0].slug == "claude-haiku-5-5"
    assert "medium" in source.models[0].efforts
