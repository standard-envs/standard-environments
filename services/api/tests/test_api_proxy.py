"""CLI proxy contracts across settings, catalogs and user-funded execution."""

import json
import tomllib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from credential_vault_support import stored_key
from pydantic import SecretStr, ValidationError

from ge_api.schemas import TailnetWrite, UserCredentialCreate
from ge_api.services import api_proxy, credentials, jobs, plugin_runs
from ge_api.services.credential_vault_options import build_credential_options
from ge_api.services.credentials import register_credential
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.harbor.provider_support import (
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


def test_proxy_credentials_are_independent_of_gateway():
    """The vault and launch health must agree on every offered pair."""
    options = build_credential_options(cheaperinference_byok_enabled=True)
    providers = {o.provider.value for o in options if "api_proxy" in o.kinds}
    assert providers == {"anthropic", "openai", "xai", "antigravity", "deepseek"}
    for name in providers:
        assert "api_proxy" in usable_kinds_for(CredentialProvider(name))
    assert {
        o.provider.value
        for o in build_credential_options(cheaperinference_byok_enabled=False)
        if "api_proxy" in o.kinds
    } == providers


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
async def test_proxy_listing_to_cli(monkeypatch, provider, cli, model):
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
    from ge_api.services import agents, credentials

    services = SimpleNamespace(gateway_route_lifecycle=None)
    plugin_runs.check_pick_credential(cli, credential)
    assert api_proxy.gateway_provider(credential) is None
    assert not plugin_runs.picks_through_gateway(cli, credential)
    name = listed.models[0].harbor_model_name
    pick = plugin_runs.picked_model(name, None, credential)
    assert pick.cli_model == model
    catalog = await agents._native_catalog_for(
        credential,
        session=session,
        definition=SimpleNamespace(name=cli),
        catalogs=MagicMock(),
        served={},
        provider_by_credential_path={},
        catalog_by_credential_path={},
    )
    assert catalog.models[0].provider_model_id == model
    assert catalog.choices == [name]
    await jobs.validate_models_for_selected_credential(
        session,
        models=[pick.name],
        selected={CredentialRole.AGENT: credential},
        catalogs=[],
        agents=[cli],
    )
    assert (
        await plugin_runs.freeze_gateway_route(
            session,
            services,
            None,
            credential,
            run_id=uuid4(),
            cli=cli,
            cli_model=model,
        )
        is None
    )
    monkeypatch.setattr(
        credentials,
        "_runnable_secret",
        AsyncMock(return_value=(credential, "proxy-secret", None)),
    )
    monkeypatch.setattr(credentials, "record_credential_use", AsyncMock())
    material = await credentials.resolve_for_run(
        session,
        store,
        credential_id=credential.credential_id,
        user_id="owner",
        harness=cli,
    )
    channel = gateway_channel_for(cli)
    assert material.env[channel.api_key_env] == "proxy-secret"
    assert material.env[channel.base_url_env] == (
        URL if provider is CredentialProvider.ANTHROPIC else URL + "/v1"
    )
    assert "proxy-secret" not in repr(material)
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


async def test_private_cli_key_cannot_follow_a_relinked_credential():
    """The private relay rejects an earlier route before joining the new network."""
    from fastapi import HTTPException

    from ge_api.routers.cli_proxy import cli_tailnet

    cid = uuid4()
    row = SimpleNamespace(
        credential_id=cid,
        user_id="owner",
        proxy_url=URL,
        tailnet_id=uuid4(),
        secret_ref="proxy",
    )
    old = api_proxy.proxy_key(
        row, "client", api_proxy.ProxyUse("review", "code-review", ("gpt-5",))
    )
    row.tailnet_id = uuid4()
    session = AsyncMock()
    session.scalar.side_effect = [row, "key-ref"]
    services = MagicMock()
    services.settings.meter.gateway_hook_token = "hook"
    services.secrets.get = AsyncMock(side_effect=["client", "tskey-auth-synthetic"])
    with pytest.raises(HTTPException) as exc:
        await cli_tailnet(
            SimpleNamespace(headers={"authorization": "Bearer " + old}),
            session,
            services,
            cid,
            "responses",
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


@pytest.mark.parametrize(
    ("cli", "provider", "model", "refusal"),
    [
        ("antigravity-cli", "antigravity", "gemini-3.8-flash-low", None),
        ("antigravity-cli", "antigravity", "deepseek-flash", jobs.JobSubmissionRefused),
        (
            "antigravity-cli",
            "deepseek",
            "deepseek-flash",
            credentials.CredentialUnusable,
        ),
        ("claude-code", "deepseek", "deepseek-flash", None),
    ],
)
async def test_regular_proxy_admission_uses_the_harness_catalog(
    monkeypatch, cli, provider, model, refusal
):
    """The same proxy preferences hold when a run names a credential and model."""
    from ge_cli_core.models.model_providers import provider_for_harness

    native = provider_for_harness(cli)
    assert native is not None
    monkeypatch.setattr(
        credentials,
        "credential_requirements_for_agents",
        lambda _: [(native.credential_provider, frozenset(native.cli_kinds))],
    )
    key = stored_key(
        CredentialProvider(provider),
        CredentialKind.API_PROXY,
        secret_ref="test-proxy",
        proxy_url=URL,
    )
    listing = api_proxy.make_catalog(key.provider, URL, [model], key.created_at, key)
    api_proxy.store_proxy_catalog(key, listing)
    monkeypatch.setattr(
        credentials, "assert_usable_for_run", AsyncMock(return_value=key)
    )
    session = AsyncMock()

    async def admit():
        """Select and validate through the ordinary launch rules."""
        selected = await credentials.select_credentials_for_job(
            session,
            user_id="owner",
            agents=[cli],
            agent_credential_id=key.credential_id,
        )
        return await jobs.validate_models_for_selected_credential(
            session,
            models=[listing.models[0].harbor_model_name],
            selected=selected,
            agents=[cli],
            catalogs=[],
        )

    if refusal is None:
        served = await admit()
        assert (
            served[api_proxy.proxy_provider(key).id].models[0].provider_model_id
            == model
        )
    else:
        with pytest.raises(refusal):
            await admit()


async def test_proxy_effort_uses_the_saved_listing_for_run_and_picker():
    """The picker and task admission see the same saved Codex levels."""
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
    served = await jobs.validate_models_for_selected_credential(
        AsyncMock(),
        models=["openai/gpt-6-luna"],
        selected={CredentialRole.AGENT: credential},
        agents=["codex"],
        catalogs=[],
    )
    assert "xhigh" in served["codex"].models[0].efforts
    assert jobs.launch_option_kwargs(
        api_proxy.MODEL_PROVIDERS["codex"],
        agent="codex",
        agent_options={"reasoning_effort": "xhigh"},
        catalog_models=served["codex"].models,
    ) == {"reasoning_effort": "xhigh"}
    with pytest.raises(jobs.JobSubmissionRefused):
        await jobs.validate_models_for_selected_credential(
            AsyncMock(),
            models=["openai/gpt-6-other"],
            selected={CredentialRole.AGENT: credential},
            agents=["codex"],
            catalogs=[],
        )
    facts = build_credential_display_facts(gateway_base_url="https://gateway.test")
    assert facts["openai:api_proxy"]["gateway_env"] is None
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
    assert [call.args[1] for call in request.await_args_list] == [
        f"{URL}/v1/models?client_version={pinned_cli('codex').version}",
        URL + "/v1/models",
    ]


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


@pytest.mark.parametrize("paired", [False, True])
async def test_benchmark_child_binds_both_cli_proxies_without_litellm(
    monkeypatch, paired
):
    """Exercise task admission, credential selection and the separate judge channel."""
    from ge_api.db.tables import Task, UserCredential
    from ge_api.services import credentials
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings
    from ge_core.models.review import ReviewState
    from ge_core.models.task import TaskVisibility

    agent, judge = [
        UserCredential(
            credential_id=uuid4(),
            user_id="owner",
            proxy_url=URL,
            proxy_models=[slug],
            kind=CredentialKind.API_PROXY,
            provider=CredentialProvider(provider),
            label=provider,
            secret_ref="vault/" + provider,
        )
        for provider, slug in (
            ("openai", "gpt-6-luna"),
            ("anthropic", "claude-haiku-5-5"),
        )
    ]
    from ge_core.ports.model_gateway import ModelTarget

    agent.proxy_models.append("gpt-6")
    rows = {row.credential_id: row for row in (agent, judge)}
    session = AsyncMock()
    session.add = MagicMock()
    session.get.side_effect = lambda table, key, **kw: rows.get(key)
    session.scalar.return_value = None
    session.scalars.return_value = []
    task = Task(
        task_id=uuid4(),
        org="owner",
        name="benchmark-child",
        version=1,
        digest="sha256:" + "b" * 64,
        archive_digest="sha256:" + "a" * 64,
        contributor_id="owner",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
    )
    catalogs = MagicMock()
    catalogs.provider_for_harness.side_effect = lambda name: (
        api_proxy.MODEL_PROVIDERS.get(name)
    )
    lifecycle = MagicMock()
    from ge_core.harbor.provider_support import harness_credential_kinds

    monkeypatch.setattr(
        credentials,
        "native_agent_definitions",
        lambda: [
            SimpleNamespace(
                name="codex",
                credential_provider=agent.provider,
                credential_kinds=harness_credential_kinds("codex", agent.provider),
                discovery_fallback=False,
                error=None,
            )
        ],
    )
    monkeypatch.setattr(
        jobs, "native_agent_definitions", credentials.native_agent_definitions
    )
    job = await jobs.submit_task_job(
        session,
        task,
        may_spend_owner_keys=False,
        meter=NoopCostMeter(MeterSettings(default_max_job_usd=10.0)),
        model_catalogs=(),
        keeps_default_effort=paired,
        agents=[] if paired else ["codex"],
        models=None if paired else ["openai/gpt-6-luna"],
        targets=[
            ModelTarget("codex", "openai/gpt-6-luna"),
            ModelTarget("pi", "openai/gpt-6"),
        ]
        if paired
        else None,
        credential_id=agent.credential_id,
        judge_credential_id=judge.credential_id,
        env={
            "REWARDKIT_JUDGE": "claude-code",
            "REWARDKIT_MODEL": "claude-haiku-5-5",
            "CLAUDE_CODE_MODEL_EFFORT": "medium",
        },
        platform_gateway=None,
        gateway_lifecycle=lifecycle,
        cheaperinference_byok_enabled=True,
        agent_options=None if paired else {"reasoning_effort": "xhigh"},
        catalogs=catalogs,
        submitted_by="owner",
        environment="gcpbatch",
        run_group_id=uuid4(),
    )
    assert job.gateway_route is None and not lifecycle.mock_calls
    if paired:
        assert job.harbor_job_config["agents"] == [
            {"name": "codex", "model_name": "openai/gpt-6-luna"},
            {"name": "pi", "model_name": "openai/gpt-6"},
        ]
        return
    assert job.harbor_job_config["agents"] == [
        {
            "name": "codex",
            "model_name": "openai/gpt-6-luna",
            "kwargs": {"reasoning_effort": "xhigh"},
        }
    ]
    assert {r.name: r.value for r in job.env}["REWARDKIT_JUDGE"] == "claude-code"
    bindings = {b.role: b.credential_id for b in job.credentials}
    assert bindings == {
        CredentialRole.AGENT: agent.credential_id,
        CredentialRole.JUDGE: judge.credential_id,
    }
    monkeypatch.setattr(credentials, "record_credential_use", AsyncMock())
    store = AsyncMock()
    store.get.side_effect = lambda ref: ref + "-key"
    materials = await credentials.resolve_job_credentials(
        session, store, bindings=bindings, user_id="owner", harness="codex"
    )
    assert materials[CredentialRole.AGENT].env == {
        "OPENAI_API_KEY": "vault/openai-key",
        "OPENAI_BASE_URL": URL + "/v1",
    }
    assert materials[CredentialRole.JUDGE].env == {
        "ANTHROPIC_API_KEY": "vault/anthropic-key",
        "ANTHROPIC_BASE_URL": URL,
    }
    assert "CLAUDE_CODE_OAUTH_TOKEN" in materials[CredentialRole.JUDGE].unset


@pytest.mark.parametrize(
    ("agent", "model", "expected", "kwargs"),
    [
        (
            "grok-build",
            "xai/grok-4",
            "openai/grok-4",
            {"model_api_format": "openai_chat_completions"},
        ),
        (
            "pi",
            "deepseek/deepseek-v4-pro",
            "openai/deepseek-v4-pro",
            {"model_api": "openai-completions"},
        ),
        ("claude-code", "anthropic/claude-haiku-5-5", "claude-haiku-5-5", {}),
        ("antigravity-cli", "antigravity/gemini-3-pro", "openai/gemini-3-pro", {}),
    ],
)
def test_proxy_launch_uses_client_protocol(agent, model, expected, kwargs):
    """Harbor's transport prefix belongs to the chosen CLI."""
    from ge_core.harbor.provider_support import proxy_launch

    assert proxy_launch(agent, model, {"effort": "high"}) == (
        expected,
        {**kwargs, "effort": "high"},
    )


def test_proxy_skips_gateway_only_clients():
    """A LiteLLM-only adapter cannot carry a direct CLI session."""
    from ge_core.harbor.provider_support import supports_proxy

    assert not supports_proxy("nemo-agent")
    assert not supports_proxy("kimi-code")


async def test_analysis_lists_a_compatible_proxy(monkeypatch):
    """An analysis on a different provider's CLI still uses its original client."""
    from ge_api.services import credentials

    proxy = SimpleNamespace(
        kind=CredentialKind.API_PROXY, provider=CredentialProvider.DEEPSEEK
    )
    monkeypatch.setattr(
        credentials,
        "credential_requirements_for_agents",
        lambda agents: [
            (CredentialProvider.OPENAI, frozenset({CredentialKind.API_KEY}))
        ],
    )
    monkeypatch.setattr(
        credentials, "list_credentials", AsyncMock(return_value=[proxy])
    )
    _, choices = await credentials.candidate_credentials_for_agent(
        AsyncMock(), user_id="owner", agent="codex"
    )
    assert choices == [proxy]


@pytest.mark.parametrize(
    ("provider", "cli", "slug", "transport", "required"),
    [
        ("openai", "codex", "openai/gpt-6-luna", "openai/gpt-6-luna", {}),
        (
            "anthropic",
            "claude-code",
            "anthropic/claude-haiku-5-5",
            "claude-haiku-5-5",
            {},
        ),
        (
            "antigravity",
            "antigravity-cli",
            "antigravity/gemini-3-pro",
            "openai/gemini-3-pro",
            {},
        ),
        (
            "xai",
            "grok-build",
            "xai/grok-4",
            "openai/grok-4",
            {"model_api_format": "openai_chat_completions"},
        ),
        (
            "deepseek",
            "pi",
            "deepseek/deepseek-v4-pro",
            "openai/deepseek-v4-pro",
            {"model_api": "openai-completions"},
        ),
    ],
)
def test_harbor_role_hosts_and_transport(
    tmp_path, provider, cli, slug, transport, required
):
    """Restricted tasks give each role access to its own endpoint."""
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.ports.runner import JobSpec

    def material(provider, role, harness):
        """Resolve a separate public connection per role."""
        key = SimpleNamespace(
            provider=CredentialProvider(provider),
            kind=CredentialKind.API_PROXY,
            tailnet_id=None,
            proxy_url="https://" + role + ".example.org/prefix",
        )
        return api_proxy.proxy_material(key, role + "-client-secret", harness)

    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": cli, "model_name": slug}]},
        credential=material(provider, "agent", cli),
        judge_credential=material("anthropic", "judge", None),
        extra_env={
            "REWARDKIT_JUDGE": "claude-code",
            "REWARDKIT_MODEL": "claude-haiku-5-5",
        },
    )
    config = runner._render_config(spec)
    agent = config["agents"][0]
    assert {"agent.example.org"} <= set(agent["extra_allowed_hosts"])
    assert "judge.example.org" not in agent["extra_allowed_hosts"]
    assert "agent.example.org" not in config["environment"]["extra_allowed_hosts"]
    assert config["verifier"]["extra_allowed_hosts"] == ["judge.example.org"]
    assert agent["model_name"] == transport
    assert agent.get("kwargs", {}) == required
    assert "client-secret" not in str(config)
    a, v = runner._credential_channels(spec, tmp_path)
    assert (
        "agent-client-secret" in a.env.values()
        and "judge-client-secret" not in a.env.values()
    )
    assert (
        "judge-client-secret" in v.env.values()
        and "agent-client-secret" not in v.env.values()
    )


@pytest.mark.parametrize(
    "clients",
    [
        ("codex", "copilot-cli"),
        ("copilot-cli", "codex"),
        ("nop", "codex", "copilot-cli"),
    ],
)
def test_multi_harness_proxy_delivery(tmp_path, clients):
    """A shared agent credential must arrive under each selected CLI's own names."""
    from ge_cli_core.harbor.supervisor import _inject_channels
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.ports.runner import JobSpec

    key = SimpleNamespace(
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_PROXY,
        tailnet_id=None,
        proxy_url=URL,
    )
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": cli} for cli in clients]},
        credential=api_proxy.proxy_material(key, "client-secret", None),
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    config = runner._render_config(spec)
    channels = runner._credential_channels(spec, tmp_path)
    _inject_channels(config, *channels)
    env = {a["name"]: a["env"] for a in config["agents"]}
    assert env["copilot-cli"]["COPILOT_PROVIDER_API_KEY"] == "client-secret"
    assert env["copilot-cli"]["COPILOT_PROVIDER_BASE_URL"] == URL + "/v1"
    assert env["copilot-cli"]["COPILOT_PROVIDER_TYPE"] == "openai"
    assert env["codex"]["OPENAI_API_KEY"] == "client-secret"
    assert env["codex"]["OPENAI_BASE_URL"] == URL + "/v1"
    assert "COPILOT_PROVIDER_API_KEY" not in env["codex"]
    assert "OPENAI_API_KEY" not in env["copilot-cli"]
    assert "client-secret" not in env.get("nop", {}).values()
    assert "client-secret" not in channels[1].env.values()
    assert "client-secret" not in repr(channels)


def test_proxy_credentialless_entry_gets_no_agent_key(tmp_path):
    """A verifier-only job must not give a nop agent the judge's connection."""
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.ports.runner import JobSpec

    key = SimpleNamespace(
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_PROXY,
        tailnet_id=None,
        proxy_url=URL,
    )
    material = api_proxy.proxy_material(key, "client-secret", None)
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": "nop"}]},
        credential=material,
        judge_credential=material,
    )
    agent, judge = LocalHarborRunner(tmp_path, harbor_bin="true")._credential_channels(
        spec, tmp_path
    )
    assert "client-secret" not in agent.env.values()
    assert judge.env["OPENAI_API_KEY"] == "client-secret"


async def test_concurrent_private_streams_share_only_their_peer_pool(monkeypatch):
    """One peer shares a pool until the final private stream closes."""
    from ge_api.services import tailnets

    async def join(*args):
        """Open one socket for each network and peer."""
        return tailnets._Connection(str(uuid4()), SimpleNamespace(returncode=None))

    monkeypatch.setattr(tailnets, "_connections", {})
    monkeypatch.setattr(tailnets, "_join", join)
    network, key, url = uuid4(), SecretStr("test"), "https://proxy.example.ts.net"
    async with tailnets.peer_transport(network, key, url) as first:
        close = AsyncMock()
        monkeypatch.setattr(first, "aclose", close)
        async with tailnets.peer_transport(network, key, url) as second:
            assert first is second
        close.assert_not_awaited()
        async with tailnets.peer_transport(uuid4(), key, url) as other:
            assert other is not first
    close.assert_awaited_once_with()


@pytest.mark.parametrize("rich", [False, True])
@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        ("anthropic", ["claude-opus-5-5"]),
        ("antigravity", ["claude-opus-5-5-medium", "gemini-3-pro"]),
        ("openai", ["gpt-6-luna"]),
    ],
)
async def test_proxy_owner_selects_models_before_saving(
    monkeypatch, rich, provider, expected
):
    """The same Claude family appears under two logins in a shared catalog."""
    rows = [
        {"id": "claude-opus-5-5", "owned_by": "anthropic"},
        {"id": "claude-opus-5-5-medium", "owned_by": "antigravity"},
        {"id": "gemini-3-pro", "owned_by": "antigravity"},
        {"id": "gpt-6-luna", "owned_by": "openai"},
        {"id": "gpt-image-2", "owned_by": "openai"},
    ]
    responses = [HttpResponse(200, json.dumps({"data": rows}).encode())]
    if rich:
        models = [
            {
                "slug": row["id"],
                "visibility": "list",
                "context_window": 200000,
                "supported_reasoning_levels": [{"effort": "medium"}],
            }
            for row in rows
        ]
        models.append({"slug": "claude-hidden", "visibility": "hide"})
        responses.insert(0, HttpResponse(200, json.dumps({"models": models}).encode()))
    monkeypatch.setattr(api_proxy, "public_address", AsyncMock(return_value="1.1.1.1"))
    request = AsyncMock(side_effect=responses)
    monkeypatch.setattr(api_proxy.HttpxEndpointTransport, "request", request)
    family = CredentialProvider(provider)
    listing = await api_proxy.discover_proxy(family, URL, "proxy-secret")
    credential = SimpleNamespace(credential_id=uuid4(), provider=family, proxy_url=URL)
    api_proxy.store_proxy_catalog(credential, listing)
    saved = api_proxy.proxy_catalog(credential)
    assert [m.provider_model_id for m in saved.models] == expected
    assert [m.harbor_model_name for m in saved.models] == [
        f"{provider}/{name}" for name in expected
    ]
    if rich:
        assert request.await_args_list[1].args[1] == URL + "/v1/models"
        assert all(
            call.kwargs["resolved_ip"] == "1.1.1.1" for call in request.await_args_list
        )
        assert all(
            m.context_length == 200000 and m.efforts == ("medium",)
            for m in saved.models
        )


def test_legacy_mixed_proxy_catalog():
    """Old snapshots stored the whole proxy list under each credential."""
    key = SimpleNamespace(
        credential_id=uuid4(),
        provider=CredentialProvider.ANTHROPIC,
        proxy_url=URL,
        proxy_listed_at=None,
        proxy_capabilities=None,
        proxy_models=["claude-opus-5-5", "gpt-6", "gemini-3-pro"],
    )
    assert [m.provider_model_id for m in api_proxy.proxy_catalog(key).models] == [
        "claude-opus-5-5"
    ]


@pytest.mark.parametrize(
    ("harness", "allowed"),
    [
        ("claude-code", ["anthropic"]),
        ("antigravity-cli", ["antigravity"]),
        ("codex", ["openai", "deepseek"]),
        ("grok-build", ["xai", "deepseek"]),
    ],
)
async def test_proxy_harness_choices(monkeypatch, harness, allowed):
    """Native proxy routes follow the harness while generic clients retain choices."""
    from ge_api.services import credentials
    from ge_cli_core.models.model_providers import provider_for_harness

    native = provider_for_harness(harness)
    monkeypatch.setattr(
        credentials,
        "credential_requirements_for_agents",
        lambda _: [(native.credential_provider, frozenset(native.cli_kinds))],
    )
    monkeypatch.setattr(credentials, "supports_proxy", lambda _: True)
    keys = [
        SimpleNamespace(kind=CredentialKind.API_PROXY, provider=CredentialProvider(p))
        for p, _, _ in EXAMPLES
    ]
    monkeypatch.setattr(credentials, "list_credentials", AsyncMock(return_value=keys))
    _, choices = await credentials.candidate_credentials_for_agent(
        AsyncMock(), user_id="owner", agent=harness
    )
    assert [c.provider.value for c in choices] == allowed


def test_generic_proxy_client_keeps_explicit_provider_choices():
    """Pi has no fixed upstream and can still use different proxy providers."""
    from ge_core.harbor.provider_support import offers_proxy

    assert offers_proxy("pi", CredentialProvider.ANTHROPIC)
    assert offers_proxy("pi", CredentialProvider.DEEPSEEK)


@pytest.mark.parametrize(
    "failure",
    [
        HttpResponse(401, b""),
        HttpResponse(500, b""),
        HttpResponse(200, b"invalid"),
        OSError(),
    ],
)
async def test_optional_owner_failure_keeps_rich_listing(monkeypatch, failure):
    """A working versioned catalog can be the proxy's only supported format."""
    models = [
        {"slug": "claude-opus-5-5", "visibility": "list", "context_window": 200000},
        {"slug": "claude-other", "owned_by": "antigravity", "visibility": "list"},
        {"slug": "gpt-6", "visibility": "list"},
    ]
    rich = HttpResponse(200, json.dumps({"models": models}).encode())
    monkeypatch.setattr(api_proxy, "public_address", AsyncMock(return_value="1.1.1.1"))
    request = AsyncMock(side_effect=[rich, failure])
    monkeypatch.setattr(api_proxy.HttpxEndpointTransport, "request", request)
    catalog = await api_proxy.discover_proxy(CredentialProvider.ANTHROPIC, URL, "key")
    assert [(m.provider_model_id, m.context_length) for m in catalog.models] == [
        ("claude-opus-5-5", 200000)
    ]
    assert request.await_count == 2
