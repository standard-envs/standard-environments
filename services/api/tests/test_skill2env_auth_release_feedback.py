"""Interrupted credential release recovers without repeating vault publication."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import uuid4

import pytest
from test_skill2env_intake_feedback import _configure_gcp

from ge_api.db.tables import JobSubmission
from ge_api.plugins import skill2env as lifecycle
from ge_core.adapters.gcp_batch_runner import GcpBatchClients
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.gcp_batch.testing import (
    PROJECT,
    FakeBatch,
    FakeImages,
    FakeSecrets,
    code_wheel,
)
from ge_core.models.credential import CredentialMaterial, CredentialShapeRejected
from ge_core.plugins.skill2env.contracts import GenerationInput, SkillSource
from ge_core.plugins.skill2env.gcp_runner import (
    ConversionHandle,
    Skill2EnvGcpRunner,
    object_name,
)
from ge_core.ports.runner import JobSpec
from ge_core.runner_code import RunnerCode
from ge_core.scrubber import CredentialTooShort


@pytest.fixture
async def rotation_runtime(tmp_path, api_app):
    """Submit a real conversion runner with local journal and fake cloud clients."""
    image = "registry.example.com/ge/conversion@sha256:" + "a" * 64
    settings = _configure_gcp(api_app, tmp_path).settings
    settings.skill2env.generator_image = image
    settings.skill2env.validation_image = image
    settings.skill2env.codex_image = image
    settings.gcpbatch.egress_sidecar_image = image
    settings.gcpbatch.project = PROJECT
    batch, secrets = FakeBatch(), FakeSecrets()
    named = LocalNamedObjectStore(tmp_path / "named")
    images = FakeImages("sha256:" + "a" * 64)
    images.entrypoint = [
        "python",
        "/opt/ge/runner_bootstrap.py",
        "ge_core.plugins.skill2env.runtime",
    ]
    channels = GcpBatchClients(
        images=images,
        batch=batch,
        secrets=secrets,
        named=named,
        batch_cas=LocalFileStorage(tmp_path / "batch-cas"),
        tree_cas=LocalFileStorage(tmp_path / "shared-cas"),
    )

    async def clients():
        """Return only hermetic channels without loading cloud credentials."""
        return channels

    async def admit_phase(request):
        """Admit fake requests without asserting hosted capacity integration."""

    runner = Skill2EnvGcpRunner(
        settings,
        clients,
        code=RunnerCode(lambda: (code_wheel(tmp_path / "code"),)),
        admit_phase=admit_phase,
    )
    request = GenerationInput(
        job_id=uuid4(),
        owner_id="alice",
        source=SkillSource(
            source_kind="upload",
            skill_path="skill",
            name="skill",
            manifest_digest="sha256:" + "b" * 64,
            bundle_digest="c" * 64,
            file_count=1,
            size_bytes=5,
        ),
    )
    handle = await runner.submit(
        JobSpec(
            job_id=request.job_id,
            submitted_by="alice",
            environment="gcpbatch",
            harbor_job_config={"skill2env": request.model_dump(mode="json")},
            credential=CredentialMaterial(
                env={"CODEX_AUTH_JSON": '{"tokens":{"refresh_token":"owner-login"}}'}
            ),
        )
    )
    secrets.read_secret_version = AsyncMock(side_effect=[b"original", b"rotated"])
    session = SimpleNamespace(commit=AsyncMock())
    services = SimpleNamespace(secrets=object())
    job = JobSubmission(job_id=request.job_id)
    return runner, batch, secrets, named, handle, session, services, job


@pytest.mark.parametrize(
    "refusal",
    [
        None,
        lifecycle.skill2env.Skill2EnvRefused,
        CredentialTooShort,
        CredentialShapeRejected,
    ],
)
async def test_restarted_lifecycle_retries_partial_release(
    rotation_runtime, monkeypatch, refusal
):
    """A persisted reconciliation flag cannot strand secret deletion or validation."""
    runner, batch, secrets, named, handle, session, services, job = rotation_runtime
    initial = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(initial.batch_name, "SUCCEEDED")
    await named.write(
        object_name(job.job_id, "generation", "done.json"),
        json.dumps({"job_id": str(job.job_id), "phase": "generation"}).encode(),
    )
    publish = AsyncMock(side_effect=refusal("permanent refusal") if refusal else None)
    monkeypatch.setattr(lifecycle.skill2env, "reconcile_generation_credential", publish)
    original_delete = secrets.delete_secret
    failed = False

    async def delete_once_interrupted(secret_id):
        """Fail before deletion once, then use the real fake secret channel."""
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("delete interrupted")
        await original_delete(secret_id)

    delete = AsyncMock(side_effect=delete_once_interrupted)
    monkeypatch.setattr(secrets, "delete_secret", delete)
    with pytest.raises(RuntimeError, match="delete interrupted"):
        await lifecycle.reconcile_credential(session, services, job, runner)
    saved = await runner.read_handle(job.job_id)
    partial = ConversionHandle.model_validate_json(saved.external_ref)
    assert partial.auth_reconciled and partial.secret_version is not None
    assert partial.phase == "generation" and len(batch.requests) == 1
    assert initial.secret_id in secrets.payloads
    publish.assert_awaited_once_with(
        session, services.secrets, job, "original", "rotated"
    )
    assert session.commit.await_count == int(refusal is None)

    resumed = Skill2EnvGcpRunner(
        runner.settings,
        runner._clients,
        code=runner._code,
        admit_phase=runner._admit_phase,
    )
    assert await resumed.read_auth_rotation(job.job_id) is None
    original_create = batch.create_job

    async def create_after_deletion(request):
        """Require durable credential deletion before the next VM is allocated."""
        observed = await resumed.read_handle(job.job_id)
        assert (
            ConversionHandle.model_validate_json(observed.external_ref).secret_version
            is None
        )
        assert initial.secret_id not in secrets.payloads
        return await original_create(request)

    monkeypatch.setattr(batch, "create_job", create_after_deletion)
    waiting = await resumed.status(saved)
    advanced = ConversionHandle.model_validate_json(waiting.external_ref)
    assert advanced.phase == "validation" and advanced.auth_reconciled
    assert advanced.secret_version is None and len(batch.requests) == 2
    await lifecycle.reconcile_credential(session, services, job, resumed)
    cleared = await resumed.read_handle(job.job_id)
    state = ConversionHandle.model_validate_json(cleared.external_ref)
    assert state.auth_reconciled and state.secret_version is None
    assert delete.await_args_list == [call(initial.secret_id), call(initial.secret_id)]
    assert initial.secret_id not in secrets.payloads
    assert publish.await_count == 1
    assert secrets.read_secret_version.await_count == 2
    validation = await resumed.status(cleared)
    assert (
        ConversionHandle.model_validate_json(validation.external_ref).phase
        == "validation"
    )
    assert len(batch.requests) == 2
    assert batch.requests[1].secret_env == {}


@pytest.mark.parametrize("failure_at", ["publish", "commit"])
async def test_transient_vault_failure_retains_rotation(
    rotation_runtime, monkeypatch, failure_at
):
    """Transient publication or commit failure preserves the recoverable login bytes."""
    runner, batch, secrets, _, handle, session, services, job = rotation_runtime
    state = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(state.batch_name, "SUCCEEDED")
    publish = AsyncMock(
        side_effect=RuntimeError("vault unavailable")
        if failure_at == "publish"
        else None
    )
    monkeypatch.setattr(lifecycle.skill2env, "reconcile_generation_credential", publish)
    if failure_at == "commit":
        session.commit.side_effect = RuntimeError("vault unavailable")
    delete = AsyncMock(wraps=secrets.delete_secret)
    monkeypatch.setattr(secrets, "delete_secret", delete)
    with pytest.raises(RuntimeError, match="vault unavailable"):
        await lifecycle.reconcile_credential(session, services, job, runner)
    saved = ConversionHandle.model_validate_json(
        (await runner.read_handle(job.job_id)).external_ref
    )
    assert not saved.auth_reconciled and saved.secret_version == state.secret_version
    assert state.secret_id in secrets.payloads
    delete.assert_not_awaited()


@pytest.mark.parametrize("creator", ["active", "missing"])
async def test_unavailable_rotation_retains_live_or_unproven_channel(
    rotation_runtime, monkeypatch, creator
):
    """No rotation does not authorize deletion without proof the creator stopped."""
    runner, batch, secrets, _, handle, session, services, job = rotation_runtime
    state = ConversionHandle.model_validate_json(handle.external_ref)
    if creator == "missing":
        await batch.delete_job(state.batch_name)
    publish = AsyncMock()
    monkeypatch.setattr(lifecycle.skill2env, "reconcile_generation_credential", publish)
    delete = AsyncMock(wraps=secrets.delete_secret)
    monkeypatch.setattr(secrets, "delete_secret", delete)
    await lifecycle.reconcile_credential(session, services, job, runner)
    saved = ConversionHandle.model_validate_json(
        (await runner.read_handle(job.job_id)).external_ref
    )
    assert not saved.auth_reconciled and saved.secret_version == state.secret_version
    assert state.secret_id in secrets.payloads
    publish.assert_not_awaited()
    delete.assert_not_awaited()
    secrets.read_secret_version.assert_not_awaited()
