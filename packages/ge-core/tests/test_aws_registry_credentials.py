import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from ge_core.aws_batch.registry_credentials import PullToken, RegistryCredentials


@asynccontextmanager
async def unlocked():
    yield


async def test_refresh_does_not_publish_worker_credentials_or_replace_fresh_secret():
    now = datetime(2026, 9, 9, tzinfo=UTC)
    secret = {
        "username": "oauth2accesstoken",
        "password": "puller-only",
        "expires_at": (now + timedelta(minutes=30)).isoformat(),
    }
    clients = AsyncMock()
    clients.call.return_value = {"SecretString": json.dumps(secret)}
    mint = AsyncMock()
    manager = RegistryCredentials(clients, mint=mint, lock=unlocked, clock=lambda: now)
    await manager.ensure("us-east-2", "secret")
    mint.assert_not_awaited()
    assert clients.call.await_count == 1


async def test_expired_secret_is_refreshed_and_failed_mint_preserves_old_value():
    now = datetime(2026, 9, 9, tzinfo=UTC)
    clients = AsyncMock()
    clients.call.return_value = {
        "SecretString": json.dumps({"expires_at": now.isoformat()})
    }
    mint = AsyncMock(side_effect=RuntimeError("identity unavailable"))
    manager = RegistryCredentials(clients, mint=mint, lock=unlocked, clock=lambda: now)
    with pytest.raises(RuntimeError, match="identity unavailable"):
        await manager.ensure("us-east-2", "secret")
    assert all(
        call.args[2] != "put_secret_value" for call in clients.call.await_args_list
    )
    mint.side_effect = None
    mint.return_value = PullToken("puller-token", now + timedelta(hours=1))
    await manager.ensure("us-east-2", "secret")
    payload = json.loads(clients.call.await_args.kwargs["SecretString"])
    assert payload["password"] == "puller-token"
    assert payload["username"] == "oauth2accesstoken"


async def test_concurrent_workers_reread_under_shared_lock():
    now = datetime(2026, 9, 9, tzinfo=UTC)
    mutex = asyncio.Lock()
    saved = {}

    @asynccontextmanager
    async def lock():
        async with mutex:
            yield

    async def call(service, region, method, **kwargs):
        if method == "put_secret_value":
            saved.update(json.loads(kwargs["SecretString"]))
        return {"SecretString": json.dumps(saved)}

    clients = AsyncMock()
    clients.call.side_effect = call
    mint = AsyncMock(return_value=PullToken("token", now + timedelta(hours=1)))
    managers = [
        RegistryCredentials(clients, mint=mint, lock=lock, clock=lambda: now)
        for _ in range(2)
    ]
    await asyncio.gather(*(m.ensure("us-east-2", "secret") for m in managers))
    assert mint.await_count == 1


def test_phase_supplier_uses_rotating_ecs_credentials_and_rejects_host_role():
    from types import SimpleNamespace

    from ge_core.aws_batch.registry_credentials import PhaseCredentialsSupplier

    values = iter(["first", "rotated"])
    credentials = SimpleNamespace(
        method="container-role",
        get_frozen_credentials=lambda: SimpleNamespace(
            access_key=next(values), secret_key="secret", token="session"
        ),
    )
    supplier = PhaseCredentialsSupplier(
        SimpleNamespace(region_name="us-east-2", get_credentials=lambda: credentials)
    )
    assert supplier.get_aws_security_credentials(None, None).access_key_id == "first"
    assert supplier.get_aws_security_credentials(None, None).access_key_id == "rotated"
    credentials.method = "iam-role"
    with pytest.raises(RuntimeError, match="phase-role"):
        supplier.get_aws_security_credentials(None, None)


async def test_short_token_is_not_published_and_unlocked_refresh_is_refused():
    now = datetime(2026, 9, 9, tzinfo=UTC)
    clients = AsyncMock()
    clients.call.return_value = {"SecretString": "{}"}
    manager = RegistryCredentials(
        clients,
        mint=AsyncMock(return_value=PullToken("short", now + timedelta(minutes=9))),
        clock=lambda: now,
    )
    with pytest.raises(RuntimeError, match="worker lock"):
        await manager.ensure("us-east-2", "secret")
    manager.lock = unlocked
    with pytest.raises(RuntimeError, match="insufficient"):
        await manager.ensure("us-east-2", "secret")
    assert clients.call.await_count == 1


def test_phase_credentials_constructs_with_default_google_sts_endpoint(monkeypatch):
    from types import SimpleNamespace
    from urllib.parse import unquote

    from ge_core.aws_batch.registry_credentials import phase_credentials

    monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "/v2/credentials/test")
    source = SimpleNamespace(
        method="container-role",
        get_frozen_credentials=lambda: SimpleNamespace(
            access_key="test-access", secret_key="test-secret", token="test-session"
        ),
    )
    session = SimpleNamespace(region_name="us-east-2", get_credentials=lambda: source)
    audience = (
        "//iam.googleapis.com/projects/123/locations/global/"
        "workloadIdentityPools/test/providers/aws"
    )
    credentials = phase_credentials(
        session, audience, "puller@example.iam.gserviceaccount.com"
    )
    assert credentials.info["token_url"] == "https://sts.googleapis.com/v1/token"
    subject = json.loads(unquote(credentials.retrieve_subject_token(None)))
    assert (
        subject["url"]
        == "https://sts.us-east-2.amazonaws.com?Action=GetCallerIdentity&Version=2011-06-15"
    )
    headers = {item["key"]: item["value"] for item in subject["headers"]}
    assert headers["x-goog-cloud-target-resource"] == audience
    assert headers["x-amz-security-token"] == "test-session"
