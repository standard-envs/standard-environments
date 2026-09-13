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


@pytest.mark.parametrize("fail_pull", [False, True])
def test_staging_removes_credentials_and_never_passes_a_token_in_arguments(
    monkeypatch, fail_pull
):
    import subprocess
    from pathlib import Path
    from types import SimpleNamespace

    from ge_core.aws_batch import image_staging
    from ge_core.models.sandbox_images import CENTRAL_REPOSITORY

    now = datetime.now(UTC)
    calls = []
    directories = []
    monkeypatch.setattr(
        image_staging,
        "refresh_token",
        lambda credentials: PullToken("sensitive-token", now + timedelta(hours=1)),
    )

    def run(args, **kwargs):
        assert "sensitive-token" not in " ".join(args)
        directory = Path(args[2])
        assert directory.is_dir()
        directories.append(directory)
        calls.append(args)
        if "login" in args:
            assert kwargs["input"] == b"sensitive-token"
            (directory / "config.json").write_text("sensitive-token")
        if "pull" in args and fail_pull:
            raise subprocess.CalledProcessError(1, args)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(image_staging.subprocess, "run", run)
    ref = CENTRAL_REPOSITORY + "/env@sha256:" + "a" * 64
    if fail_pull:
        with pytest.raises(subprocess.CalledProcessError):
            image_staging.stage_registry_images(
                {ref: ref}, credentials=None, repository=CENTRAL_REPOSITORY
            )
    else:
        image_staging.stage_registry_images(
            {ref: ref}, credentials=None, repository=CENTRAL_REPOSITORY
        )
        assert not any("tag" in args for args in calls)
    assert directories and all(not d.exists() for d in directories)


async def test_submit_refreshes_before_persisting_intent_or_contacting_batch(tmp_path):
    from uuid import uuid4

    from ge_core.adapters.aws_batch_runner import AwsBatchRunner
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.aws_batch.handle import AwsBatchHandle, AwsPhaseRecord
    from ge_core.aws_batch.models import (
        AwsBatchSettings,
        RegionConfig,
        RegistrySettings,
        Resources,
    )

    region = RegionConfig(
        region="us-east-2",
        bucket="bucket",
        agent_queue="aq",
        grader_queue="gq",
        agent_template="at",
        grader_template="gt",
        agent_definition="ad",
        grader_definition="gd",
        subnets={"az": "subnet"},
        instance_types=["m6i.xlarge"],
        runner_image="image",
        registry_secret_arn="secret",
    )
    settings = AwsBatchSettings(
        registry=RegistrySettings(audience="audience", puller_service_account="puller"),
        regions=[region],
    )
    clients = AsyncMock()
    runner = AwsBatchRunner(
        tmp_path,
        settings=settings,
        storage=LocalFileStorage(tmp_path / "cas"),
        clients=clients,
    )
    runner.registry_credentials = AsyncMock()
    runner.registry_credentials.ensure.side_effect = RuntimeError(
        "token refresh failed"
    )
    runner._save = AsyncMock()
    handle = AwsBatchHandle(
        job_id=uuid4(),
        resources=Resources(vcpus=4, memory_mib=6144),
        agent=AwsPhaseRecord(
            region="us-east-2",
            bucket="bucket",
            allocation_id=uuid4(),
            instance_id="i-test",
        ),
    )
    with pytest.raises(RuntimeError, match="token refresh failed"):
        await runner._submit_phase(handle, datetime.now(UTC) + timedelta(minutes=5))
    assert not handle.agent.submission_intended
    runner._save.assert_not_awaited()
    clients.call.assert_not_awaited()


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


def test_source_token_transport_caps_each_refresh_request(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from ge_core.aws_batch.registry_credentials import refresh_token

    request = Mock()
    monkeypatch.setattr(
        "ge_core.aws_batch.registry_credentials.Request", lambda: request
    )

    def refresh(transport):
        transport(url="https://sts.googleapis.com/v1/token", method="POST")

    credentials = SimpleNamespace(
        refresh=refresh, token="synthetic", expiry=datetime.now(UTC)
    )
    assert refresh_token(credentials, request_timeout=10).value == "synthetic"
    assert request.call_args.kwargs["timeout"] == 10


@pytest.fixture(autouse=True)
def _fresh_source_cache():
    from ge_core.aws_batch.registry_credentials import forget_source_credentials

    forget_source_credentials()
    yield
    forget_source_credentials()


def test_worker_credentials_resolve_ambient_credentials_once(monkeypatch):
    from google.oauth2 import credentials as user_credentials

    from ge_core.aws_batch import registry_credentials as module

    calls: list[dict] = []

    def fake_default(**kwargs):
        calls.append(kwargs)
        return user_credentials.Credentials(token=None, client_id="sdk-user"), None

    monkeypatch.setattr(module.google.auth, "default", fake_default)
    puller = "ge-puller@general-envs-poc-20260824.iam.gserviceaccount.com"

    first = module.worker_credentials(puller)
    second = module.worker_credentials(puller)

    assert len(calls) == 1
    # Devin round 2: no derived quota project; a cross-project worker holds only
    # serviceAccountTokenCreator on the puller, not serviceusage.services.use.
    assert "quota_project_id" not in calls[0]
    # impersonated_credentials copies its source, so compare the mint inputs.
    assert first._target_principal == second._target_principal == puller


def test_service_account_key_is_still_refused_and_never_cached(monkeypatch):
    from google.oauth2 import service_account

    from ge_core.aws_batch import registry_credentials as module

    keyed = service_account.Credentials.__new__(service_account.Credentials)
    monkeypatch.setattr(module.google.auth, "default", lambda **_: (keyed, None))
    with pytest.raises(ValueError, match="keyless"):
        module.worker_credentials("p@x.iam.gserviceaccount.com")
    assert module._SOURCE == []


async def test_worker_token_source_reuses_a_live_token_and_remints_near_expiry(
    monkeypatch,
):
    from ge_core.aws_batch import registry_credentials as module

    now = datetime(2026, 9, 13, 16, 0, tzinfo=UTC)
    minted: list[PullToken] = []

    def fake_refresh(_credentials, **_):
        token = PullToken(f"tok-{len(minted)}", now + timedelta(hours=1))
        minted.append(token)
        return token

    monkeypatch.setattr(module, "worker_credentials", lambda _puller: object())
    monkeypatch.setattr(module, "refresh_token", fake_refresh)
    source = module.WorkerTokenSource("p@x.iam.gserviceaccount.com", clock=lambda: now)

    first, second = await asyncio.gather(source(), source())
    assert first is second and len(minted) == 1

    now = now + timedelta(minutes=30)  # 30 min left: still reused
    assert (await source()) is first and len(minted) == 1

    now = now + timedelta(minutes=9)  # 21 min left: under the 22-minute margin
    third = await source()
    assert third.value == "tok-1" and len(minted) == 2


async def test_a_secret_ensure_rejects_is_never_refilled_with_the_same_cached_token(
    monkeypatch,
):
    """Devin review round 1: reuse must stop before `_ensure`'s freshness floor,
    or every maintenance pass rewrites the same token as a new secret version."""
    from ge_core.aws_batch import registry_credentials as module

    now = datetime(2026, 9, 13, 16, 0, tzinfo=UTC)
    minted: list[PullToken] = []

    def fake_refresh(_credentials, **_):
        token = PullToken(f"tok-{len(minted)}", now + timedelta(hours=1))
        minted.append(token)
        return token

    monkeypatch.setattr(module, "worker_credentials", lambda _puller: object())
    monkeypatch.setattr(module, "refresh_token", fake_refresh)
    source = module.WorkerTokenSource("p@x.iam.gserviceaccount.com", clock=lambda: now)
    stale = await source()

    now = stale.expires_at - timedelta(minutes=19)  # `_ensure` rejects this secret
    clients = AsyncMock()
    clients.call.side_effect = [
        {
            "SecretString": json.dumps(
                {
                    "username": "oauth2accesstoken",
                    "password": stale.value,
                    "expires_at": stale.expires_at.isoformat(),
                }
            )
        },
        {},
    ]
    credentials = RegistryCredentials(
        clients, mint=source, lock=unlocked, clock=lambda: now
    )
    await credentials.ensure("us-east-2", "arn:secret")

    put = clients.call.call_args_list[-1]
    assert put.args[2] == "put_secret_value"
    written = json.loads(put.kwargs["SecretString"])
    assert written["password"] != stale.value and len(minted) == 2
