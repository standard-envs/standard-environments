"""Cloud phase boundaries and hostile artifact handling for private conversion."""

from __future__ import annotations

import io
import json
import tarfile
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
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
from ge_core.plugins.skill2env.contracts import (
    GenerationInput,
    GenerationResult,
    SkillSource,
)
from ge_core.plugins.skill2env.gcp_runner import (
    ConversionHandle,
    Skill2EnvGcpRunner,
    object_name,
)
from ge_core.plugins.skill2env.runtime import archive_candidates, extract_candidates
from ge_core.ports.runner import JobSpec, RunStatus, RuntimeState
from ge_core.runner_bootstrap import CODE_STORE_ENV, CODE_WHEELS_ENV
from ge_core.runner_code import RunnerCode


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
            generation_service_account="creator@proj.iam.gserviceaccount.com",
            validation_service_account="validator@proj.iam.gserviceaccount.com",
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
        "ge_core.plugins.skill2env.runtime",
    ]
    channels = GcpBatchClients(
        images=images,
        batch=batch,
        secrets=secrets,
        named=named,
        tree_cas=LocalFileStorage(tmp_path / "cas"),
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

    async def admit_phase(request):
        """Admit this fake Batch request without accessing shared capacity."""

    runner = Skill2EnvGcpRunner(
        settings,
        clients,
        code=RunnerCode(lambda: (code_wheel(tmp_path / "code"),)),
        admit_phase=admit_phase,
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
    assert batch.requests[0].service_account == "creator@proj.iam.gserviceaccount.com"
    assert "owner-token" not in handle.external_ref
    state = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(state.batch_name, "SUCCEEDED")
    await named.write(
        object_name(request.job_id, "generation", "done.json"),
        json.dumps({"job_id": str(request.job_id), "phase": "generation"}).encode(),
    )
    resumed = Skill2EnvGcpRunner(
        runner.settings,
        runner._clients,
        code=runner._code,
        admit_phase=runner._admit_phase,
    )
    waiting = await resumed.status(handle)
    assert waiting.status is RunStatus.RUNNING
    assert len(batch.requests) == 1
    await resumed.release_auth_rotation(request.job_id)
    current = await resumed.status(handle)
    assert len(batch.requests) == 2
    assert batch.requests[1].secret_env == {}
    assert batch.requests[1].service_account == "validator@proj.iam.gserviceaccount.com"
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
    channels = await runner._clients()
    assert channels.tree_cas is not None
    for phase_request in batch.requests:
        assert phase_request.plain_env[CODE_STORE_ENV] == "gs://cas"
        assert (
            phase_request.plain_env["GE_SKILL2ENV_BUCKET"]
            == runner.settings.gcpbatch.bucket
        )
        assert phase_request.plain_env["GE_SKILL2ENV_CAS_BUCKET"] == "cas"
        for wheel in phase_request.plain_env[CODE_WHEELS_ENV].split():
            _, digest = wheel.split("=", 1)
            assert (
                await channels.tree_cas.get_bytes(digest)
                == b"PK\x03\x04 a built ge-core wheel"
            )
    await resumed.discard_secrets(request.job_id)
    assert not secrets.payloads


@pytest.mark.asyncio
async def test_vm_success_without_receipt_never_grants_validation(harness):
    """A clean VM exit cannot manufacture a trusted acceptance receipt."""
    runner, batch, _, _, _, spec = harness
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(state.batch_name, "SUCCEEDED")
    await runner.release_auth_rotation(handle.job_id)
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
    await runner.release_auth_rotation(request.job_id)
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
    assert batch.requests[0].service_account == "validator@proj.iam.gserviceaccount.com"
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
    await runner.release_auth_rotation(handle.job_id)
    current = await runner.status(current)
    assert current.status is RunStatus.FAILED
    assert current.error == "Skill2Env conversion deadline exceeded"
    assert batch.cancel_attempts == 1
    assert len(batch.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["RUNNING", "SUCCEEDED"])
async def test_reconcile_retains_foreign_conversion_vm_and_secrets(harness, state):
    """A database's sweep cannot reap conversions owned by another database."""
    runner, batch, secrets, _, request, spec = harness
    handle = await runner.submit(spec)
    conversion = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(conversion.batch_name, state)
    between_phases = uuid4()
    between_secret = f"ge-skill2env-{between_phases}"
    secrets.payloads[between_secret] = b"foreign-between-phase-login"
    report = await runner.reconcile([], [])
    assert not batch.cancelled
    assert not batch.deleted
    assert f"ge-skill2env-{request.job_id}" in secrets.payloads
    assert between_secret in secrets.payloads
    assert report.foreign_jobs == [conversion.batch_name]
    assert report.foreign_secrets == [f"ge-skill2env-{request.job_id}", between_secret]


@pytest.mark.asyncio
async def test_reconcile_still_cleans_known_terminal_conversion(harness):
    """Foreign protection preserves cleanup of this database's expired conversions."""
    runner, batch, secrets, _, request, spec = harness
    handle = await runner.submit(spec)
    conversion = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(conversion.batch_name, "SUCCEEDED")
    conversion.auth_reconciled = True
    await runner._save(conversion)
    report = await runner.reconcile([], [request.job_id])
    assert report.deleted_jobs == [conversion.batch_name]
    assert report.deleted_secrets == [f"ge-skill2env-{request.job_id}"]
    assert not secrets.payloads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rotated",
    [
        "",
        "not-json",
        "[]",
        '{"tokens":"wrong-shape"}',
        '{"tokens":{"account_id":"foreign","access_token":"a","refresh_token":"b"}}',
        '{"tokens":{"account_id":"owner","access_token":"","refresh_token":"b"}}',
    ],
)
async def test_runtime_does_not_publish_corrupt_or_foreign_native_rotation(
    harness,
    tmp_path,
    monkeypatch,
    rotated,
):
    """A corrupted creator login never enters the sealed reconciliation channel."""
    await _generation_rotation_probe(harness, tmp_path, monkeypatch, rotated)


async def _generation_rotation_probe(
    harness,
    tmp_path,
    monkeypatch,
    rotated,
    *,
    expected=None,
    real_network=False,
    phase="generation",
    failure=None,
    credential=True,
    default_image=False,
    secret_reference=False,
):
    """Execute the phase adapter with mocked cloud and creator channels."""
    from types import SimpleNamespace

    from google.cloud import secretmanager

    from ge_core.plugins.skill2env import engine, runtime

    _, _, _, _, request, _ = harness
    published = []
    written = {}
    closed = set()
    original = json.dumps(
        {
            "auth_mode": "chatgpt",
            "tokens": {
                "account_id": "owner",
                "access_token": "original-access-token",
                "refresh_token": "original-refresh-token",
            },
        }
    )
    for key, value in {
        "GE_SKILL2ENV_BUCKET": "batch",
        "GE_SKILL2ENV_PROJECT": "project",
        "GE_SKILL2ENV_CAS_BUCKET": "cas",
        "GE_SKILL2ENV_CAS_PROJECT": "project",
        "GE_SKILL2ENV_AUTH_JSON": original,
        "GE_SKILL2ENV_AUTH_VERSION": "projects/p/secrets/owner/versions/1",
        "GE_SKILL2ENV_POLICY": json.dumps(
            {
                "egress_sidecar_image": "sidecar",
                "allowed_hosts": [],
                "build_allowed_hosts": [],
                "cpus": 8,
                "memory_mb": 16384,
                "max_parallel_workers": 4,
                "codex_image": None if default_image else "codex",
            }
        ),
    }.items():
        monkeypatch.setenv(key, value)

    class Named:
        """Store only a frozen request and observable credential-free result objects."""

        def __init__(self, *args, **kwargs):
            """Accept cloud constructor arguments without network access."""

        async def read(self, name):
            """Return the source request published by the API."""
            if name.endswith("candidates.tar.gz"):
                candidates = tmp_path / "handoff"
                candidates.mkdir()
                (candidates / "inventory.json").write_text(
                    json.dumps(
                        {
                            "job_id": str(request.job_id),
                            "owner_id": request.owner_id,
                            "source_bundle_digest": request.source.bundle_digest,
                            "attempts": [
                                {"variant": 0, "status": "candidate", "path": "task"}
                            ],
                        }
                    )
                )
                return runtime.archive_candidates(candidates)
            return request.model_dump_json().encode()

        async def read_prefix(self, name, max_bytes):
            """Read a bounded prefix of the fake object."""
            return (await self.read(name))[:max_bytes]

        async def write(self, name, data):
            """Capture only trusted progress and completion objects."""
            if name.endswith("done.json"):
                assert {"named", "storage"} <= closed
            written[name] = data

        async def close(self):
            """Close the mock channel without external resources."""
            closed.add("named")

    class Network:
        """Represent an already established isolated creator network."""

        owner = "isolated"

        def __init__(self, *args, **kwargs):
            """Keep cloud policy inputs outside the mocked creator."""

        async def start(self, command):
            """Avoid setting up real containers in this deterministic unit test."""

        async def close(self, command):
            """Simulate complete cleanup of the isolated network."""
            closed.add("network")
            if failure == "network":
                raise RuntimeError("network cleanup failed")

        def proxy_environment(self):
            """Return no ambient credentials to the creator."""
            return {}

        def container_environment(self):
            """The creator's proxy variables for tools that ignore HTTP(S)_PROXY."""
            return {"JAVA_TOOL_OPTIONS": "-Dhttps.proxyHost=proxy"}

    async def close():
        """Close the mock content-addressed storage channel."""
        closed.add("storage")

    async def materialise(*args):
        """Supply the selected source snapshot without writing outside test scratch."""
        source = tmp_path / "source"
        source.mkdir(exist_ok=True)
        return source

    async def docker(*args, **kwargs):
        """Avoid real cloud image pulls while exercising the adapter lifecycle."""
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            name = "ge-s2e-" + request.job_id.hex + "-network"
            return json.dumps({name: {"IPAddress": "172.18.0.2"}})
        return ""

    @asynccontextmanager
    async def image(work, override, **kwargs):
        """Keep the source-builder output alive across the native authoring call."""
        assert override is None
        assert kwargs == {"cpus": 8, "memory_mb": 16384, "build_allowed_hosts": []}
        try:
            yield "ge-task-build-owned:environment-main"
        finally:
            closed.add("image")

    def create(request, auth, work, *args, **kwargs):
        """Simulate the native creator changing only its private login file."""
        if not real_network:
            env = kwargs["container_args"]
            assert "JAVA_TOOL_OPTIONS=-Dhttps.proxyHost=proxy" in env
            assert (
                env[env.index("JAVA_TOOL_OPTIONS=-Dhttps.proxyHost=proxy") - 1]
                == "--env"
            )
        if default_image:
            assert kwargs["generator_image"] == "ge-task-build-owned:environment-main"
            assert "image" not in closed
        auth.write_text(rotated)
        if failure == "creator":
            raise RuntimeError("creator failed")
        candidate = work / "candidates"
        candidate.mkdir()
        (candidate / "inventory.json").write_text("{}")
        return candidate

    def add_version(**kwargs):
        """Observe the only sealed payload publication boundary."""
        assert not (tmp_path / "work" / str(request.job_id) / "credential").exists()
        if failure == "rotation":
            raise RuntimeError("rotation publication failed")
        published.append(bytes(kwargs["payload"].data))

    async def validate(request, work, candidates, storage, **kwargs):
        """Observe credential-free validation of the bound generation handoff."""
        assert kwargs["run_trials"] == (request.revalidate_task_id is not None)
        assert not (work.parent / "credential").exists()
        inventory = json.loads((candidates / "inventory.json").read_text())
        assert inventory["job_id"] == str(request.job_id)
        assert inventory["owner_id"] == request.owner_id
        assert inventory["source_bundle_digest"] == request.source.bundle_digest
        return GenerationResult(
            job_id=request.job_id,
            owner_id=request.owner_id,
            source_bundle_digest=request.source.bundle_digest,
            candidates=[],
        )

    monkeypatch.setattr(
        runtime,
        "Path",
        lambda value: tmp_path / "work" if value == "/work/skill2env" else Path(value),
    )
    monkeypatch.setattr(runtime, "GcsNamedObjectStore", Named)
    monkeypatch.setattr(
        runtime, "GcsStorage", lambda *args, **kwargs: SimpleNamespace(close=close)
    )
    if not real_network:
        monkeypatch.setattr(runtime, "BuildNetwork", Network)
    monkeypatch.setattr(runtime, "materialise_bundle", materialise)
    monkeypatch.setattr(runtime, "docker_command", docker)
    monkeypatch.setattr(engine, "generate_candidates", create)
    monkeypatch.setattr(engine, "validate_candidates", validate)
    if default_image:
        from ge_core.plugins.skill2env import creator_image

        monkeypatch.setattr(creator_image, "creator_image", image)
    monkeypatch.setattr(
        secretmanager,
        "SecretManagerServiceClient",
        lambda: SimpleNamespace(
            access_secret_version=lambda *, name: SimpleNamespace(
                payload=SimpleNamespace(data=original.encode())
            ),
            add_secret_version=add_version,
            transport=SimpleNamespace(close=lambda: None),
        ),
    )
    if failure == "missing_credential" or not credential:
        monkeypatch.delenv("GE_SKILL2ENV_AUTH_JSON")
        monkeypatch.delenv("GE_SKILL2ENV_AUTH_VERSION")
    if secret_reference:
        monkeypatch.delenv("GE_SKILL2ENV_AUTH_JSON", raising=False)
    run_id = uuid4() if failure == "identity" else request.job_id
    if failure or (phase == "validation" and credential):
        error = {
            "creator": "creator failed",
            "rotation": "rotation publication failed",
            "network": "network cleanup failed",
            "identity": "identity mismatch",
            "missing_credential": "conversion credential missing",
        }.get(failure, "forbidden credential material")
        with pytest.raises((RuntimeError, ValueError), match=error):
            await runtime.run_phase(run_id, phase)
        assert object_name(run_id, phase, "done.json") not in written
        assert object_name(run_id, phase, "result.json") not in written
        if failure in {"creator", "network"}:
            assert published == [rotated.encode()]
    else:
        await runtime.run_phase(request.job_id, phase)
        assert published == ([] if expected is None else [expected.encode()])
        assert object_name(request.job_id, phase, "done.json") in written
        if phase == "validation":
            result = GenerationResult.model_validate_json(
                written[object_name(request.job_id, phase, "result.json")]
            )
            assert (
                result.job_id == request.job_id and result.owner_id == request.owner_id
            )
    assert not (tmp_path / "work" / str(request.job_id) / "credential").exists()
    assert {"named", "storage"} <= closed
    if default_image:
        assert "image" in closed
    if failure in {"creator", "rotation", "network"}:
        assert "network" in closed


async def test_hosted_phase_builds_default_image_before_authoring(
    harness, tmp_path, monkeypatch
):
    """The phase passes its built image to authoring and cleans it afterward."""
    await _generation_rotation_probe(
        harness, tmp_path, monkeypatch, "{}", default_image=True
    )


@pytest.mark.asyncio
async def test_generation_creates_private_root_for_real_network_policy(
    harness, tmp_path, monkeypatch
):
    """A fresh phase can prepare network policy before any creator starts."""
    await _generation_rotation_probe(
        harness, tmp_path, monkeypatch, "{}", real_network=True
    )
    root = tmp_path / "work" / str(harness[4].job_id) / "network"
    assert root.stat().st_mode & 0o777 == 0o700
    assert (root / "network-policy" / "build-client.nft").is_file()


@pytest.mark.parametrize(
    "failure", ["creator", "rotation", "network", "identity", "missing_credential"]
)
async def test_runtime_failure_cleans_every_phase_boundary(
    harness, tmp_path, monkeypatch, failure
):
    """Every failure removes the usable login and closes phase resources."""
    rotated = json.dumps(
        {
            "auth_mode": "chatgpt",
            "tokens": {
                "account_id": "owner",
                "access_token": "rotated",
                "refresh_token": "rotated",
            },
        }
    )
    await _generation_rotation_probe(
        harness, tmp_path, monkeypatch, rotated, failure=failure
    )


async def test_validation_phase_refuses_creator_credentials(
    harness, tmp_path, monkeypatch
):
    """Validation refuses native login material without writing a completion receipt."""
    await _generation_rotation_probe(
        harness, tmp_path, monkeypatch, "{}", phase="validation"
    )


async def test_validation_phase_publishes_bound_result_after_cleanup(
    harness, tmp_path, monkeypatch
):
    """Credential-free validation writes the result before its completion receipt."""
    await _generation_rotation_probe(
        harness, tmp_path, monkeypatch, "{}", phase="validation", credential=False
    )


@pytest.mark.asyncio
async def test_runtime_publishes_valid_same_account_rotation(
    harness, tmp_path, monkeypatch
):
    """A genuine native token change still reaches the sealed lifecycle channel."""
    rotated = json.dumps(
        {
            "auth_mode": "chatgpt",
            "tokens": {
                "account_id": "owner",
                "access_token": "rotated-access-token",
                "refresh_token": "rotated-refresh-token",
            },
        }
    )
    await _generation_rotation_probe(
        harness, tmp_path, monkeypatch, rotated, expected=rotated
    )


def test_candidate_extraction_uses_validator_entry_cap(tmp_path, monkeypatch):
    """An archive above the validator's entry cap cannot enter the validation VM."""
    from ge_core.plugins.skill2env import runtime

    monkeypatch.setattr(runtime, "MAX_HANDOFF_FILES", 2)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for index in range(runtime.MAX_HANDOFF_FILES + 1):
            entry = tarfile.TarInfo(str(index))
            entry.type = tarfile.DIRTYPE
            archive.addfile(entry)
    with pytest.raises(ValueError, match="extraction limits"):
        extract_candidates(buffer.getvalue(), tmp_path / "candidate")


def test_candidate_traversal_stops_when_the_shared_entry_cap_is_exceeded(
    tmp_path, monkeypatch
):
    """Huge directories stop at the bound without collecting the remaining entries."""
    from types import SimpleNamespace

    from ge_core.plugins.skill2env import contracts

    seen = []

    class Scandir:
        """Supply an unbounded directory stream without creating thousands of files."""

        def __enter__(self):
            """Enter the streamed directory iterator."""
            return self.entries()

        def __exit__(self, *args):
            """Close the stream after the shared cap rejects another entry."""

        def entries(self):
            """Yield regular files and record how many were examined."""
            for index in range(1000):
                seen.append(index)
                yield SimpleNamespace(
                    path=str(tmp_path / str(index)),
                    is_symlink=lambda: False,
                    is_file=lambda: True,
                    is_dir=lambda: False,
                    stat=lambda: SimpleNamespace(st_size=1, st_nlink=1),
                )

    monkeypatch.setattr(contracts, "MAX_CANDIDATE_FILES", 2)
    monkeypatch.setattr(contracts.os, "scandir", lambda path: Scandir())
    with pytest.raises(ValueError, match="file count limit"):
        contracts.validate_regular_tree(tmp_path)
    assert seen == [0, 1, 2]


@pytest.mark.parametrize("violation", ["count", "bytes", "link"])
def test_engine_and_archive_share_candidate_tree_refusals(
    tmp_path, monkeypatch, violation
):
    """Per-task and aggregate limits independently refuse oversized or linked trees."""
    from ge_core.plugins.skill2env import contracts, engine, runtime

    for index in range(3):
        (tmp_path / str(index)).write_bytes(b"bounded")
    if violation == "count":
        monkeypatch.setattr(contracts, "MAX_CANDIDATE_FILES", 2)
        monkeypatch.setattr(runtime, "MAX_HANDOFF_FILES", 2)
    elif violation == "bytes":
        monkeypatch.setattr(contracts, "MAX_CANDIDATE_BYTES", 5)
        monkeypatch.setattr(runtime, "MAX_HANDOFF_BYTES", 5)
    else:
        (tmp_path / "link").symlink_to(tmp_path / "0")
    for validate in (engine.validate_regular_tree, archive_candidates):
        with pytest.raises(ValueError):
            validate(tmp_path)


def test_default_build_allowlist_covers_docker_public_pull_endpoints():
    """The default Python base can reach Docker's registry, auth and delivery hosts."""
    required = {
        "registry-1.docker.io",
        "auth.docker.io",
        "production.cloudfront.docker.com",
    }
    assert required <= set(Skill2EnvSettings().build_allowed_hosts)
    assert Skill2EnvSettings(build_allowed_hosts=[]).build_allowed_hosts == []


@pytest.mark.parametrize(
    "fault", [None, "no_trial", "extra_trial", "exception", "verifier", "rewards"]
)
def test_secured_harbor_refuses_incomplete_or_exceptional_trials(
    tmp_path, monkeypatch, fault
):
    """Only one exception-free Harbor trial with verifier rewards can be accepted."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from harbor.job import Job

    from ge_core.plugins.skill2env._upstream.buildaudit import BuildAuditError
    from ge_core.plugins.skill2env.runtime import SecuredHarborTrialRunner

    task = tmp_path / "task"
    task.mkdir()
    rewards = {"artifact": 1.0}
    trial = SimpleNamespace(
        trial_name="trial",
        exception_info="failed" if fault == "exception" else None,
        verifier_result=None
        if fault == "verifier"
        else SimpleNamespace(rewards=None if fault == "rewards" else rewards),
    )
    trials = (
        []
        if fault == "no_trial"
        else [trial, trial]
        if fault == "extra_trial"
        else [trial]
    )
    job = SimpleNamespace(
        job_dir=tmp_path / "jobs" / "oracle",
        run=AsyncMock(return_value=SimpleNamespace(trial_results=trials)),
    )
    create = AsyncMock(return_value=job)
    monkeypatch.setattr(Job, "create", create)
    runner = SecuredHarborTrialRunner()
    if fault is None:
        assert runner.run(task, agent="oracle", jobs_dir=tmp_path / "jobs") == rewards
    else:
        with pytest.raises(BuildAuditError):
            runner.run(task, agent="oracle", jobs_dir=tmp_path / "jobs")
    config = create.await_args.args[0]
    assert config.n_attempts == config.n_concurrent_trials == 1
    assert (
        config.environment.import_path
        == "ge_core.harbor.source_environment:SourceDockerEnvironment"
    )


def test_multi_candidate_handoff_roundtrip_preserves_two_large_tasks(tmp_path):
    """Two valid 80 MiB variants survive the production inventory archive handoff."""
    import hashlib

    from ge_core.plugins.skill2env.contracts import validate_regular_tree

    job = uuid4()
    source = tmp_path / "candidates"
    source.mkdir()
    attempts = []
    for variant in range(2):
        name = f"generation-{job.hex}-v{variant}"
        root = source / name
        (root / "environment").mkdir(parents=True)
        (root / "task.toml").write_text("version='1.0'\n")
        with (root / "environment" / "data.bin").open("wb") as payload:
            payload.write(b"seeded task data")
            payload.truncate(80 * 1024**2)
        validate_regular_tree(root)
        attempts.append(
            {"variant": variant, "task_name": name, "status": "candidate", "path": name}
        )
    inventory = {
        "job_id": str(job),
        "owner_id": "alice",
        "source_bundle_digest": "a" * 64,
        "attempts": attempts,
    }
    (source / "inventory.json").write_text(json.dumps(inventory))
    target = tmp_path / "extracted"
    extract_candidates(archive_candidates(source), target)
    assert json.loads((target / "inventory.json").read_text()) == inventory
    for attempt in attempts:
        root = target / attempt["path"]
        validate_regular_tree(root)
        assert (root / "environment" / "data.bin").stat().st_size == 80 * 1024**2
        for path in (source / attempt["path"]).rglob("*"):
            if path.is_file():
                relative = path.relative_to(source)
                with path.open("rb") as before, (target / relative).open("rb") as after:
                    assert (
                        hashlib.file_digest(before, "sha256").digest()
                        == hashlib.file_digest(after, "sha256").digest()
                    )


async def test_generation_fetches_login_inside_vm(harness, tmp_path, monkeypatch):
    """A version-only launch supplies the creator login without a secret environment."""
    await _generation_rotation_probe(
        harness, tmp_path, monkeypatch, "{}", secret_reference=True
    )


async def test_launch_never_expands_login_into_batch_command(harness):
    """Batch sees only a version identifier, never the expanded login payload."""
    runner, batch, _, _, _, spec = harness
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    launch = batch.requests[0]
    assert launch.secret_env == {}
    assert "GE_SKILL2ENV_AUTH_JSON" not in launch.plain_env
    assert launch.plain_env["GE_SKILL2ENV_AUTH_VERSION"] == state.secret_version


@pytest.mark.parametrize("failure", [None, RuntimeError("secret read failed")])
async def test_auth_version_fetch_closes_transport(monkeypatch, failure):
    """Secret reads use the exact version and close the client on success or failure."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from google.cloud import secretmanager

    from ge_core.plugins.skill2env import runtime

    version = "projects/p/secrets/owner/versions/7"
    read = Mock(
        return_value=SimpleNamespace(payload=SimpleNamespace(data=b"{}")),
        side_effect=failure,
    )
    close = Mock()
    monkeypatch.setattr(
        secretmanager,
        "SecretManagerServiceClient",
        lambda: SimpleNamespace(
            access_secret_version=read, transport=SimpleNamespace(close=close)
        ),
    )
    if failure:
        with pytest.raises(RuntimeError, match="secret read failed"):
            await runtime.read_auth_version(version)
    else:
        assert await runtime.read_auth_version(version) == "{}"
    read.assert_called_once_with(name=version)
    close.assert_called_once_with()


class _RecordingMeter:
    """Keeps every launch and ending the runner reports."""

    def __init__(self) -> None:
        """Start with nothing recorded."""
        self.launched_keys: list[str] = []
        self.endings: list = []

    async def launched(self, record) -> None:  # noqa: ANN001
        """Note the launch."""
        self.launched_keys.append(record.attempt_key)

    async def ended(self, ending) -> None:  # noqa: ANN001
        """Note the ending."""
        self.endings.append(ending)


@pytest.mark.asyncio
async def test_generation_closes_at_its_own_end_when_validation_starts(harness):
    """PR 1048 review: generation's attempt ends with its VM, not at the job's end,
    so it never takes validation's runtime or outcome."""
    runner, batch, _, named, request, spec = harness
    meter = _RecordingMeter()
    runner.use_launch_meter(meter)
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    ran = datetime(2026, 8, 28, 12, 1, tzinfo=UTC)
    done = datetime(2026, 8, 28, 12, 9, tzinfo=UTC)
    batch.set_state(state.batch_name, "RUNNING", at=ran)
    batch.set_state(state.batch_name, "SUCCEEDED", at=done)
    await named.write(
        object_name(request.job_id, "generation", "done.json"),
        json.dumps({"job_id": str(request.job_id), "phase": "generation"}).encode(),
    )
    await runner.status(handle)
    await runner.release_auth_rotation(request.job_id)
    await runner.status(handle)

    generation = state.batch_name.rsplit("/", 1)[-1]
    assert meter.launched_keys == [
        generation,
        f"ge-s2e-{request.job_id.hex}-validation",
    ]
    (ending,) = meter.endings
    assert (
        ending.attempt_key,
        ending.running_at,
        ending.ended_at,
        ending.completed,
    ) == (
        generation,
        ran,
        done,
        True,
    )
