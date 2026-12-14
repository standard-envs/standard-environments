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


@pytest.mark.parametrize("disconnect", [True, False])
async def test_private_relay_preserves_messages_and_disconnect_cleanup(
    monkeypatch, disconnect
):
    """The relay must release its lease even when the ASGI server refuses headers."""
    from contextlib import asynccontextmanager

    import httpx
    from starlette.requests import Request

    from ge_api.routers import cli_proxy as relay
    from ge_api.services.api_proxy import proxy_material

    row, services, session = _proxy(), MagicMock(), AsyncMock()
    row.provider = CredentialProvider.ANTHROPIC
    services.settings.meter.gateway_hook_token = "hook"
    services.secrets.get = AsyncMock(side_effect=["client", "ts"])
    session.scalar.side_effect = [row, "ref"]
    monkeypatch.setenv("GE_WORKER_TASK_QA_API_URL", "https://app.example")
    material = proxy_material(row, "client", "claude-code")
    assert (
        material.env["ANTHROPIC_BASE_URL"]
        == f"https://app.example/api/cli-proxy/{row.credential_id}"
    )
    token = material.env["ANTHROPIC_API_KEY"]
    assert token != "client" and "ts" not in token
    sent = []

    @asynccontextmanager
    async def peer(*args):
        """Track whether the socket lease was returned."""
        try:
            yield "socket"
        finally:
            sent.append("closed")

    async def upstream(request):
        """Capture the actual HTTPX wire request."""
        sent.append(request)
        return httpx.Response(200, content=b"ok")

    monkeypatch.setattr(relay, "peer_socket", peer)
    monkeypatch.setattr(
        httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(upstream)
    )
    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.4"},
        "headers": [(b"x-api-key", token.encode())],
        "query_string": b"tag=a&tag=b",
    }
    receive = AsyncMock(return_value={"type": "http.request", "body": b"{}"})
    response = await relay.cli_tailnet(
        Request(scope, receive),
        session,
        services,
        row.credential_id,
        "messages",
    )
    if disconnect:
        with pytest.raises(RuntimeError, match="gone"):
            await response(scope, receive, AsyncMock(side_effect=RuntimeError("gone")))
        assert sent[-1] == "closed"
    else:
        await response(scope, receive, AsyncMock())
        assert sent[0].url.params.get_list("tag") == ["a", "b"]
        assert sent[0].headers["x-api-key"] == "client"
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
