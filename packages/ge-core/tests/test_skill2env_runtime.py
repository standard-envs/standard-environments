"""Cloud phase boundaries and hostile artifact handling for private conversion."""

from __future__ import annotations

import io
import json
import tarfile
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from ge_core.adapters.gcp_batch_runner import GcpBatchClients
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.config import Settings, Skill2EnvSettings, StorageSettings
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.gcp_batch.testing import (
    FakeBatch,
    FakeImages,
    FakeSecrets,
    batch_settings,
    code_wheel,
)
from ge_core.models.credential import CredentialMaterial
from ge_core.ports.runner import JobSpec, RunStatus, RuntimeState
from ge_core.runner_code import RunnerCode
from ge_core.skill2env.contracts import GenerationInput, GenerationResult, SkillSource
from ge_core.skill2env.gcp_runner import (
    ConversionHandle,
    Skill2EnvGcpRunner,
    object_name,
)
from ge_core.skill2env.runtime import archive_candidates, extract_candidates


@pytest.fixture
def harness(tmp_path):
    """Create the real remote journal around existing Batch fake channels."""
    image = "registry.example.com/ge/conversion@sha256:" + "a" * 64
    settings = Settings(
        storage=StorageSettings(
            backend="gcs",
            bucket="cas",
            project="proj",
            signing_service_account="signer@example.com",
        ),
        gcpbatch=batch_settings(egress_sidecar_image=image),
        skill2env=Skill2EnvSettings(
            enabled=True,
            generator_image=image,
            validation_image=image,
            codex_image=image,
            generation_service_account="creator@example.com",
            validation_service_account="validator@example.com",
            isolation_policy_version="1",
        ),
    )
    batch, secrets, named = (
        FakeBatch(),
        FakeSecrets(),
        LocalNamedObjectStore(tmp_path / "named"),
    )
    images = FakeImages("sha256:" + "a" * 64)
    images.entrypoint = [
        "python",
        "/opt/ge/runner_bootstrap.py",
        "ge_core.skill2env.runtime",
    ]
    channels = GcpBatchClients(
        images=images,
        batch=batch,
        secrets=secrets,
        named=named,
        batch_cas=LocalFileStorage(tmp_path / "cas"),
    )

    async def clients():
        """Return channels without loading cloud credentials."""
        return channels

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
    runner = Skill2EnvGcpRunner(
        settings, clients, code=RunnerCode(lambda: (code_wheel(tmp_path / "code"),))
    )
    spec = JobSpec(
        job_id=request.job_id,
        submitted_by="alice",
        environment="gcpbatch",
        harbor_job_config={"skill2env": request.model_dump(mode="json")},
        credential=CredentialMaterial(
            env={"CODEX_AUTH_JSON": '{"tokens":{"refresh_token":"owner-token"}}'}
        ),
    )
    return runner, batch, secrets, named, request, spec


@pytest.mark.asyncio
async def test_phase_transition_recovers_remote_state_without_validation_credential(
    harness,
):
    """A restarted worker adopts one creator and one credential-free validator."""
    runner, batch, secrets, named, request, spec = harness
    handle = await runner.submit(spec)
    assert len(batch.requests) == 1
    assert batch.requests[0].service_account == "creator@example.com"
    assert "owner-token" not in handle.external_ref
    state = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(state.batch_name, "SUCCEEDED")
    await named.write(
        object_name(request.job_id, "generation", "done.json"),
        json.dumps({"job_id": str(request.job_id), "phase": "generation"}).encode(),
    )
    resumed = Skill2EnvGcpRunner(runner.settings, runner._clients, code=runner._code)
    current = await resumed.status(handle)
    assert len(batch.requests) == 2
    assert batch.requests[1].secret_env == {}
    assert batch.requests[1].service_account == "validator@example.com"
    assert current.status is RunStatus.RUNNING
    await resumed.status(handle)
    assert len(batch.requests) == 2
    validation = ConversionHandle.model_validate_json(current.external_ref)
    batch.set_state(validation.batch_name, "SUCCEEDED")
    result = GenerationResult(
        job_id=request.job_id,
        owner_id=request.owner_id,
        source_bundle_digest=request.source.bundle_digest,
        candidates=[],
    )
    await named.write(
        object_name(request.job_id, "validation", "result.json"),
        result.model_dump_json().encode(),
    )
    await named.write(
        object_name(request.job_id, "validation", "done.json"),
        json.dumps({"job_id": str(request.job_id), "phase": "validation"}).encode(),
    )
    final = await resumed.status(handle)
    assert final.status is RunStatus.SUCCEEDED
    assert await resumed.collect(final) == result.model_dump(mode="json")
    await resumed.discard_secrets(request.job_id)
    assert not secrets.payloads


@pytest.mark.asyncio
async def test_vm_success_without_receipt_never_grants_validation(harness):
    """A clean VM exit cannot manufacture a trusted acceptance receipt."""
    runner, batch, _, _, _, spec = harness
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(state.batch_name, "SUCCEEDED")
    current = await runner.status(handle)
    assert current.status is RunStatus.FAILED
    assert "without its completion receipt" in current.error
    assert len(batch.requests) == 1


@pytest.mark.asyncio
async def test_uncertain_create_is_adopted_once(harness):
    """Remote control state survives a create failure without duplicating authoring."""
    runner, batch, _, _, request, spec = harness
    batch.create_failures = 1
    with pytest.raises(RuntimeError, match="503"):
        await runner.submit(spec)
    saved = await runner.read_handle(request.job_id)
    assert saved is not None
    await runner.status(saved)
    await runner.submit(spec)
    assert len(batch.requests) == 1


@pytest.mark.asyncio
async def test_cancel_waits_for_external_shutdown(harness):
    """Cancellation cannot release credentials while the VM still runs."""
    runner, batch, secrets, _, request, spec = harness
    handle = await runner.submit(spec)
    batch.async_cancel = True
    current = await runner.cancel(handle)
    assert current.status is RunStatus.RUNNING
    assert await runner.runtime_state(request.job_id) is RuntimeState.ACTIVE
    with pytest.raises(RuntimeError, match="still active"):
        await runner.discard_secrets(request.job_id)
    state = ConversionHandle.model_validate_json(current.external_ref)
    batch.set_state(state.batch_name, "CANCELLED")
    final = await runner.status(current)
    assert final.status is RunStatus.CANCELLED
    assert len(batch.requests) == 1
    await runner.discard_secrets(request.job_id)
    assert not secrets.payloads


@pytest.mark.asyncio
async def test_edited_version_bypasses_creator_and_credential(harness):
    """Revalidation launches only the credential-free validation VM."""
    runner, batch, secrets, _, request, spec = harness
    updated = request.model_copy(
        update={
            "revalidate_task_id": uuid4(),
            "revalidate_task_digest": "sha256:" + "d" * 64,
            "revalidate_archive_digest": "sha256:" + "e" * 64,
        }
    )
    spec.harbor_job_config = {"skill2env": updated.model_dump(mode="json")}
    spec.credential = None
    await runner.submit(spec)
    assert len(batch.requests) == 1
    assert batch.requests[0].secret_env == {}
    assert batch.requests[0].service_account == "validator@example.com"
    assert not secrets.payloads


@pytest.mark.asyncio
async def test_unconfigured_isolation_refuses_before_secret_or_vm(harness):
    """The rollout switch cannot override missing isolation authority."""
    runner, batch, secrets, _, _, spec = harness
    runner.settings.skill2env.isolation_policy_version = None
    with pytest.raises(ValueError, match="isolation_policy_version"):
        await runner.submit(spec)
    assert not batch.requests
    assert not secrets.payloads


@pytest.mark.parametrize(
    "name,kind",
    [
        ("../escape", tarfile.REGTYPE),
        ("link", tarfile.SYMTYPE),
        ("fifo", tarfile.FIFOTYPE),
    ],
)
def test_hostile_candidate_archive_rejected(tmp_path: Path, name, kind):
    """Artifacts cannot escape extraction or plant special filesystem objects."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        entry = tarfile.TarInfo(name)
        entry.type = kind
        entry.linkname = "/etc/passwd"
        archive.addfile(entry)
    with pytest.raises(ValueError, match="unsafe"):
        extract_candidates(stream.getvalue(), tmp_path / "out")


def test_regular_candidate_archive_roundtrip(tmp_path: Path):
    """A regular candidate bundle preserves its exact acceptance input bytes."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "inventory.json").write_text("{}")
    (source / "task").mkdir()
    (source / "task" / "task.toml").write_text("version='1.0'")
    target = tmp_path / "target"
    extract_candidates(archive_candidates(source), target)
    assert (target / "task" / "task.toml").read_bytes() == (
        source / "task" / "task.toml"
    ).read_bytes()


@pytest.mark.asyncio
async def test_rotation_is_read_only_after_vm_stops_and_cleared_after_reconcile(
    harness,
):
    """Native refresh material stays private until the creator stops."""
    runner, batch, secrets, _, request, spec = harness
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    reads = []

    async def read_version(name):
        """Supply the sealed original and rotated provider versions."""
        reads.append(name)
        return b'{"rotated":true}' if name.endswith("/latest") else b'{"original":true}'

    secrets.read_secret_version = read_version
    assert await runner.read_auth_rotation(request.job_id) is None
    assert not reads
    batch.set_state(state.batch_name, "FAILED")
    assert await runner.read_auth_rotation(request.job_id) == (
        '{"original":true}',
        '{"rotated":true}',
    )
    await runner.release_auth_rotation(request.job_id)
    assert not secrets.payloads
    assert await runner.read_auth_rotation(request.job_id) is None
    restored = await runner.read_handle(request.job_id)
    assert ConversionHandle.model_validate_json(restored.external_ref).auth_reconciled


@pytest.mark.asyncio
async def test_outer_deadline_cancels_once_and_records_failure(harness):
    """An expired conversion stops the VM and reports timeout instead of recursing."""
    runner, batch, _, _, _, spec = harness
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    state.created_at -= timedelta(hours=25)
    await runner._save(state)
    current = await runner.status(handle)
    assert current.status is RunStatus.FAILED
    assert current.error == "Skill2Env conversion deadline exceeded"
    assert batch.cancel_attempts == 1
    assert len(batch.requests) == 1
