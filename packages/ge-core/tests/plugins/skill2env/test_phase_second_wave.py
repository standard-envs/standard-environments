"""Distributed phase recovery and provider limits through offline channels."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from google.iam.v1 import policy_pb2
from test_phase_runtime_feedback import phase_probe as phase_probe
from test_runtime import harness as harness

from ge_core.gcp_batch.client import GoogleSecretClient
from ge_core.plugins.skill2env import engine, runtime
from ge_core.plugins.skill2env.gcp_runner import (
    ConversionHandle,
    Skill2EnvGcpRunner,
    object_name,
)


def restarted(runner):
    """Create another worker instance sharing only the durable fake channels."""
    return Skill2EnvGcpRunner(
        runner.settings,
        runner._clients,
        code=runner._code,
        admit_phase=runner._admit_phase,
    )


async def test_stale_terminal_poll_cannot_restore_deleted_auth(harness):
    """A paused poll on another worker cannot undo completed credential removal."""
    runner, batch, secrets, named, request, spec = harness
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(state.batch_name, "SUCCEEDED")
    await named.write(
        object_name(request.job_id, "generation", "done.json"),
        json.dumps({"job_id": str(request.job_id), "phase": "generation"}).encode(),
    )
    poller = restarted(runner)
    entered, resume = asyncio.Event(), asyncio.Event()
    get = batch.get_job

    async def paused_get(name):
        """Pause the actual provider observation before credential removal completes."""
        view = await get(name)
        if asyncio.current_task() is polling:
            entered.set()
            await resume.wait()
        return view

    batch.get_job = paused_get
    polling = asyncio.create_task(poller.status(handle))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await restarted(runner).release_auth_rotation(request.job_id)
    finally:
        resume.set()
    await polling
    durable = await restarted(runner).read_handle(request.job_id)
    recovered = ConversionHandle.model_validate_json(durable.external_ref)
    assert recovered.auth_reconciled and recovered.secret_version is None
    assert not secrets.payloads
    current = await restarted(runner).status(handle)
    assert (
        ConversionHandle.model_validate_json(current.external_ref).phase == "validation"
    )
    assert len(batch.requests) == 2
    assert batch.requests[1].secret_env == {}


async def test_secret_intent_write_failure_creates_no_secret(harness):
    """The initial journal must succeed before the secret provider is called."""
    runner, batch, secrets, named, _, spec = harness
    write = named.write

    async def fail_handle(name, payload):
        """Fail just the handle upload while permitting the frozen request upload."""
        if name.endswith("handle.json"):
            raise OSError("journal unavailable")
        await write(name, payload)

    named.write = fail_handle
    with pytest.raises(OSError, match="journal unavailable"):
        await runner.submit(spec)
    assert secrets.ensure_calls == 0
    assert not batch.requests


async def test_interrupted_secret_creation_recovers_recorded_intent(harness):
    """An uncertain version create is adopted once and cannot launch without auth."""
    runner, batch, secrets, _, request, spec = harness
    secrets.fail_after_version = True
    with pytest.raises(OSError):
        await runner.submit(spec)
    handle = await restarted(runner).read_handle(request.job_id)
    assert handle is not None
    state = ConversionHandle.model_validate_json(handle.external_ref)
    assert state.secret_id in secrets.payloads
    assert state.secret_version is None
    with pytest.raises(ValueError, match="credential.*creation.*incomplete"):
        await restarted(runner).status(handle)
    assert not batch.requests
    recovered = await restarted(runner).submit(spec)
    assert secrets.version_adds == 1
    assert len(batch.requests) == 1
    assert batch.requests[0].secret_env == {}
    assert batch.requests[0].plain_env["GE_SKILL2ENV_AUTH_VERSION"]
    assert ConversionHandle.model_validate_json(recovered.external_ref).secret_version


async def test_created_secret_survives_version_handle_write_failure(harness):
    """Retry adopts a created version whose acknowledgment never reached the journal."""
    runner, batch, secrets, named, request, spec = harness
    write = named.write

    async def fail_version_save(name, payload):
        """Interrupt the first version-bearing handle upload only."""
        if name.endswith("handle.json") and json.loads(payload)["secret_version"]:
            raise OSError("version acknowledgment lost")
        await write(name, payload)

    named.write = fail_version_save
    with pytest.raises(OSError, match="acknowledgment lost"):
        await runner.submit(spec)
    saved = await restarted(runner).read_handle(request.job_id)
    assert saved is not None
    assert (
        ConversionHandle.model_validate_json(saved.external_ref).secret_version is None
    )
    assert secrets.version_adds == 1 and not batch.requests
    named.write = write
    await restarted(runner).submit(spec)
    assert secrets.version_adds == 1 and len(batch.requests) == 1


@pytest.mark.parametrize("host", [None, "us-west1-docker.pkg.dev"])
async def test_private_sidecar_refuses_missing_or_mismatched_login(harness, host):
    """Artifact Registry sidecars require the exact VM Docker login host."""
    runner, batch, secrets, named, _, spec = harness
    runner.settings.gcpbatch.egress_sidecar_image = (
        "us-east1-docker.pkg.dev/proj/ge/egress@sha256:" + "a" * 64
    )
    runner.settings.gcpbatch.registry_host = host
    with pytest.raises(ValueError, match="sidecar.*registry host"):
        await runner.submit(spec)
    assert not batch.requests and not secrets.payloads
    assert [name async for name in named.names("", limit=10)] == []


async def test_injected_public_resolver_does_not_require_registry_login(harness):
    """An injected public-capable resolver admits without an Artifact Registry login."""
    runner, batch, _, _, _, spec = harness
    runner.settings.gcpbatch.registry_host = None
    await runner.submit(spec)
    assert len(batch.requests) == 1


async def test_skill2env_secret_requests_scoped_rotation_capability(harness):
    """Only the authoring identity receives version-add access on its own secret."""
    runner, _, secrets, _, _, spec = harness
    ensure = AsyncMock(wraps=secrets.ensure_secret)
    secrets.ensure_secret = ensure
    await runner.submit(spec)
    assert ensure.await_args.kwargs.get("allow_version_add") is True
    assert (
        ensure.await_args.kwargs["accessor"] == "creator@proj.iam.gserviceaccount.com"
    )


@pytest.mark.parametrize("allow", [False, True])
async def test_google_secret_rotation_policy_is_optional_and_resource_scoped(allow):
    """The actual client preserves accessor defaults and grants only per-secret add."""
    policy = policy_pb2.Policy()
    raw = SimpleNamespace(
        create_secret=Mock(),
        get_iam_policy=Mock(return_value=policy),
        set_iam_policy=Mock(),
        access_secret_version=Mock(
            return_value=SimpleNamespace(
                name="projects/p/secrets/s/versions/1",
                payload=SimpleNamespace(data=b"payload"),
            )
        ),
    )
    client = GoogleSecretClient.__new__(GoogleSecretClient)
    client._project, client._worker_email, client._client = (
        "p",
        "worker@example.com",
        raw,
    )
    options = {"allow_version_add": True} if allow else {}
    await client.ensure_secret(
        "s", b"payload", accessor="creator@example.com", labels={}, **options
    )
    bindings = {binding.role: set(binding.members) for binding in policy.bindings}
    assert bindings["roles/secretmanager.secretAccessor"] == {
        "serviceAccount:creator@example.com",
        "serviceAccount:worker@example.com",
    }
    if allow:
        assert bindings["roles/secretmanager.secretVersionAdder"] == {
            "serviceAccount:creator@example.com"
        }
    else:
        assert "roles/secretmanager.secretVersionAdder" not in bindings
    assert all(
        call.kwargs["request"]["resource"] == "projects/p/secrets/s"
        for call in raw.set_iam_policy.call_args_list
    )


@pytest.mark.parametrize("suffix", ["", "legacy-login", "not-a-uuid"])
async def test_malformed_managed_secrets_are_visible_and_preserved(harness, suffix):
    """Malformed managed IDs are reported foreign without guessing ownership."""
    runner, _, secrets, _, _, _ = harness
    name = "ge-skill2env-" + suffix
    secrets.payloads[name] = b"private"
    report = await runner.reconcile([], [])
    assert report.foreign_secrets == [name]
    assert secrets.payloads[name] == b"private"
    assert not secrets.deleted


@pytest.mark.parametrize("size,refuse", [(65536, False), (65537, True)])
async def test_initial_gcp_auth_enforces_provider_payload_bytes(harness, size, refuse):
    """Exactly 64 KiB passes; one more byte refuses before image or secret calls."""
    runner, batch, secrets, _, _, spec = harness
    spec.credential.env["CODEX_AUTH_JSON"] = '"' + "a" * (size - 2) + '"'
    channels = await runner._clients()
    channels.images.confirm = AsyncMock(wraps=channels.images.confirm)
    if refuse:
        with pytest.raises(ValueError, match="credential.*64 KiB"):
            await runner.submit(spec)
        assert secrets.ensure_calls == 0
        channels.images.confirm.assert_not_awaited()
        assert not batch.requests
    else:
        await runner.submit(spec)
        assert len(next(iter(secrets.payloads.values()))) == size


@pytest.mark.parametrize("read_failure", [False, True])
async def test_oversized_rotation_refuses_after_all_phase_cleanup(
    phase_probe, monkeypatch, tmp_path, read_failure
):
    """Provider-size rotation refusal still removes auth and closes every channel."""
    from google.cloud import secretmanager

    original = json.dumps(
        {"tokens": {"account_id": "owner", "access_token": "a", "refresh_token": "r"}}
    )
    rotated = json.dumps(
        {
            "tokens": {
                "account_id": "owner",
                "access_token": "b" * 65536,
                "refresh_token": "r",
            }
        }
    )
    closed = []
    named_close = runtime.GcsNamedObjectStore.close

    async def close_named(self):
        """Record cleanup of the named-object fake."""
        closed.append("named")
        await named_close(self)

    async def close_storage():
        """Record cleanup of the storage fake."""
        closed.append("storage")

    async def close_network(self, command):
        """Record cleanup of the network fake."""
        closed.append("network")

    def create(request, auth, work, *args, **kwargs):
        """Produce valid same-account rotation exceeding only the provider cap."""
        auth.write_text(rotated)
        candidates = work / "candidates"
        candidates.mkdir()
        (candidates / "inventory.json").write_text("{}")
        return candidates

    monkeypatch.setattr(engine, "generate_candidates", create)
    monkeypatch.setattr(runtime.GcsNamedObjectStore, "close", close_named)
    monkeypatch.setattr(runtime.BuildNetwork, "close", close_network)
    monkeypatch.setattr(
        runtime,
        "GcsStorage",
        lambda *args, **kwargs: SimpleNamespace(close=close_storage),
    )
    secret_constructor = Mock(
        return_value=SimpleNamespace(
            add_secret_version=Mock(
                side_effect=RuntimeError("oversized payload reached provider")
            ),
            transport=SimpleNamespace(close=Mock()),
        )
    )
    monkeypatch.setattr(secretmanager, "SecretManagerServiceClient", secret_constructor)
    monkeypatch.setenv("GE_SKILL2ENV_AUTH_JSON", original)
    monkeypatch.setenv(
        "GE_SKILL2ENV_AUTH_VERSION", "projects/p/secrets/owner/versions/1"
    )
    monkeypatch.setenv("GE_SKILL2ENV_POLICY", json.dumps(phase_probe.policy))
    if read_failure:
        monkeypatch.setattr(
            runtime,
            "native_auth_rotation",
            Mock(side_effect=RuntimeError("rotation read failed")),
        )
    with pytest.raises(
        RuntimeError if read_failure else ValueError,
        match="rotation read failed" if read_failure else "rotation.*64 KiB",
    ):
        await runtime.run_phase(phase_probe.request.job_id, "generation")
    assert set(closed) == {"named", "storage", "network"}
    assert not (
        tmp_path / "work" / str(phase_probe.request.job_id) / "credential"
    ).exists()
    secret_constructor.assert_not_called()
    assert not any(name.endswith("done.json") for name in phase_probe.written)
