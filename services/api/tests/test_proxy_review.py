"""Concurrent edits and run admission for API proxy credentials."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from ge_api.routers import settings
from ge_api.schemas import UserCredentialUpdate
from ge_api.services import jobs
from ge_api.services.own_key_catalogs import own_key_catalogs
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.secrets import SecretNotFound


def _proxy():
    """The proxy before a concurrent edit."""
    return SimpleNamespace(
        credential_id=uuid4(),
        user_id="user",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_PROXY,
        secret_ref="old",
        proxy_url="https://peer.example.ts.net",
        tailnet_id=uuid4(),
        revoked_at=None,
        expires_at=None,
        fingerprint="before",
        proxy_listed_at=None,
        proxy_models=["gpt-5"],
    )


async def test_refresh_never_sends_replacement_to_previous_destination(monkeypatch):
    """A deleted secret can point the vault reader at another destination's key."""
    row, services, session = _proxy(), MagicMock(), AsyncMock()
    services.secrets.get = AsyncMock(
        side_effect=[SecretNotFound("old"), "replacement-key", "auth"]
    )
    session.scalar.side_effect = ["new", "network"]
    monkeypatch.setattr(settings, "read_credential", AsyncMock(return_value=row))
    discover = AsyncMock(return_value=SimpleNamespace(models=[], observed_at=None))
    monkeypatch.setattr(settings, "_validate_registration_material", discover)
    with pytest.raises(HTTPException) as conflict:
        await settings.refresh_credential_models(
            services, row, session, row.credential_id
        )
    assert conflict.value.status_code == 409
    discover.assert_not_awaited()


async def test_refresh_rejects_rotated_network_during_discovery(monkeypatch):
    """A network rotation in the same saved row changes its secret reference."""
    row, services, session = _proxy(), MagicMock(), AsyncMock()
    services.secrets.get = AsyncMock(side_effect=["client", "network"])
    session.scalar.side_effect = ["before", "after"]
    monkeypatch.setattr(settings, "read_credential", AsyncMock(return_value=row))
    monkeypatch.setattr(
        settings,
        "_validate_registration_material",
        AsyncMock(return_value=SimpleNamespace(models=[], observed_at=None)),
    )
    with pytest.raises(HTTPException) as conflict:
        await settings.refresh_credential_models(
            services, row, session, row.credential_id
        )
    assert conflict.value.status_code in (409, 422)
    assert row.proxy_models == ["gpt-5"]


@pytest.mark.parametrize("unlink", [False, True])
async def test_rotate_secret_retains_network_unless_explicitly_cleared(
    monkeypatch, unlink
):
    """Only explicit null on an edit moves the proxy to public HTTPS."""
    row, services, session = _proxy(), MagicMock(), AsyncMock()
    session.scalar.return_value = "network"
    services.secrets.get = AsyncMock(return_value="auth")
    services.settings.secrets.fingerprint_salt = "salt"
    monkeypatch.setattr(settings, "read_credential", AsyncMock(return_value=row))
    monkeypatch.setattr(settings, "reject_duplicate_credential", AsyncMock())
    discover = AsyncMock()
    monkeypatch.setattr(settings, "_validate_registration_material", discover)
    replace = AsyncMock(return_value=(row, None))
    monkeypatch.setattr(settings, "replace_credential_secret", replace)
    monkeypatch.setattr(settings, "_read", lambda item: item)
    body = UserCredentialUpdate(
        proxy_url=row.proxy_url,
        secret="new-client-key",
        **({"tailnet_id": None} if unlink else {}),
    )
    await settings.update_user_credential(
        row, session, services, row.credential_id, body
    )
    expected = None if unlink else row.tailnet_id
    assert discover.await_args.kwargs["tailnet_id"] == expected
    assert replace.await_args.kwargs["tailnet_id"] == expected


@pytest.mark.parametrize(
    ("provider", "judge"),
    [("openai", "codex"), ("anthropic", "claude-code"), ("antigravity", "agy")],
)
def test_proxy_judge_uses_cli_without_gateway(provider, judge):
    """A proxy belongs beside logins for the selected CLI judge."""
    from ge_cli_core.models.model_providers import MODEL_PROVIDERS, serves_judge

    row = _proxy()
    row.provider = CredentialProvider(provider)
    assert serves_judge(row.provider, row.kind)
    assert row.kind in MODEL_PROVIDERS[judge].judge_kinds(own_key=False)
    assert jobs._judge_credential_refusal(judge, row) is None
    assert jobs._judge_credential_refusal("openai/byok/openai/gpt-5", row)
    assert jobs._judge_credential_refusal("openai/byok/anthropic/claude-5", row)


async def test_proxy_revocation_during_listing_is_respected():
    """Refreshing the owner rows after listing must include proxy credentials."""
    row, session = _proxy(), AsyncMock()

    async def reload(query):
        """Apply the revocation if this ID actually participates in the reload."""
        assert query.get_execution_options()["populate_existing"]
        assert row.credential_id in next(iter(query.compile().params.values()))
        row.revoked_at = True

    session.execute.side_effect = reload
    assert await own_key_catalogs(session, MagicMock(), [row], frozenset()) == []


@pytest.mark.parametrize("delivery", ["disconnect", "plain", "compressed"])
@pytest.mark.parametrize(
    ("operation", "provider", "agent", "model", "prefix"),
    [
        (
            "messages",
            CredentialProvider.ANTHROPIC,
            "claude-code",
            "claude-haiku-5-5",
            "ANTHROPIC",
        ),
        ("responses", CredentialProvider.OPENAI, "codex", "gpt-5", "OPENAI"),
    ],
)
async def test_private_relay_preserves_messages_and_disconnect_cleanup(
    monkeypatch, delivery, operation, provider, agent, model, prefix
):
    """The relay must release its lease even when the ASGI server refuses headers."""
    from contextlib import asynccontextmanager

    import httpx
    from starlette.requests import Request

    from ge_api.routers import cli_proxy as relay
    from ge_api.services.api_proxy import ProxyUse, proxy_material

    row, services, session = _proxy(), MagicMock(), AsyncMock()
    row.provider = provider
    services.settings.meter.gateway_hook_token = "hook"
    services.secrets.get = AsyncMock(
        side_effect=["client", "client", "tskey-auth-synthetic"]
    )
    session.scalar.side_effect = [row, row, "ref"]
    monkeypatch.setenv("GE_WORKER_TASK_QA_API_URL", "https://app.example")
    material = proxy_material(
        row,
        "client",
        agent,
        ProxyUse("review", "code-review", (model,)),
    )
    assert material.env[
        f"{prefix}_BASE_URL"
    ] == f"https://app.example/api/cli-proxy/{row.credential_id}" + (
        "/v1" if agent == "codex" else ""
    )
    token = material.env[f"{prefix}_API_KEY"]
    assert token != "client" and "tskey-auth-synthetic" not in token
    sent = []

    @asynccontextmanager
    async def peer(*args):
        """Track whether the socket lease was returned."""
        try:
            yield httpx.MockTransport(upstream)
        finally:
            sent.append("closed")

    async def upstream(request):
        """Capture the actual HTTPX wire request."""
        sent.append(request)
        if delivery == "compressed":
            import gzip

            return httpx.Response(
                200,
                headers={"content-encoding": "gzip"},
                stream=httpx.ByteStream(gzip.compress(b"ok")),
            )
        return httpx.Response(200, stream=httpx.ByteStream(b"ok"))

    monkeypatch.setattr(relay, "peer_transport", peer)
    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.4"},
        "headers": [
            (b"x-api-key", token.encode()),
            (b"content-encoding", b"gzip"),
            (b"content-type", b"application/octet-stream"),
        ],
        "query_string": b"tag=a&tag=b",
    }
    payload = ('{"model":"' + model + '"}').encode()
    receive = AsyncMock(return_value={"type": "http.request", "body": payload})
    pending = relay.cli_tailnet(
        Request(scope, receive),
        session,
        services,
        row.credential_id,
        operation,
    )
    if delivery == "compressed":
        with pytest.raises(HTTPException) as exc:
            await pending
        assert exc.value.status_code == 502
        assert sent[-1] == "closed"
        return
    response = await pending
    if delivery == "disconnect":
        with pytest.raises(RuntimeError, match="gone"):
            await response(scope, receive, AsyncMock(side_effect=RuntimeError("gone")))
        assert sent[-1] == "closed"
    else:
        send = AsyncMock()
        await response(scope, receive, send)
        assert (
            b"".join(c.args[0].get("body", b"") for c in send.await_args_list) == b"ok"
        )
        assert sent[0].headers["accept-encoding"] == "identity"
        assert sent[0].url.params.get_list("tag") == ["a", "b"]
        assert sent[0].content == payload
        assert "content-encoding" not in sent[0].headers
        assert sent[0].headers["content-type"] == "application/json"
        if operation == "messages":
            assert sent[0].headers["x-api-key"] == "client"
        else:
            assert sent[0].headers["authorization"] == "Bearer client"
        assert sent[-1] == "closed"


async def test_backfill_includes_gateway_agent_credential_without_a_job_binding():
    """Only the agent route holds a proxy's ID. The job binding holds the judge."""
    from sqlalchemy.dialects import postgresql

    from ge_api.services.evaluation_config_backfill import backfill_evaluation_configs

    job_id = uuid4()
    session = AsyncMock()
    session.scalars.return_value = [SimpleNamespace(job_id=job_id, trial_id=uuid4())]

    class Captured(Exception):
        """Stop at the query that owns the credential evidence."""

    async def capture(query):
        """Check the query rather than giving the reader a synthetic proxy flag."""
        sql = str(
            query.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        if "job_credentials" in sql:
            assert "job_gateway_routes.credential_id" in sql
            # One credential on both bindings must yield one row for a regrade.
            assert " UNION " in sql and "UNION ALL" not in sql
            assert "user_credentials.kind = 'api_proxy'" in sql
            assert "'agent'" in sql and str(job_id) in sql
            raise Captured
        return MagicMock()

    session.execute.side_effect = capture
    with pytest.raises(Captured):
        await backfill_evaluation_configs(session, dry_run=True)


@pytest.mark.parametrize(
    "cause",
    [
        "different-model",
        "finished",
        "different-attempt",
        "duplicate-model",
        "case-variant",
        "escaped-variant",
        "invalid-token",
    ],
)
async def test_private_cli_key_ends_with_its_launch(cause):
    """A copied token cannot be spent on a different model or after the job ends."""
    from starlette.requests import Request

    from ge_api.routers import cli_proxy
    from ge_api.services.api_proxy import ProxyUse, proxy_key

    row, services, session = _proxy(), MagicMock(), AsyncMock()
    scope = ProxyUse("job", str(uuid4()), ("gpt-5",), "launch")
    token = proxy_key(row, "client", scope)
    assert proxy_key(row, "client", scope) != token
    if cause == "invalid-token":
        token += "x"
    session.scalar.return_value = row
    session.get.return_value = SimpleNamespace(
        workflow_run_id="retry" if cause == "different-attempt" else "launch",
        status="succeeded" if cause == "finished" else "running",
        cancel_requested_at=None,
    )
    services.secrets.get = AsyncMock(return_value="client")
    body = {
        "different-model": b'{"model":"other"}',
        "case-variant": b'{"model":"gpt-5","MODEL":"other"}',
        "escaped-variant": rb'{"Mo\u0044el":"other","model":"gpt-5"}',
        "duplicate-model": b'{"model":"gpt-5","model":"gpt-5"}',
    }.get(cause, b'{"model":"gpt-5"}')
    request = Request(
        {"type": "http", "headers": [(b"authorization", ("Bearer " + token).encode())]},
        AsyncMock(return_value={"type": "http.request", "body": body}),
    )
    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_tailnet(
            request, session, services, row.credential_id, "responses"
        )
    assert exc.value.status_code == 403
    services.secrets.get.assert_awaited_once_with("old")


@pytest.mark.parametrize(
    ("kind", "active", "stopped"),
    [
        ("job", "running", "cancelled"),
        ("analysis", "queued", "ready"),
        ("chat", "running", "idle"),
    ],
)
async def test_private_grant_lifetime_tracks_each_launch(kind, active, stopped):
    """Job, role and chat grants follow their own launch event without a timer."""
    from ge_api.routers import cli_proxy
    from ge_api.services.api_proxy import ProxyUse, proxy_key

    row, session = _proxy(), AsyncMock()
    launch = SimpleNamespace(
        status=active, generation=4, workflow_run_id="4", cancel_requested_at=None
    )
    session.get.return_value = launch
    scope = ProxyUse(kind, str(uuid4()), ("openai/gpt-5",), "4")
    token = proxy_key(row, "client", scope)
    assert await cli_proxy._authorize(session, row, "client", token) == {"gpt-5"}
    row.proxy_models = ["other"]
    assert await cli_proxy._authorize(session, row, "client", token) == {"gpt-5"}
    launch.status = stopped
    with pytest.raises(HTTPException) as exc:
        await cli_proxy._authorize(session, row, "client", token)
    assert exc.value.status_code == 403


def test_private_task_grants_keep_selected_models_separate():
    """A judge cannot select the agent's model through the private connection."""
    from ge_api.services.api_proxy import ProxyUse
    from ge_core.models.credential import CredentialRole

    job = SimpleNamespace(
        job_id=uuid4(),
        workflow_run_id="current",
        harbor_job_config={"agents": [{"name": "codex", "model_name": "openai/gpt-5"}]},
        env=[SimpleNamespace(name="REWARDKIT_MODEL", value="claude-haiku-5-5")],
    )
    assert ProxyUse.job(job, CredentialRole.AGENT).models == ("openai/gpt-5",)
    assert ProxyUse.job(job, CredentialRole.JUDGE).models == ("claude-haiku-5-5",)


async def test_relay_validates_chunked_prompt_without_buffering_request(
    monkeypatch, tmp_path
):
    """Model selection can follow a prompt and split over network chunks."""
    from starlette.requests import Request

    from ge_api.routers import cli_proxy
    from ge_api.services.api_proxy import ProxyUse, proxy_key

    row, session = _proxy(), AsyncMock()
    key = proxy_key(row, "client", ProxyUse("review", "code-review", ("gpt-5",)))
    from contextlib import asynccontextmanager

    monkeypatch.setenv("GE_CLI_PROXY_SPOOL", str(tmp_path))
    temporary = cli_proxy.anyio.TemporaryFile
    files = []

    @asynccontextmanager
    async def tracked(**kwargs):
        """Observe the actual spool while the streaming response is still open."""
        assert kwargs.get("dir") == str(tmp_path)
        async with temporary(**kwargs) as file:
            files.append(file)
            yield file

    monkeypatch.setattr(cli_proxy.anyio, "TemporaryFile", tracked)
    parts = [
        b'{"prompt":"a\\"model", "nested":{"model":"other"}, "mo',
        b'del":"gpt-',
        b'5"}',
    ]
    receive = AsyncMock(
        side_effect=[
            {"type": "http.request", "body": p, "more_body": i + 1 < len(parts)}
            for i, p in enumerate(parts)
        ]
    )
    request = Request({"type": "http", "headers": []}, receive)
    request.body = AsyncMock(side_effect=AssertionError("whole request buffered"))
    async with cli_proxy._request_content(request, session, row, "client", key) as (
        model,
        content,
    ):
        assert model == "gpt-5"
        assert b"".join([chunk async for chunk in content]) == b"".join(parts)
        assert files[0].closed


async def test_private_relay_full_spool_releases_file(monkeypatch):
    """A full private upload volume closes the file before contacting the peer."""
    import errno

    from starlette.requests import Request

    from ge_api.routers import cli_proxy
    from ge_api.services.api_proxy import ProxyUse, proxy_key

    row, services, session = _proxy(), MagicMock(), AsyncMock()
    session.scalar.return_value = row
    services.secrets.get = AsyncMock(return_value="client")
    token = proxy_key(row, "client", ProxyUse("review", "code-review", ("gpt-5",)))
    spool = MagicMock()
    spool.__aenter__.return_value.write = AsyncMock(
        side_effect=OSError(errno.ENOSPC, "full")
    )
    monkeypatch.setattr(cli_proxy.anyio, "TemporaryFile", MagicMock(return_value=spool))
    peer = MagicMock()
    monkeypatch.setattr(cli_proxy, "peer_transport", peer)
    request = Request(
        {"type": "http", "headers": []},
        AsyncMock(return_value={"type": "http.request", "body": b'{"model":"gpt-5"}'}),
    )
    with pytest.raises(HTTPException) as error:
        await cli_proxy._relay(
            request, session, services, row.credential_id, "responses", token
        )
    assert error.value.status_code == 507
    spool.__aexit__.assert_awaited_once()
    peer.assert_not_called()


@pytest.mark.parametrize("change", ["cancel", "retry", "revoke", "rotate", "delist"])
async def test_private_relay_honors_changes_during_upload(monkeypatch, change):
    """The last chunk arrives after the original grant stopped covering the request."""
    from starlette.requests import Request

    from ge_api.routers import cli_proxy
    from ge_api.services.api_proxy import ProxyUse, proxy_key

    row, services, session = _proxy(), MagicMock(), AsyncMock()
    job = SimpleNamespace(
        workflow_run_id="first", status="running", cancel_requested_at=None
    )
    session.scalar.return_value = row
    session.get.return_value = job
    services.secrets.get = AsyncMock(return_value="client")
    monkeypatch.setattr(
        cli_proxy, "tailnet_key", AsyncMock(return_value=SimpleNamespace(secret="ts"))
    )
    peer = MagicMock(side_effect=AssertionError("forwarded after grant changed"))
    monkeypatch.setattr(cli_proxy, "peer_transport", peer)
    models = () if change == "delist" else ("gpt-5",)
    token = proxy_key(row, "client", ProxyUse("job", str(uuid4()), models, "first"))

    async def receive():
        """Simulate a committed update between admission and the final chunk."""
        if change == "cancel":
            job.cancel_requested_at = object()
        elif change == "retry":
            job.workflow_run_id = "next"
        elif change == "revoke":
            session.scalar.return_value = None
        elif change == "rotate":
            services.secrets.get.return_value = "replacement"
        else:
            row.proxy_models = ["other"]
        return {"type": "http.request", "body": b'{"model":"gpt-5"}'}

    request = Request(
        {
            "type": "http",
            "headers": [(b"x-api-key", token.encode())],
            "query_string": b"",
        },
        receive,
    )
    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_tailnet(
            request, session, services, row.credential_id, "responses"
        )
    assert exc.value.status_code == 403
    peer.assert_not_called()


async def test_relay_only_reads_a_model_from_plain_json():
    """A compressed file can contain JSON text without being a JSON object."""
    import gzip

    from starlette.requests import Request

    from ge_api.routers import cli_proxy
    from ge_api.services.api_proxy import ProxyUse, proxy_key

    row, session = _proxy(), AsyncMock()
    grant = proxy_key(row, "client", ProxyUse("review", "code-review", ("gpt-5",)))
    body = gzip.compress(b'{"model":"gpt-5"}', compresslevel=0, mtime=0)
    receive = AsyncMock(return_value={"type": "http.request", "body": body})
    request = Request(
        {"type": "http", "headers": [(b"content-encoding", b"gzip")]}, receive
    )
    with pytest.raises(HTTPException) as exc:
        async with cli_proxy._request_content(request, session, row, "client", grant):
            pytest.fail("compressed file passed as plain JSON")
    assert exc.value.status_code == 403


@pytest.mark.parametrize(("exact", "expected"), [(True, 3.0), (False, 6.0)])
def test_proxy_estimate_preserves_exact_pairs_and_matrices(exact, expected):
    """Two selected pairs cost half as much as the full two-by-two matrix."""
    from ge_core.ports.model_gateway import ModelTarget

    targets = (ModelTarget("codex", "gpt-5"), ModelTarget("copilot-cli", "gpt-6-luna"))
    assert jobs._launch_estimate_usd(
        None,
        agents=["codex", "copilot-cli"],
        models=["gpt-5", "gpt-6-luna"],
        caller_estimated_usd=None,
        n_attempts=1,
        tokens_per_trial=100_000,
        blended_usd_per_million_tokens=15,
        trial_count=2 if exact else 4,
        judge_selector=None,
        proxy_targets=targets if exact else (),
    ) == (expected, expected, 0.0)


@pytest.mark.parametrize("task_default", [False, True])
async def test_proxy_judge_transport_follows_selected_cli(monkeypatch, task_default):
    """Codex checks use the OpenAI protocol even on an Anthropic proxy."""
    from datetime import UTC, datetime

    from ge_api.services import credentials
    from ge_core.models.credential import CredentialRole

    row = _proxy()
    row.provider = CredentialProvider.ANTHROPIC
    row.tailnet_id = None
    env = {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "claude-haiku-5-5"}
    job = SimpleNamespace(
        job_id=uuid4(),
        workflow_run_id="current",
        harbor_job_config={},
        env=[]
        if task_default
        else [SimpleNamespace(name=k, value=v) for k, v in env.items()],
    )
    monkeypatch.setattr(
        credentials,
        "_runnable_secret",
        AsyncMock(return_value=(row, "client", datetime.now(UTC))),
    )
    monkeypatch.setattr(credentials, "record_credential_use", AsyncMock())
    materials = await credentials.resolve_job_credentials(
        AsyncMock(),
        MagicMock(),
        bindings={CredentialRole.JUDGE: row.credential_id},
        user_id=row.user_id,
        harness="claude-code",
        job=job,
        judge_defaults=env if task_default else {},
    )
    assert materials[CredentialRole.JUDGE].env == {
        "OPENAI_API_KEY": "client",
        "OPENAI_BASE_URL": row.proxy_url + "/v1",
    }


@pytest.mark.parametrize("second", ["codex", "copilot-cli"])
async def test_private_proxy_trials_only_receive_their_own_model(
    tmp_path, monkeypatch, second
):
    """Neither the phase payload nor a repeated harness may widen a trial's grant."""
    from ge_api.routers import cli_proxy
    from ge_api.services.api_proxy import ProxyUse, proxy_material
    from ge_cli_core.credential_channel import RoleCredentialChannel
    from ge_cli_core.harbor.supervisor import _inject_channels
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.gcp_batch.manifest import SecretPayload
    from ge_core.models.credential import CredentialRole
    from ge_core.ports.runner import JobSpec

    monkeypatch.setenv("GE_WORKER_TASK_QA_API_URL", "https://app.example")
    row, db = _proxy(), AsyncMock()
    row.proxy_models = ["gpt-5", "gpt-6-luna"]
    entries = [
        {"name": "codex", "model_name": "openai/gpt-5"},
        {"name": second, "model_name": "gpt-6-luna"},
    ]
    job = SimpleNamespace(
        job_id=uuid4(),
        workflow_run_id="first",
        status="running",
        cancel_requested_at=None,
        harbor_job_config={"agents": entries},
    )
    db.get.return_value = job
    material = proxy_material(
        row, "client", None, ProxyUse.job(job, CredentialRole.AGENT)
    )
    payload = SecretPayload(credential=material)
    received = SecretPayload.model_validate_json(payload.model_dump_json())
    spec = JobSpec(
        job_id=job.job_id,
        harbor_job_config=job.harbor_job_config,
        credential=received.credential,
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    config = runner._render_config(spec)
    agent, judge = runner._credential_channels(spec, tmp_path)
    _inject_channels(
        config, RoleCredentialChannel.from_payload(agent.to_payload()), judge
    )
    for entry, expected in zip(config["agents"], row.proxy_models, strict=True):
        env = entry["env"]
        token = env[
            "OPENAI_API_KEY" if entry["name"] == "codex" else "COPILOT_PROVIDER_API_KEY"
        ]
        assert await cli_proxy._authorize(db, row, "client", token) == {expected}
        assert token not in repr((payload, agent))
        assert token not in judge.env.values()
        assert token not in agent.env.values()
        assert sum(token in e["env"].values() for e in config["agents"]) == 1


async def test_unnamed_cli_judge_uses_only_its_saved_listing():
    """A judge left to the CLI uses its own catalog, independently of the agent."""
    from ge_api.routers import cli_proxy
    from ge_api.services.api_proxy import ProxyUse, proxy_key
    from ge_core.models.credential import CredentialRole

    row, db = _proxy(), AsyncMock()
    job = SimpleNamespace(
        job_id=uuid4(),
        workflow_run_id="first",
        status="running",
        cancel_requested_at=None,
        env=[SimpleNamespace(name="REWARDKIT_JUDGE", value="codex")],
        harbor_job_config={"agents": [{"name": "codex", "model_name": "openai/other"}]},
    )
    db.get.return_value = job
    scope = ProxyUse.job(job, CredentialRole.JUDGE)
    token = proxy_key(row, "client", scope)
    assert await cli_proxy._authorize(db, row, "client", token) == {"gpt-5"}
