"""CLI proxy contracts across settings, catalogs and user-funded execution."""

import json
import tomllib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import SecretStr, ValidationError

from ge_api.schemas import TailnetWrite, UserCredentialCreate
from ge_api.services import api_proxy, jobs, plugin_runs
from ge_api.services.credential_vault_options import build_credential_options
from ge_api.services.credentials import register_credential
from ge_api.services.gateway_login_models import _login_registration
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    gateway_channel_for,
)
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
    CredentialShapeRejected,
    usable_kinds_for,
)
from ge_core.pinned_clis import pinned_cli
from ge_core.plugin_exec import gateway_env, gateway_file_texts
from ge_core.ports.gateway_route import GatewayRoutePlan


def test_proxy_credentials_are_offered_only_for_enabled_rex_providers():
    """The vault and launch health must agree on every offered pair."""
    options = build_credential_options(cheaperinference_byok_enabled=True)
    providers = {o.provider.value for o in options if "api_proxy" in o.kinds}
    assert providers == {"anthropic", "openai", "xai", "antigravity", "deepseek"}
    for name in providers:
        assert "api_proxy" in usable_kinds_for(CredentialProvider(name))
    assert all(
        "api_proxy" not in o.kinds
        for o in build_credential_options(cheaperinference_byok_enabled=False)
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("label", "n" * 121),
        ("secret", "tskey-auth-".ljust(4097, "x")),
        ("secret", "tskey-auth-example".ljust(4097)),
    ],
    ids=["network name", "auth key", "before whitespace cleanup"],
)
def test_tailnet_create_and_replacement_reject_oversized_inputs(field, value):
    """Validate the raw fields before either write can scan or store the key."""
    payload = {"label": "network", "secret": "tskey-auth-example", field: value}
    with pytest.raises(ValidationError) as caught:
        TailnetWrite.model_validate(payload)
    assert [error["loc"] for error in caught.value.errors()] == [(field,)]


def test_tailnet_accepts_boundary_values_and_cleans_pasted_keys():
    """The enrollment bounds are inclusive and retain normal paste cleanup."""
    key = "tskey-auth-".ljust(4096, "x")
    assert TailnetWrite(label="n" * 120, secret=key).secret == key
    pasted = TailnetWrite(label="network", secret=" tskey-auth-\nexample ")
    assert pasted.secret == "tskey-auth-example"


def test_proxy_shape():
    """A URL only belongs to a proxy credential."""
    data = dict(provider="openai", kind="api_proxy", secret="a-proxy-key")
    created = UserCredentialCreate.model_validate(
        dict(data, proxy_url="https://example.org:8317/cli/v1/")
    )
    assert created.proxy_url == "https://example.org:8317/cli"
    for url in [
        None,
        "http://example.org",
        "https://127.0.0.1",
        "https://user@example.org",
        "https://example.org?q=secret",
    ]:
        with pytest.raises(ValidationError):
            UserCredentialCreate.model_validate(dict(data, proxy_url=url))
    with pytest.raises(ValidationError):
        UserCredentialCreate.model_validate(
            dict(data, kind="api_key", proxy_url=created.proxy_url)
        )


EXAMPLES = [
    ("openai", "codex", "gpt-5.4"),
    ("anthropic", "claude-code", "claude-opus-4-6"),
    ("antigravity", "antigravity-cli", "gemini-3-pro"),
    ("xai", "grok-build", "grok-4"),
    ("deepseek", "codex", "deepseek-v4-pro"),
]
URL = "https://proxy.example.com/cli"


@pytest.mark.parametrize(("provider", "cli", "model"), EXAMPLES)
async def test_proxy_listing_to_scoped_route(monkeypatch, provider, cli, model):
    """A shared upstream advertises many families. Each login gets its own subset."""
    monkeypatch.setattr(
        api_proxy.SystemResolver, "resolve", AsyncMock(return_value=["1.1.1.1"])
    )
    body = json.dumps({"data": [{"id": name} for _, _, name in EXAMPLES]}).encode()
    request = AsyncMock(return_value=HttpResponse(200, body))
    monkeypatch.setattr(api_proxy.HttpxEndpointTransport, "request", request)
    provider = CredentialProvider(provider)
    listed = await api_proxy.discover_proxy(provider, URL, "proxy-secret")
    request.assert_awaited_once_with(
        "GET",
        f"{URL}/v1/models?client_version={pinned_cli('codex').version}",
        headers={
            "Authorization": "Bearer proxy-secret",
            "Accept": "application/json",
            **(
                {"x-api-key": "proxy-secret", "anthropic-version": "2023-06-01"}
                if provider is CredentialProvider.ANTHROPIC
                else {}
            ),
        },
        resolved_ip="1.1.1.1",
        server_hostname="proxy.example.com",
    )
    assert [m.provider_model_id for m in listed.models] == [model]
    session = AsyncMock()
    session.add = MagicMock()
    session.scalar.return_value = None
    store = AsyncMock()
    store.put.return_value = "vault/proxy"
    credential = await register_credential(
        session,
        store,
        user_id="owner",
        provider=provider,
        kind=CredentialKind.API_PROXY,
        label="proxy",
        secret="proxy-secret",
        salt="test",
        listed=listed,
    )
    credential.credential_id = uuid4()
    assert credential.proxy_url == URL
    assert credential.proxy_models == [model]
    services = SimpleNamespace(
        gateway_route_lifecycle=SimpleNamespace(
            gateway_id="test", secret_ref=lambda rid: f"vault/route/{rid}"
        ),
        settings=SimpleNamespace(cheaperinference_byok_enabled=True),
    )
    plugin_runs.check_pick_credential(cli, credential)
    name = listed.models[0].harbor_model_name
    session.get.return_value = credential
    registry = MagicMock()
    harness = "pi" if provider is CredentialProvider.DEEPSEEK else cli
    channel = gateway_channel_for(harness)
    registry.platform_litellm_plan.return_value = GatewayRoutePlan(
        name,
        channel.harbor_model(name),
        PINNED_HARNESS_PROVIDER_SUPPORT[harness].gateway_protocol,
        channel,
    )
    intent = await jobs._litellm_byok_intent(
        session,
        services.gateway_route_lifecycle,
        registry,
        AsyncMock(),
        job_id=uuid4(),
        submitted_by="owner",
        credential_id=credential.credential_id,
        targets=[],
        agents=[harness],
        models=[name],
        self_hosted={},
        judge_selector=None,
        judge_credential_id=None,
    )
    wire_provider = (
        "anthropic" if provider is CredentialProvider.ANTHROPIC else "openai"
    )
    base = URL if wire_provider == "anthropic" else URL + "/v1"
    assert intent.upstream_model == wire_provider + "/" + model
    assert intent.credential_secret_ref == "vault/proxy"
    assert intent.input_cost_per_token is None
    assert intent.plan.delivery() == channel
    pick = plugin_runs.picked_model(name, None, credential)
    assert pick.cli_model == model
    await jobs.validate_models_for_selected_credential(
        session,
        models=[pick.name],
        selected={CredentialRole.AGENT: credential},
        catalogs=[],
        agents=[cli],
    )
    route = await plugin_runs.freeze_gateway_route(
        session,
        services,
        AsyncMock(),
        credential,
        run_id=uuid4(),
        cli=cli,
        cli_model=model,
    )
    assert route.upstream_model == wire_provider + "/" + model
    assert route.credential_id == credential.credential_id
    assert route.input_cost_per_token is None and route.output_cost_per_token is None
    assert route.secret_ref.startswith("vault/route/")
    assert route.credential_secret_ref == "vault/proxy"
    entry = _login_registration(route, api_base=base, api_key=SecretStr("proxy-secret"))
    assert entry.api_base == base
    assert entry.input_cost_per_token is None and entry.output_cost_per_token is None
    assert "proxy-secret" not in repr(entry)
    monkeypatch.setattr(
        "ge_core.config.get_settings",
        lambda: SimpleNamespace(meter=SimpleNamespace(gateway_hook_token="test-token")),
    )
    pinned = await api_proxy.gateway_base(
        credential, route.catalog_endpoint, entry.api_key
    )
    assert pinned.startswith("http://127.0.0.1:4000/ge-cli/")
    assert pinned.endswith("/v1") == (wire_provider == "openai")
    if wire_provider == "openai":
        from ge_core.adapters.litellm_proxy import ByokModelRegistration

        params = ByokModelRegistration(
            alias=entry.alias,
            upstream_model=entry.upstream_model,
            api_base=pinned,
            api_key=entry.api_key,
            input_cost_per_token=None,
            output_cost_per_token=None,
        ).payload()["litellm_params"]
        assert "reasoning_effort" in params["allowed_openai_params"]
    assert "proxy-secret" not in pinned and "test-token" not in pinned
    with pytest.raises(CredentialShapeRejected, match="changed"):
        await api_proxy.gateway_base(
            credential, "https://elsewhere.example/v1/models", entry.api_key
        )
    with pytest.raises(jobs.JobSubmissionRefused, match="unavailable"):
        await plugin_runs.freeze_gateway_route(
            session,
            services,
            AsyncMock(),
            credential,
            run_id=uuid4(),
            cli=cli,
            cli_model="missing",
        )


async def test_proxy_rejects_private_answers_and_auth_failures(monkeypatch):
    """Never send to mixed DNS answers or return untrusted error text."""
    resolver = AsyncMock(return_value=["1.1.1.1", "10.0.0.1"])
    monkeypatch.setattr(api_proxy.SystemResolver, "resolve", resolver)
    request = AsyncMock(return_value=HttpResponse(401, b"proxy-secret"))
    monkeypatch.setattr(api_proxy.HttpxEndpointTransport, "request", request)
    with pytest.raises(CredentialShapeRejected, match="public"):
        await api_proxy.discover_proxy(CredentialProvider.OPENAI, URL, "proxy-secret")
    with pytest.raises(CredentialShapeRejected, match="out of"):
        await api_proxy.discover_proxy(
            CredentialProvider.OPENAI, URL + "/proxy-secret", "proxy-secret"
        )
    request.assert_not_awaited()
    resolver.return_value = ["1.1.1.1"]
    with pytest.raises(CredentialShapeRejected, match="rejected") as exc:
        await api_proxy.discover_proxy(CredentialProvider.OPENAI, URL, "proxy-secret")
    assert "proxy-secret" not in str(exc.value)


def test_gateway_delivery_for_grok_and_agy():
    """The two formerly sign-in-only CLIs use the GE URL and the scoped key variable."""
    base = "https://ge.example"
    agy = pinned_cli("antigravity-cli").run
    assert agy.api_key_env == "AGY_LLM_GATEWAY_API_KEY"
    assert gateway_env(agy, base_url=base, model="gemini-3-pro") == {
        "AGY_LLM_GATEWAY_URL": base + "/v1",
        "AGY_LLM_GATEWAY_WIRE_PROTOCOL": "openai",
        "AGY_LLM_GATEWAY_MODELS": "gemini-3-pro",
    }
    grok = pinned_cli("grok-build").run
    files = gateway_file_texts(grok, base_url=base, model="grok-4")
    assert tomllib.loads(files[".grok/config.toml"])["model"]["grok-4"] == {
        "base_url": base + "/v1",
        "model": "grok-4",
        "env_key": "OPENAI_API_KEY",
        "api_backend": "chat_completions",
    }


def test_proxy_refresh_wakes_the_owners_picker_and_roster(monkeypatch):
    """A manual refresh may change only the proxy catalog on an existing login."""
    import runpy

    from alembic import op

    from ge_api.testing import API_ROOT

    migration = runpy.run_path(
        str(API_ROOT / "migrations/versions/20261212_api_proxy.py")
    )
    sql = []
    monkeypatch.setattr(op, "execute", sql.append)
    for name in (
        "add_column",
        "alter_column",
        "drop_constraint",
        "create_check_constraint",
    ):
        monkeypatch.setattr(op, name, MagicMock())
    monkeypatch.setattr(op, "f", str)
    migration["upgrade"]()
    statements = " ".join(sql)
    assert "AFTER UPDATE ON user_credentials" in statements
    assert "OLD.proxy_listed_at IS DISTINCT FROM NEW.proxy_listed_at" in statements
    assert "pg_notify('ge_live_changes', 'listings:' || NEW.user_id)" in statements
    assert "agent_verdict_mark(NEW.user_id)" in statements


async def test_proxy_catalog_reuses_user_endpoint_budget(monkeypatch):
    """A large listing retains only distinct, usable models for this provider."""
    from ge_core.adapters.self_hosted_probe import MAX_ENDPOINT_MODELS

    monkeypatch.setattr(api_proxy, "public_address", AsyncMock(return_value="1.1.1.1"))
    names = ["claude-other", "gpt-a", "gpt-a", "gpt-" + "x" * 1000] + [
        f"gpt-{i}" for i in range(MAX_ENDPOINT_MODELS + 1)
    ]
    response = HttpResponse(
        200, json.dumps({"data": [{"id": name} for name in names]}).encode()
    )
    monkeypatch.setattr(
        api_proxy.HttpxEndpointTransport, "request", AsyncMock(return_value=response)
    )
    catalog = await api_proxy.discover_proxy(
        CredentialProvider.OPENAI, URL, "example-key"
    )
    assert {m.provider_model_id for m in catalog.models} == {
        "gpt-a",
        *(f"gpt-{i}" for i in range(MAX_ENDPOINT_MODELS - 1)),
    }


async def test_private_proxy_requires_own_key_and_never_uses_public_dns(monkeypatch):
    """An inaccessible link cannot fall through to the public or host network."""
    from ge_api.services.tailnets import tailnet_key

    session, store = AsyncMock(), AsyncMock()
    session.scalar.return_value = None
    link = uuid4()
    with pytest.raises(CredentialShapeRejected):
        await tailnet_key(session, store, "other-owner", link)
    query = session.scalar.await_args.args[0].compile()
    assert {"other-owner", link} == set(query.params.values())
    assert "revoked_at IS NULL" in str(query)
    store.get.assert_not_awaited()
    dns = AsyncMock()
    monkeypatch.setattr(api_proxy, "public_address", dns)
    with pytest.raises(CredentialShapeRejected):
        await api_proxy.discover_proxy(
            CredentialProvider.OPENAI, URL, "secret-key", tailnet_id=link
        )
    with pytest.raises(CredentialShapeRejected):
        await api_proxy.discover_proxy(
            CredentialProvider.OPENAI,
            URL,
            "secret-key",
            tailnet_id=link,
            auth_key=SecretStr("fake"),
        )
    dns.assert_not_awaited()


async def test_peer_connections_are_separate_for_owners_and_rotations(monkeypatch):
    """Only calls using the same key version, owner link and peer share a socket."""
    from ge_api.services import tailnets

    async def join(identity, host, port, key):
        """Return a distinct socket on every actual join."""
        return tailnets._Connection(
            str(uuid4()), SimpleNamespace(returncode=None, stdin=None)
        )

    monkeypatch.setattr(tailnets, "_connections", {})
    monkeypatch.setattr(tailnets, "_join", join)
    a, b = uuid4(), uuid4()
    key = SecretStr("session")
    host = "https://proxy.test.ts.net:8317"
    async with tailnets.peer_socket(a, key, host) as first:
        async with tailnets.peer_socket(a, key, host) as same:
            assert first == same
        for owner, secret, url in [
            (b, key, host),
            (a, SecretStr("rotated"), host),
            (a, key, "https://other.test.ts.net"),
        ]:
            async with tailnets.peer_socket(owner, secret, url) as separate:
                assert first != separate


async def test_private_gateway_signature_cannot_follow_a_relinked_credential():
    """The private relay rejects an earlier route before joining the new network."""
    from fastapi import HTTPException

    from ge_api.routers.internal_gateway import tailnet_request
    from ge_core.adapters.litellm_proxy import proxy_egress_base

    cid = uuid4()
    old = proxy_egress_base(
        URL, f"tailnet:{cid}:{uuid4()}", SecretStr("client"), "hook"
    )
    row = SimpleNamespace(
        user_id="owner", proxy_url=URL, tailnet_id=uuid4(), secret_ref="proxy"
    )
    session = AsyncMock()
    session.scalar.side_effect = [row, "key-ref"]
    services = MagicMock()
    services.settings.meter.gateway_hook_token = "hook"
    services.secrets.get = AsyncMock(side_effect=["client", "tskey-auth-synthetic"])
    with pytest.raises(HTTPException) as exc:
        await tailnet_request(
            MagicMock(), session, services, cid, "responses", old.split("/")[-2], "hook"
        )
    assert exc.value.status_code == 403


def test_proxy_rate_schema_preserves_complete_quotes_and_history(monkeypatch):
    """An estimate has both rates and a timestamp, or none of them."""
    import runpy

    from alembic import op

    from ge_api.db.tables import JobModelTarget
    from ge_api.testing import API_ROOT

    migration = runpy.run_path(
        str(API_ROOT / "migrations/versions/20261212_api_proxy.py")
    )
    operations = MagicMock()
    for name in (
        "execute",
        "alter_column",
        "create_check_constraint",
        "drop_constraint",
        "add_column",
        "drop_column",
    ):
        monkeypatch.setattr(op, name, getattr(operations, name))
    monkeypatch.setattr(op, "f", str)
    migration["upgrade"]()
    checks = {
        c.name: str(c.sqltext)
        for c in JobModelTarget.__table__.constraints
        if hasattr(c, "sqltext")
    }
    name = "ck_job_model_targets_price_complete"
    assert name in checks
    for column in ("input_usd_per_token", "output_usd_per_token", "price_observed_at"):
        assert f"{column} IS NULL" in checks[name]
        assert f"{column} IS NOT NULL" in checks[name]
    operations.create_check_constraint.assert_any_call(
        name, "job_model_targets", checks[name]
    )
    operations.reset_mock()
    migration["downgrade"]()
    statement = operations.mock_calls[0].args[0]
    assert "RAISE EXCEPTION" in statement
    for table in (
        "job_model_targets",
        "user_credentials",
        "job_gateway_routes",
        "plugin_run_gateway_routes",
        "gateway_login_models",
    ):
        assert table in statement


async def test_failed_join_keeps_queued_and_new_requests_serialized(monkeypatch):
    """A third request must wait behind the retry after the first join fails."""
    import asyncio

    from ge_api.services import tailnets

    link = uuid4()
    first, retry, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def join(identity, host, port, key):
        """Fail the first attempt and hold the second until another request arrives."""
        nonlocal calls
        calls += 1
        if calls == 1:
            first.set()
            await release.wait()
            raise CredentialShapeRejected("offline")
        retry.set()
        await finish.wait()
        return tailnets._Connection(
            "socket", SimpleNamespace(returncode=None, stdin=None)
        )

    async def connect(started):
        """Signal entry before waiting for the shared peer."""
        started.set()
        async with tailnets.peer_socket(
            link, SecretStr("key"), "https://peer.example.ts.net"
        ) as path:
            return path

    monkeypatch.setattr(tailnets, "_connections", {})
    monkeypatch.setattr(tailnets, "_join", join)
    queued, arrived, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    initial = asyncio.create_task(connect(asyncio.Event()))
    await first.wait()
    second = asyncio.create_task(connect(queued))
    await queued.wait()
    release.set()
    with pytest.raises(CredentialShapeRejected, match="offline"):
        await initial
    await retry.wait()
    third = asyncio.create_task(connect(arrived))
    await arrived.wait()
    finish.set()
    assert await asyncio.gather(second, third) == ["socket", "socket"]
    assert calls == 2


async def test_proxy_effort_uses_the_saved_listing_for_run_and_picker():
    """The picker and task admission see the same saved Codex levels."""
    from ge_api.services.agents import _own_key_route
    from ge_api.services.credential_vault_options import build_credential_display_facts
    from ge_core.credentials.usage import unsupported_usage

    credential = SimpleNamespace(
        credential_id=uuid4(),
        kind=CredentialKind.API_PROXY,
        provider=CredentialProvider.OPENAI,
        proxy_url=URL,
        proxy_models=["gpt-6-luna", "gpt-image-2.6"],
        proxy_listed_at=None,
        label="work",
    )
    catalog = api_proxy.proxy_catalog(credential)
    assert [m.provider_model_id for m in catalog.models] == ["gpt-6-luna"]
    route = _own_key_route(credential, catalog, models=True)
    assert "xhigh" in route.catalog.models[0].efforts
    assert route.catalog.models[0].provider == "openai"
    assert "reasoning_effort" in route.catalog.models[0].supported_parameters
    served = await jobs.gateway_option_models(
        AsyncMock(),
        "codex",
        "openai/gpt-6-luna",
        session=AsyncMock(),
        credential=credential,
    )
    assert jobs.launch_option_kwargs(
        None,
        agent="codex",
        agent_options={"reasoning_effort": "xhigh"},
        catalog_models=served,
        gateway_provider="openai",
    ) == {"reasoning_effort": "xhigh"}
    with pytest.raises(jobs.JobSubmissionRefused):
        await jobs.gateway_option_models(
            AsyncMock(),
            "codex",
            "openai/gpt-6-other",
            session=AsyncMock(),
            credential=credential,
        )
    facts = build_credential_display_facts(gateway_base_url="https://gateway.test")
    assert (
        facts["openai:api_proxy"]["gateway_env"]["OPENAI_BASE_URL"]
        == "https://gateway.test/k/{credential_name}/v1"
    )
    assert (
        "Refresh models"
        in unsupported_usage(credential.provider, credential.kind).detail
    )


async def test_codex_proxy_capabilities_survive_a_refresh(monkeypatch):
    """Only the visible model's public capabilities survive the Codex response."""
    body = json.dumps(
        {
            "models": [
                {
                    "slug": "gpt-6-luna",
                    "visibility": "list",
                    "display_name": "proxy-secret",
                    "context_window": 272000,
                    "input_modalities": ["text", "image"],
                    "default_reasoning_level": "medium",
                    "supported_reasoning_levels": [
                        {"effort": level}
                        for level in ("low", "medium", "high", "xhigh", "max")
                    ],
                },
                {"slug": "gpt-6-internal", "visibility": "hide"},
                {
                    "slug": "gpt-6-plain",
                    "visibility": "list",
                    "supported_reasoning_levels": [],
                },
            ]
        }
    ).encode()
    monkeypatch.setattr(
        api_proxy.SystemResolver, "resolve", AsyncMock(return_value=["1.1.1.1"])
    )
    monkeypatch.setattr(
        api_proxy.HttpxEndpointTransport,
        "request",
        AsyncMock(return_value=HttpResponse(200, body)),
    )
    provider = CredentialProvider.OPENAI
    listed = await api_proxy.discover_proxy(provider, URL, "proxy-secret")
    assert listed.endpoint == URL + "/v1/models"
    credential = SimpleNamespace(
        credential_id=uuid4(), provider=provider, proxy_url=URL
    )
    api_proxy.store_proxy_catalog(credential, listed)
    assert credential.proxy_models == ["gpt-6-luna", "gpt-6-plain"]
    assert "proxy-secret" not in json.dumps(credential.proxy_capabilities)
    luna, plain = api_proxy.proxy_catalog(credential).models
    assert luna.efforts == ("low", "medium", "high", "xhigh", "max")
    assert luna.default_effort == "medium"
    assert luna.context_length == 272000
    assert luna.input_modalities == ("text", "image")
    assert not plain.efforts


def test_proxy_changes_wake_named_routes(monkeypatch):
    """Refresh and key edits use the existing gateway sync queue."""
    import runpy

    from alembic import op

    from ge_api.testing import API_ROOT

    migration = runpy.run_path(
        str(API_ROOT / "migrations/versions/20261214_proxy_routes.py")
    )
    sql = []
    monkeypatch.setattr(op, "execute", sql.append)
    monkeypatch.setattr(op, "add_column", MagicMock())
    migration["upgrade"]()
    statements = " ".join(sql)
    assert "NEW.kind = 'api_proxy'" in statements
    assert "EXECUTE FUNCTION gateway_sync_saved_key()" in statements
    for field in (
        "secret_ref",
        "fingerprint",
        "label",
        "revoked_at",
        "proxy_listed_at",
        "proxy_url",
        "tailnet_id",
    ):
        assert f"OLD.{field}" in statements
        assert f"NEW.{field}" in statements


@pytest.mark.parametrize(("provider", "cli", "model"), EXAMPLES)
async def test_all_families_take_efforts_from_the_same_proxy_listing(
    monkeypatch, provider, cli, model
):
    """One client may serve several families with different per-model levels."""
    body = json.dumps(
        {
            "models": [
                {
                    "slug": name,
                    "visibility": "list",
                    "supported_reasoning_levels": [{"effort": "high"}],
                }
                for _, _, name in EXAMPLES
            ]
        }
    ).encode()
    monkeypatch.setattr(api_proxy, "public_address", AsyncMock(return_value="1.1.1.1"))
    request = AsyncMock(return_value=HttpResponse(200, body))
    monkeypatch.setattr(api_proxy.HttpxEndpointTransport, "request", request)
    listed = await api_proxy.discover_proxy(
        CredentialProvider(provider), URL, "proxy-secret"
    )
    assert [(m.provider_model_id, m.efforts) for m in listed.models] == [
        (model, ("high",))
    ]
    request.assert_awaited_once()


async def test_plain_listing_retry_is_only_for_an_unsupported_query(monkeypatch):
    """A strict proxy can reject client_version and still list its IDs."""
    monkeypatch.setattr(api_proxy, "public_address", AsyncMock(return_value="1.1.1.1"))
    request = AsyncMock(
        side_effect=[
            HttpResponse(400, b""),
            HttpResponse(200, b'{"data":[{"id":"deepseek-flash"}]}'),
        ]
    )
    monkeypatch.setattr(api_proxy.HttpxEndpointTransport, "request", request)
    listed = await api_proxy.discover_proxy(
        CredentialProvider.DEEPSEEK, URL, "proxy-secret"
    )
    assert [call.args[1] for call in request.await_args_list] == [
        f"{URL}/v1/models?client_version={pinned_cli('codex').version}",
        URL + "/v1/models",
    ]
    assert listed.models[0].provider_model_id == "deepseek-flash"
