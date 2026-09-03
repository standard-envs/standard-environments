"""`GcpBatchRunner` against in-memory Batch and Secret Manager fakes.

No cloud credentials: the fakes record every request so the tests can assert
on the exact job spec the estate would receive.
"""

from __future__ import annotations

import asyncio
import errno
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from ge_core.adapters.factory import build_gcp_batch_runner
from ge_core.adapters.gcp_batch_runner import (
    JOB_LABEL,
    MANAGED_LABEL,
    PHASE_LABEL,
    GcpBatchClients,
    GcpBatchRefused,
    GcpBatchRunner,
    ReconcileReport,
    preflight_reasons,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import bundle_path
from ge_core.config import GcpBatchSettings, Settings, StorageBackend, StorageSettings
from ge_core.gcp_batch.client import (
    CANCELLATION_IN_PROGRESS,
    CANCELLED,
    FAILED,
    QUEUED,
    RUNNING,
    SCHEDULED,
    SUCCEEDED,
    BatchEvent,
    BatchJobExists,
    BatchJobMissing,
    BatchJobRequest,
    BatchJobView,
    GoogleSecretClient,
    ReservationHold,
)
from ge_core.gcp_batch.handle import GcpBatchHandle, batch_job_id
from ge_core.gcp_batch.manifest import (
    SECRET_ENV_NAME,
    SOURCE_PATH_PLACEHOLDER,
    TASK_PATH_SCHEME,
    BatchPhase,
    CasLocation,
    PhaseDone,
    PhaseManifest,
    SecretPayload,
    done_object,
    manifest_object,
)
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.models.credential import CredentialMaterial
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus, RuntimeState

PROJECT = "proj"
REGION = "us-east1"
DIGEST = "sha256:" + "a" * 64


class FakeBatch:
    def __init__(self) -> None:
        self.requests: list[BatchJobRequest] = []
        self.jobs: dict[str, BatchJobView] = {}
        self.cancelled: list[str] = []
        self.deleted: list[str] = []
        self.fail_get = False
        self.fail_get_error: Exception | None = None
        self.list_jobs_error: Exception | None = None
        self.cancel_error: Exception | None = None
        self.cancel_attempts = 0

    def _name(self, job_id: str) -> str:
        return f"projects/{PROJECT}/locations/{REGION}/jobs/{job_id}"

    async def create_job(self, request: BatchJobRequest) -> BatchJobView:
        name = self._name(request.job_id)
        if name in self.jobs:
            raise BatchJobExists(name)
        self.requests.append(request)
        view = BatchJobView(
            name=name,
            uid=f"uid-{len(self.jobs)}",
            state=QUEUED,
            labels=dict(request.labels),
            create_time=datetime(2026, 8, 28, 12, 0, tzinfo=UTC),
        )
        self.jobs[name] = view
        return view

    async def get_job(self, name: str) -> BatchJobView:
        if self.fail_get_error is not None:
            raise self.fail_get_error
        if self.fail_get:
            raise RuntimeError("api down")
        if name not in self.jobs:
            raise BatchJobMissing(name)
        return self.jobs[name]

    #: Real Batch cancels asynchronously; tests opt in to that shape.
    async_cancel: bool = False
    #: Number of leading cancel_job calls that raise (transient API failure).
    cancel_failures: int = 0

    async def cancel_job(self, name: str) -> None:
        self.cancel_attempts += 1
        if self.cancel_error is not None:
            raise self.cancel_error
        if self.cancel_failures > 0:
            self.cancel_failures -= 1
            raise RuntimeError("batch cancel: 503")
        self.cancelled.append(name)
        self.set_state(
            name, "CANCELLATION_IN_PROGRESS" if self.async_cancel else CANCELLED
        )

    async def delete_job(self, name: str) -> None:
        self.deleted.append(name)
        self.jobs.pop(name, None)

    async def list_jobs(self, label_filter: str) -> list[BatchJobView]:
        if self.list_jobs_error is not None:
            raise self.list_jobs_error
        return list(self.jobs.values())

    def set_state(
        self,
        name: str,
        state: str,
        *,
        at: datetime | None = None,
        description: str | None = None,
    ) -> None:
        view = self.jobs[name]
        when = at or datetime(2026, 8, 28, 12, 5, tzinfo=UTC)
        events = (
            *view.events,
            BatchEvent(
                type="STATUS_CHANGED",
                time=when,
                description=description
                or f"Job state is set from {view.state} to {state}",
            ),
        )
        self.jobs[name] = BatchJobView(
            name=view.name,
            uid=view.uid,
            state=state,
            labels=view.labels,
            create_time=view.create_time,
            events=events,
        )


class SimultaneousFailureBatch(FakeBatch):
    def __init__(self) -> None:
        super().__init__()
        self.fail_together = False
        self.arrived = 0
        self.release = asyncio.Event()

    async def get_job(self, name: str) -> BatchJobView:
        if not self.fail_together:
            return await super().get_job(name)
        self.arrived += 1
        if self.arrived == 2:
            self.release.set()
        await self.release.wait()
        raise OSError(errno.EADDRNOTAVAIL, "Can't assign requested address")


class UnavailableChannelError(Exception):
    def code(self) -> object:
        return type("Status", (), {"name": "UNAVAILABLE"})()


class FakeSecrets:
    def __init__(self) -> None:
        self.payloads: dict[str, bytes] = {}
        self.accessors: dict[str, str] = {}
        self.deleted: list[str] = []
        self.ensure_calls = 0
        self.version_adds = 0
        self.fail_after_version = False

    async def ensure_secret(
        self, secret_id: str, payload: bytes, *, accessor: str, labels: dict[str, str]
    ) -> str:
        self.ensure_calls += 1
        if secret_id in self.payloads:
            if self.payloads[secret_id] != payload:
                raise ValueError("secret payload conflict")
            return f"projects/{PROJECT}/secrets/{secret_id}/versions/latest"
        self.payloads[secret_id] = payload
        self.accessors[secret_id] = accessor
        self.version_adds += 1
        if self.fail_after_version:
            self.fail_after_version = False
            raise OSError(errno.EADDRNOTAVAIL, "Can't assign requested address")
        return f"projects/{PROJECT}/secrets/{secret_id}/versions/1"

    async def delete_secret(self, secret_id: str) -> None:
        self.deleted.append(secret_id)
        self.payloads.pop(secret_id, None)

    async def list_secret_ids(self, prefix: str) -> list[str]:
        return [s for s in self.payloads if s.startswith(prefix)]


def _settings(**overrides: object) -> GcpBatchSettings:
    base = dict(
        project=PROJECT,
        region=REGION,
        bucket="proj-batch",
        boot_image="projects/proj/global/images/family/ge-batch-stock",
        fallback_machine_type="n2-standard-4",
        placement_timeout_seconds=600,
        runner_service_account="runner@proj.iam.gserviceaccount.com",
        runner_image="us-east1-docker.pkg.dev/proj/ge/runner@sha256:" + "b" * 64,
        registry_host="us-east1-docker.pkg.dev",
        worker_credential_ref="ref-1",
        network="ge-batch-vpc",
        subnetwork="ge-batch-subnet",
        job_retention_seconds=3600,
    )
    base.update(overrides)
    return GcpBatchSettings(**base)  # type: ignore[arg-type]


class FakeReservations:
    """Capacity as a set of (zone, machine_type) that can be reserved."""

    def __init__(self, available: set[tuple[str, str]]) -> None:
        self.available = available
        self.held: dict[str, tuple[str, str]] = {}
        self.released: list[str] = []

    async def find(self, name: str) -> ReservationHold | None:
        if name not in self.held:
            return None
        zone, machine_type = self.held[name]
        return ReservationHold(name=name, zone=zone, machine_type=machine_type)

    async def reserve(
        self, name: str, *, zone: str, machine_type: str
    ) -> ReservationHold | None:
        if name in self.held:  # AlreadyExists: adopt, whatever was asked for
            return await self.find(name)
        if (zone, machine_type) not in self.available:
            return None
        self.held[name] = (zone, machine_type)
        return ReservationHold(name=name, zone=zone, machine_type=machine_type)

    async def release(self, name: str, *, zone: str) -> None:
        self.held.pop(name, None)
        self.released.append(name)

    async def list_reservations(self, prefix: str) -> list[tuple[str, str]]:
        return [(n, z) for n, (z, _) in self.held.items() if n.startswith(prefix)]


class FailingNamedStore:
    def __init__(self, delegate: LocalNamedObjectStore) -> None:
        self.delegate = delegate
        self.read_error: Exception | None = None

    async def read(self, name: str) -> bytes:
        if self.read_error is not None:
            raise self.read_error
        return await self.delegate.read(name)

    async def write(self, name: str, data: bytes) -> None:
        await self.delegate.write(name, data)

    async def exists(self, name: str) -> bool:
        return await self.delegate.exists(name)

    async def delete_prefix(self, prefix: str) -> int:
        return await self.delegate.delete_prefix(prefix)


class Harness:
    def __init__(self, tmp_path: Path, settings: GcpBatchSettings | None = None):
        self.batch = FakeBatch()
        self.secrets = FakeSecrets()
        self.named = LocalNamedObjectStore(tmp_path / "named")
        self.cas = LocalFileStorage(tmp_path / "batch-cas")
        self.now = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
        self.settings = settings or _settings()
        self.runner = GcpBatchRunner(
            tmp_path / "runs",
            settings=self.settings,
            task_cas=CasLocation(bucket="proj-cas", project=PROJECT),
            clients=self._clients,
            n_concurrent_trials=2,
            clock=lambda: self.now,
        )
        self.bundle_root = tmp_path / "bundles"

    async def _clients(self) -> GcpBatchClients:
        return GcpBatchClients(
            batch=self.batch,
            secrets=self.secrets,
            named=self.named,
            batch_cas=self.cas,
            reservations=getattr(self, "reservations", None),
        )

    def spec(self, job_id: UUID | None = None, **kwargs: object) -> JobSpec:
        return JobSpec(
            job_id=job_id or uuid4(),
            harbor_job_config={
                "tasks": [{"path": str(bundle_path(self.bundle_root, DIGEST))}],
                "agents": [{"name": "oracle"}],
                "n_attempts": 2,
                "verifier": {"env": {"REWARDKIT_JUDGE": "codex"}},
            },
            environment="gcpbatch",
            environment_kwargs={"project_id": PROJECT, "region": REGION, **kwargs},
            extra_env={"REWARDKIT_JUDGE": "codex"},
            credential=CredentialMaterial(
                env={"OPENAI_API_KEY": "sk-byo"}, source=CredentialSource.BYO_API_KEY
            ),
            litellm_key=None,
        )

    async def ship_done(
        self,
        job_id: UUID,
        phase: BatchPhase,
        *,
        status: RunStatus = RunStatus.SUCCEEDED,
    ) -> PhaseDone:
        """Stage what the VM would: an output tree in CAS and a done.json."""
        tree = self.runner.job_dir(job_id).parent / f"vm-{phase.value}-{job_id}"
        out = tree / "jobs" / str(job_id)
        out.mkdir(parents=True)
        (out / "result.json").write_text(
            json.dumps({"id": str(job_id), "phase": phase})
        )
        (tree / "hmac.key").write_text("k")
        stored = await self.cas.put_dir_layered(tree)
        done = PhaseDone(
            job_id=job_id,
            phase=phase,
            status=status,
            harbor_exit_code=0 if status is RunStatus.SUCCEEDED else 1,
            output_digest=stored.digest,
            started_at=self.now,
            finished_at=self.now + timedelta(minutes=3),
            image_digests={"img:1": "sha256:img"},
        )
        await self.named.write(
            done_object(job_id, phase), done.model_dump_json().encode()
        )
        return done

    def job_name(self, job_id: UUID, phase: BatchPhase) -> str:
        return self.batch._name(batch_job_id(job_id, phase))


class RecoveryHarness:
    def __init__(
        self,
        tmp_path: Path,
        *,
        clock: Callable[[], datetime] = lambda: datetime(2026, 8, 28, tzinfo=UTC),
    ) -> None:
        self.stale = FakeBatch()
        self.fresh = FakeBatch()
        self.secrets = FakeSecrets()
        self.named = LocalNamedObjectStore(tmp_path / "named")
        self.stale_named = FailingNamedStore(self.named)
        self.cas = LocalFileStorage(tmp_path / "batch-cas")
        self.built = 0
        self.closed: list[str] = []
        self.delays: list[float] = []
        self.runner = GcpBatchRunner(
            tmp_path / "runs",
            settings=_settings(),
            task_cas=CasLocation(bucket="proj-cas", project=PROJECT),
            clients=self.clients,
            clock=clock,
            retry_sleep=self.sleep,
        )
        self.spec = Harness(tmp_path / "spec").spec()

    async def sleep(self, delay: float) -> None:
        self.delays.append(delay)

    async def clients(self) -> GcpBatchClients:
        self.built += 1
        batch = self.stale if self.built == 1 else self.fresh
        named = self.stale_named if self.built == 1 else self.named

        async def close() -> None:
            self.closed.append("stale" if batch is self.stale else "fresh")

        return GcpBatchClients(
            batch=batch,
            secrets=self.secrets,
            named=named,
            batch_cas=self.cas,
            close=close,
        )


def _typed(handle: RunHandle) -> GcpBatchHandle:
    assert handle.external_ref is not None
    return GcpBatchHandle.model_validate_json(handle.external_ref)


async def test_submit_stages_manifests_secret_and_a_private_agent_job(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec(machine_type="e2-standard-8")
    handle = await h.runner.submit(spec)

    assert handle.status is RunStatus.RUNNING
    typed = _typed(handle)
    assert typed.phase is BatchPhase.AGENT
    assert typed.machine_type == "e2-standard-8"
    assert handle.output_dir == h.runner.job_dir(spec.job_id) / "grader" / "jobs" / str(
        spec.job_id
    )

    [request] = h.batch.requests
    assert request.job_id == batch_job_id(spec.job_id, BatchPhase.AGENT)
    assert request.image == h.settings.runner_image
    assert request.labels == {
        MANAGED_LABEL: "true",
        JOB_LABEL: str(spec.job_id),
        PHASE_LABEL: "agent",
    }
    assert request.network == "global/networks/ge-batch-vpc"
    assert request.subnetwork == f"regions/{REGION}/subnetworks/ge-batch-subnet"
    assert request.machine_type == "e2-standard-8"
    assert request.max_run_seconds == h.settings.max_run_seconds
    assert request.args[:4] == ["--phase", "agent", "--job-id", str(spec.job_id)]
    # The only secret the VM receives is the role payload, by reference.
    assert request.secret_env == {
        SECRET_ENV_NAME: f"projects/{PROJECT}/secrets/ge-job-{spec.job_id}/versions/1"
    }
    assert "sk-byo" not in json.dumps(request.plain_env)
    assert "ref-1" not in json.dumps(
        [request.plain_env, request.secret_env, request.args]
    )

    secret_id = f"ge-job-{spec.job_id}"
    payload = SecretPayload.model_validate_json(h.secrets.payloads[secret_id])
    assert payload.credential is not None
    assert payload.credential.env == {"OPENAI_API_KEY": "sk-byo"}
    assert payload.credential.source is CredentialSource.BYO_API_KEY
    assert h.secrets.accessors[secret_id] == h.settings.runner_service_account

    agent = PhaseManifest.model_validate_json(
        await h.named.read(manifest_object(spec.job_id, BatchPhase.AGENT))
    )
    assert agent.harbor_job_config["tasks"] == [{"path": f"{TASK_PATH_SCHEME}{DIGEST}"}]
    assert agent.harbor_job_config["verifier"] == {
        "env": {"REWARDKIT_JUDGE": "codex"},
        "disable": True,
    }
    assert agent.task_archive_digests == [DIGEST]
    assert agent.n_concurrent_trials == 2
    assert agent.extra_env == {"REWARDKIT_JUDGE": "codex"}
    assert "sk-byo" not in agent.model_dump_json()

    grader = PhaseManifest.model_validate_json(
        await h.named.read(manifest_object(spec.job_id, BatchPhase.GRADER))
    )
    assert grader.harbor_job_config["verifier"] == {"env": {"REWARDKIT_JUDGE": "codex"}}
    assert grader.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
    ]
    assert "agents" not in grader.harbor_job_config
    assert grader.source_output_digest is None
    assert grader.model_route is None


async def test_submit_is_idempotent_on_the_batch_job_id(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    first = await h.runner.submit(spec)
    # Lose the local handle: a fresh worker retrying the same job.
    h.runner._handle_path(spec.job_id).unlink()
    second = await h.runner.submit(spec)
    assert len(h.batch.requests) == 1
    assert _typed(first).agent.job_name == _typed(second).agent.job_name
    # And with the handle present, submit is a pure re-read.
    third = await h.runner.submit(spec)
    assert len(h.batch.requests) == 1
    assert _typed(third).agent.job_name == _typed(first).agent.job_name


async def test_state_machine_agent_then_grader_then_materialised_terminal(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.runner.submit(spec)
    agent_name = h.job_name(spec.job_id, BatchPhase.AGENT)

    h.batch.set_state(agent_name, RUNNING)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).agent.running_at is not None

    h.batch.set_state(agent_name, SUCCEEDED)
    agent_done = await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER
    assert typed.agent.output_digest == agent_done.output_digest
    assert typed.agent.image_digests == {"img:1": "sha256:img"}
    assert typed.grader is not None
    assert len(h.batch.requests) == 2
    assert h.batch.requests[1].job_id == batch_job_id(spec.job_id, BatchPhase.GRADER)
    assert h.batch.requests[1].secret_env[SECRET_ENV_NAME].endswith("/versions/latest")
    grader_manifest = PhaseManifest.model_validate_json(
        await h.named.read(manifest_object(spec.job_id, BatchPhase.GRADER))
    )
    assert grader_manifest.source_output_digest == agent_done.output_digest

    grader_name = h.job_name(spec.job_id, BatchPhase.GRADER)
    h.batch.set_state(grader_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.SUCCEEDED
    assert handle.finished_at is not None
    typed = _typed(handle)
    assert typed.materialised and typed.secret_deleted
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]
    assert handle.output_dir is not None
    result = json.loads((handle.output_dir / "result.json").read_text())
    assert result["phase"] == "grader"
    agent_tree = h.runner.job_dir(spec.job_id) / "agent" / "jobs" / str(spec.job_id)
    assert json.loads((agent_tree / "result.json").read_text())["phase"] == "agent"
    assert await h.runner.collect(handle) == result
    phases = json.loads(
        (h.runner.job_dir(spec.job_id) / "batch-phases.json").read_text()
    )
    assert set(phases["phases"]) == {"agent", "grader"}
    assert phases["phases"]["agent"]["running_at"] is not None
    # Batch jobs are kept for evidence; nothing was deleted on the happy path.
    assert h.batch.deleted == []


async def test_a_restarted_worker_resumes_from_the_persisted_handle(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.runner.submit(spec)
    # Only the database column survives the restart.
    rebuilt = RunHandle(job_id=spec.job_id, external_ref=handle.external_ref)
    h.runner._handle_path(spec.job_id).unlink()
    current = await h.runner.status(rebuilt)
    assert current.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 1


async def test_batch_failure_and_missing_done_are_failed_with_reasons(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.runner.submit(spec)
    name = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(name, FAILED)
    current = await h.runner.status(handle)
    assert current.status is RunStatus.FAILED
    assert current.error is not None and "batch agent job failed" in current.error
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]

    h2 = Harness(tmp_path / "two")
    spec2 = h2.spec()
    handle2 = await h2.runner.submit(spec2)
    h2.batch.set_state(h2.job_name(spec2.job_id, BatchPhase.AGENT), SUCCEEDED)
    current2 = await h2.runner.status(handle2)
    assert current2.status is RunStatus.FAILED
    assert current2.error is not None and "wrote no done.json" in current2.error


async def test_harbor_failure_inside_the_vm_is_failed_and_still_materialised(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.runner.submit(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT, status=RunStatus.FAILED)
    current = await h.runner.status(handle)
    assert current.status is RunStatus.FAILED
    assert len(h.batch.requests) == 1  # no grader for a failed agent phase
    agent_tree = h.runner.job_dir(spec.job_id) / "agent" / "jobs" / str(spec.job_id)
    assert (agent_tree / "result.json").is_file()


async def test_cancel_confirms_only_when_batch_reports_cancelled(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.runner.submit(spec)
    name = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(name, RUNNING)
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.ACTIVE

    # First attempt: Batch acknowledges but has not converged.
    original_cancel = h.batch.cancel_job

    async def slow_cancel(job_name: str) -> None:
        h.batch.cancelled.append(job_name)
        h.batch.set_state(job_name, CANCELLATION_IN_PROGRESS)

    h.batch.cancel_job = slow_cancel  # type: ignore[method-assign]
    pending = await h.runner.cancel(handle)
    assert pending.status is RunStatus.RUNNING
    assert h.batch.cancelled == [name]
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.ACTIVE

    # Second attempt: converged. No second cancel call is issued.
    h.batch.cancel_job = original_cancel  # type: ignore[method-assign]
    h.batch.set_state(name, CANCELLED)
    done = await h.runner.cancel(handle)
    assert done.status is RunStatus.CANCELLED
    assert h.batch.cancelled == [name]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.INACTIVE


async def test_runtime_state_is_unknown_when_the_api_cannot_be_reached(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    await h.runner.submit(spec)
    h.batch.fail_get = True
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.UNKNOWN


async def test_preflight_names_missing_kwargs_and_credentials() -> None:
    reasons = preflight_reasons(
        GcpBatchSettings(), task_cas=None, environment_kwargs={}
    )
    assert "GE_GCPBATCH__WORKER_CREDENTIAL_REF is unset" in reasons
    assert "GE_GCPBATCH__PROJECT is unset" in reasons
    assert "sandbox kwargs lack project_id" in reasons
    assert "sandbox kwargs lack region" in reasons
    assert any("not GCS" in r for r in reasons)
    assert (
        preflight_reasons(
            _settings(),
            task_cas=CasLocation(bucket="b", project=PROJECT),
            environment_kwargs={"project_id": PROJECT, "region": REGION},
        )
        == []
    )
    mismatch = preflight_reasons(
        _settings(),
        task_cas=CasLocation(bucket="b", project=PROJECT),
        environment_kwargs={"project_id": "other", "region": REGION},
    )
    assert mismatch == ["project_id 'other' is not the declared estate 'proj'"]


async def test_submit_refuses_unconfigured_estate_and_non_bundle_tasks(
    tmp_path: Path,
) -> None:
    bare = Harness(tmp_path / "bare", settings=GcpBatchSettings())
    with pytest.raises(GcpBatchRefused) as refused:
        await bare.runner.submit(bare.spec())
    assert "GE_GCPBATCH__PROJECT is unset" in str(refused.value)
    assert bare.batch.requests == [] and bare.secrets.payloads == {}

    h = Harness(tmp_path / "paths")
    spec = h.spec()
    spec.harbor_job_config["tasks"] = [{"path": "/srv/corpus/some-task"}]
    with pytest.raises(GcpBatchRefused, match="digest-materialised bundle"):
        await h.runner.submit(spec)
    assert h.secrets.payloads == {}


async def test_reconcile_deletes_only_what_no_live_job_explains(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    live = h.spec()
    await h.runner.submit(live)
    live_name = h.job_name(live.job_id, BatchPhase.AGENT)

    orphan = h.spec()
    await h.runner.submit(orphan)
    orphan_name = h.job_name(orphan.job_id, BatchPhase.AGENT)
    old = h.now - timedelta(days=2)
    h.batch.set_state(orphan_name, SUCCEEDED, at=old)

    # Live on the estate but terminal in this database: the lease was lost.
    ghost = h.spec()
    await h.runner.submit(ghost)
    ghost_name = h.job_name(ghost.job_id, BatchPhase.AGENT)
    h.batch.set_state(ghost_name, RUNNING)

    # Another deployment's job (no row here): reported, never touched.
    foreign = h.spec()
    await h.runner.submit(foreign)
    foreign_name = h.job_name(foreign.job_id, BatchPhase.AGENT)
    h.batch.set_state(foreign_name, RUNNING)

    report = await h.runner.reconcile(
        active_job_ids=[live.job_id],
        known_job_ids=[live.job_id, orphan.job_id, ghost.job_id],
    )
    assert report.deleted_jobs == [orphan_name]
    assert live_name in report.kept_jobs
    assert ghost_name in h.batch.cancelled
    assert report.foreign_jobs == [foreign_name]
    assert foreign_name not in h.batch.cancelled
    assert sorted(report.deleted_secrets) == sorted(
        [f"ge-job-{orphan.job_id}", f"ge-job-{ghost.job_id}"]
    )
    assert f"ge-job-{live.job_id}" in h.secrets.payloads
    assert f"ge-job-{foreign.job_id}" in h.secrets.payloads


def test_google_batch_job_mounts_socket_and_work_at_identical_paths() -> None:
    from ge_core.gcp_batch.client import WORK_DIR, GoogleBatchClient

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    request = BatchJobRequest(
        job_id="ge-x-agent",
        image="host/ge/runner@sha256:" + "a" * 64,
        args=["--phase", "agent"],
        secret_env={},
        plain_env={},
        boot_image="projects/proj/global/images/family/f",
        boot_disk_gb=100,
        provisioning_model="STANDARD",
        service_account="sa@p.iam.gserviceaccount.com",
        machine_type="e2-standard-4",
        max_run_seconds=60,
        labels={},
        network="n",
        subnetwork="s",
    )
    job = client._build(request)
    container = job.task_groups[0].task_spec.runnables[0].container
    assert list(container.volumes) == [
        "/var/run/docker.sock:/var/run/docker.sock",
        f"{WORK_DIR}:{WORK_DIR}",
    ]
    interface = job.allocation_policy.network.network_interfaces[0]
    assert interface.no_external_ip_address is True
    assert job.allocation_policy.service_account.email == request.service_account
    policy = job.allocation_policy.instances[0].policy
    assert policy.machine_type == request.machine_type
    assert policy.boot_disk.image == request.boot_image
    assert job.task_groups[0].task_spec.max_retry_count == 0
    assert list(job.task_groups[0].task_spec.lifecycle_policies) == []

    from ge_core.gcp_batch.client import PREEMPTION_EXIT_CODE, SPOT_PREEMPTION_RETRIES

    spot = client._build(replace(request, provisioning_model="SPOT"))
    task = spot.task_groups[0].task_spec
    assert task.max_retry_count == SPOT_PREEMPTION_RETRIES
    [policy_rule] = task.lifecycle_policies
    assert list(policy_rule.action_condition.exit_codes) == [PREEMPTION_EXIT_CODE]


async def test_dataset_selects_its_baked_boot_image_for_both_phases(
    tmp_path: Path,
) -> None:
    baked = "projects/proj/global/images/family/ge-batch-apex-agents"
    h = Harness(
        tmp_path,
        settings=_settings(dataset_boot_images={"apex-agents": baked}),
    )
    spec = h.spec(dataset="apex-agents", provisioning_model="SPOT")
    handle = await h.runner.submit(spec)
    assert h.batch.requests[0].boot_image == baked
    assert h.batch.requests[0].provisioning_model == "SPOT"
    assert _typed(handle).boot_image == baked

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    await h.runner.status(handle)
    assert h.batch.requests[1].boot_image == baked
    assert h.batch.requests[1].provisioning_model == "SPOT"

    other = await h.runner.submit(h.spec(dataset="unbaked"))
    assert h.batch.requests[2].boot_image == h.settings.boot_image
    assert h.batch.requests[2].provisioning_model == "STANDARD"
    assert _typed(other).provisioning_model == "STANDARD"


async def test_a_stalled_placement_is_recreated_on_the_fallback_machine_type(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.runner.submit(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(first, "SCHEDULED", at=h.now)

    # Under the timeout (measured from SCHEDULED, not QUEUED): nothing moves.
    h.now += timedelta(seconds=300)
    handle = await h.runner.status(handle)
    assert len(h.batch.requests) == 1 and h.batch.cancelled == []

    # Past it: cancellation is requested, durable intent recorded, no replacement
    # until Batch confirms the original is CANCELLED.
    h.now += timedelta(seconds=400)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert h.batch.cancelled == [first]
    assert len(h.batch.requests) == 1
    assert _typed(handle).fallback_pending is True
    handle = await h.runner.status(handle)
    assert len(h.batch.requests) == 1

    h.batch.set_state(first, CANCELLED)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 2
    assert h.batch.requests[1].job_id == batch_job_id(spec.job_id, BatchPhase.AGENT, 1)
    assert h.batch.requests[1].machine_type == "n2-standard-4"
    typed = _typed(handle)
    assert typed.agent.machine_type == "n2-standard-4" and typed.placement_attempts == 1
    assert typed.machine_type == h.settings.machine_type  # the request's preference
    assert typed.fallback_pending is False
    assert typed.agent.job_name.endswith("-agent-r1")

    # A second stall does not loop: one fallback per job.
    h.batch.set_state(typed.agent.job_name, "SCHEDULED", at=h.now)
    h.now += timedelta(seconds=1200)
    await h.runner.status(handle)
    assert len(h.batch.requests) == 2


async def test_a_pre_upgrade_handle_with_instance_template_still_polls(
    tmp_path: Path,
) -> None:
    """Exact schema-version-1 handle written before inline policies (PR 129)."""
    h = Harness(tmp_path)
    spec = h.spec()
    live = await h.runner.submit(spec)
    old = json.loads(live.external_ref or "{}")
    for key in (
        "boot_image",
        "provisioning_model",
        "placement_attempts",
        "fallback_pending",
    ):
        old.pop(key, None)
    old["instance_template"] = (
        "projects/proj/global/instanceTemplates/ge-batch-runner-x"
    )
    stale = live.model_copy(update={"external_ref": json.dumps(old)})

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    advanced = await h.runner.status(stale)
    assert advanced.status is RunStatus.RUNNING
    assert _typed(advanced).phase is BatchPhase.GRADER
    # The grader phase boots the configured image when the old handle has none.
    assert h.batch.requests[1].boot_image == h.settings.boot_image


def test_an_older_worker_reads_a_handle_with_newer_fields() -> None:
    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord

    newer = GcpBatchHandle(
        job_id=uuid4(),
        project="p",
        region="r",
        bucket="b",
        agent=PhaseRecord(job_name="projects/p/locations/r/jobs/x"),
    ).model_dump()
    newer["future_field"] = {"added": "later"}
    handle = GcpBatchHandle.model_validate(newer)
    assert handle.project == "p" and not hasattr(handle, "future_field")


async def test_a_failed_fallback_cancel_is_retried_on_a_later_poll(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    h.batch.async_cancel = True
    h.batch.cancel_failures = 1
    spec = h.spec()
    handle = await h.runner.submit(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(first, "SCHEDULED", at=h.now)
    h.now += timedelta(seconds=700)

    with pytest.raises(RuntimeError):
        await h.runner.status(handle)
    # Intent was written before the cancel call failed.
    assert _typed(h.runner.read_handle(spec.job_id)).fallback_pending is True
    assert h.batch.cancelled == []

    handle = await h.runner.status(h.runner.read_handle(spec.job_id))
    assert h.batch.cancelled == [first]
    assert len(h.batch.requests) == 1
    handle = await h.runner.status(handle)
    assert h.batch.cancelled == [first]  # in progress: not requested again

    h.batch.set_state(first, CANCELLED)
    await h.runner.status(handle)
    assert len(h.batch.requests) == 2


@pytest.mark.parametrize(
    "transport_error",
    [
        OSError(errno.EADDRNOTAVAIL, "Can't assign requested address"),
        ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
        UnavailableChannelError("channel unavailable"),
    ],
)
async def test_status_rebuilds_the_client_bundle_after_a_network_change(
    tmp_path: Path, transport_error: Exception
) -> None:
    h = RecoveryHarness(tmp_path)
    handle = await h.runner.submit(h.spec)
    h.fresh.jobs.update(h.stale.jobs)
    h.stale.fail_get_error = transport_error

    current = await h.runner.status(handle)

    assert current.status is RunStatus.RUNNING
    assert h.built == 2
    assert h.closed == ["stale"]


async def test_status_rebuilds_all_clients_when_object_storage_loses_the_network(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    handle = await h.runner.submit(h.spec)
    job_name = h.stale._name(batch_job_id(h.spec.job_id, BatchPhase.AGENT))
    h.stale.set_state(job_name, SUCCEEDED)
    h.fresh.jobs.update(h.stale.jobs)
    h.stale_named.read_error = OSError(
        errno.EADDRNOTAVAIL, "Can't assign requested address"
    )

    current = await h.runner.status(handle)

    assert current.status is RunStatus.FAILED
    assert h.built == 2
    assert h.closed == ["stale"]


async def test_reconcile_rebuilds_the_client_bundle_after_a_network_change(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    h.stale.list_jobs_error = ConnectionError(
        "HTTPSConnectionPool: [Errno 49] Can't assign requested address"
    )

    report = await h.runner.reconcile([], [])

    assert report == ReconcileReport()
    assert h.built == 2
    assert h.closed == ["stale"]


async def test_status_retries_a_network_change_only_once(tmp_path: Path) -> None:
    h = RecoveryHarness(tmp_path)
    handle = await h.runner.submit(h.spec)
    h.fresh.jobs.update(h.stale.jobs)
    error = OSError(errno.EADDRNOTAVAIL, "Can't assign requested address")
    h.stale.fail_get_error = error
    h.fresh.fail_get_error = error

    with pytest.raises(OSError, match="assign requested address") as caught:
        await h.runner.status(handle)

    assert h.built == 2
    assert h.closed == ["stale", "fresh"]
    assert caught.value.__cause__ is error
    assert len(h.delays) == 1
    assert 0.2 <= h.delays[0] <= 0.3


async def test_simultaneous_failures_create_one_replacement_bundle(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    h.stale = SimultaneousFailureBatch()
    handle = await h.runner.submit(h.spec)
    h.fresh.jobs.update(h.stale.jobs)
    h.stale.fail_together = True

    first, second = await asyncio.gather(
        h.runner.status(handle), h.runner.status(handle)
    )

    assert first.status is RunStatus.RUNNING
    assert second.status is RunStatus.RUNNING
    assert h.built == 2
    assert h.closed == ["stale"]


async def test_client_acquisition_waits_for_a_concurrent_discard(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    stale = await h.runner._c()
    await h.runner._clients_lock.acquire()
    discard = asyncio.create_task(h.runner._discard_clients(stale))
    await asyncio.sleep(0)
    acquisition = asyncio.create_task(h.runner._c())
    await asyncio.sleep(0)

    assert not acquisition.done()
    h.runner._clients_lock.release()
    await discard
    acquired = await acquisition

    assert acquired is not stale
    assert h.built == 2
    assert h.closed == ["stale"]


async def test_status_does_not_rebuild_clients_for_an_unrelated_failure(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    handle = await h.runner.submit(h.spec)
    h.stale.fail_get_error = RuntimeError("permission denied")

    with pytest.raises(RuntimeError, match="permission denied"):
        await h.runner.status(handle)

    assert h.built == 1
    assert h.closed == []


async def test_close_disposes_the_current_client_bundle_exactly_once(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    await h.runner.ensure_ready()

    await h.runner.close()
    await h.runner.close()

    assert h.built == 1
    assert h.closed == ["stale"]
    with pytest.raises(RuntimeError, match="runner is closed"):
        await h.runner.ensure_ready()


async def test_factory_bundle_close_invokes_all_five_gcp_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ge_core.adapters import factory as factory_module
    from ge_core.gcp_batch import client as client_module
    from ge_core.gcp_batch import objects as objects_module

    closed: list[str] = []

    class Closable:
        def __init__(self, name: str) -> None:
            self.name = name

        async def close(self) -> None:
            closed.append(self.name)

    class Secrets:
        async def get(self, ref: str) -> str:
            return json.dumps({"client_email": "worker@proj.iam.gserviceaccount.com"})

    monkeypatch.setattr(
        factory_module.service_account.Credentials,
        "from_service_account_info",
        lambda *_args, **_kwargs: object(),
    )
    monkeypatch.setattr(factory_module.storage, "Client", lambda **_kwargs: object())
    monkeypatch.setattr(
        client_module, "GoogleBatchClient", lambda **_kwargs: Closable("batch")
    )
    monkeypatch.setattr(
        client_module, "GoogleSecretClient", lambda **_kwargs: Closable("secrets")
    )
    monkeypatch.setattr(
        client_module,
        "GoogleReservationClient",
        lambda **_kwargs: Closable("reservations"),
    )
    monkeypatch.setattr(
        objects_module,
        "GcsNamedObjectStore",
        lambda *_args, **_kwargs: Closable("named"),
    )
    monkeypatch.setattr(
        factory_module, "GcsStorage", lambda *_args, **_kwargs: Closable("cas")
    )
    settings = Settings(
        data_dir=tmp_path,
        storage=StorageSettings(
            backend=StorageBackend.GCS,
            bucket="task-cas",
            project=PROJECT,
            signing_service_account="signer@proj.iam.gserviceaccount.com",
        ),
        gcpbatch=_settings(reserve_first=True, zones=["us-east1-b"]),
    )
    runner = build_gcp_batch_runner(settings, Secrets())  # type: ignore[arg-type]
    assert runner is not None

    await runner.ensure_ready()
    await runner.close()

    assert sorted(closed) == ["batch", "cas", "named", "reservations", "secrets"]


async def test_google_secret_ensure_reuses_only_an_exact_existing_payload() -> None:
    payload = b'{"credential":"opaque"}'

    class RawSecrets:
        def __init__(self) -> None:
            members = [
                "serviceAccount:runner@proj.iam.gserviceaccount.com",
                "serviceAccount:worker@proj.iam.gserviceaccount.com",
            ]
            self.policy = SimpleNamespace(
                bindings=[
                    SimpleNamespace(
                        role="roles/secretmanager.secretAccessor", members=members
                    )
                ]
            )
            self.version_adds = 0

        def create_secret(self, **_kwargs: object) -> None:
            return None

        def get_iam_policy(self, **_kwargs: object) -> SimpleNamespace:
            return self.policy

        def access_secret_version(self, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(
                name="projects/proj/secrets/ge-job-1/versions/7",
                payload=SimpleNamespace(data=payload),
            )

        def add_secret_version(self, **_kwargs: object) -> None:
            self.version_adds += 1
            raise AssertionError("an exact existing payload must be reused")

    raw = RawSecrets()
    client = GoogleSecretClient.__new__(GoogleSecretClient)
    client._project = PROJECT
    client._worker_email = "worker@proj.iam.gserviceaccount.com"
    client._client = raw

    version = await client.ensure_secret(
        "ge-job-1",
        payload,
        accessor="runner@proj.iam.gserviceaccount.com",
        labels={MANAGED_LABEL: "true"},
    )

    assert version.endswith("/versions/7")
    assert raw.version_adds == 0


async def test_status_discards_clients_but_does_not_repeat_a_cancel_action(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
    h = RecoveryHarness(tmp_path, clock=lambda: now + timedelta(seconds=700))
    handle = await h.runner.submit(h.spec)
    job_name = batch_job_id(h.spec.job_id, BatchPhase.AGENT)
    h.stale.set_state(h.stale._name(job_name), SCHEDULED, at=now)
    h.stale.cancel_error = OSError(
        errno.EADDRNOTAVAIL, "Can't assign requested address"
    )

    with pytest.raises(OSError, match="assign requested address"):
        await h.runner.status(handle)

    assert h.stale.cancel_attempts == 1
    assert h.fresh.cancel_attempts == 0
    assert h.built == 1
    assert h.closed == ["stale"]
    await h.runner.ensure_ready()
    assert h.built == 2


async def test_durable_submit_retry_reuses_an_ambiguously_created_secret_version(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    h.secrets.fail_after_version = True

    with pytest.raises(OSError, match="assign requested address"):
        await h.runner.submit(h.spec)

    handle = await h.runner.submit(h.spec)

    assert handle.status is RunStatus.RUNNING
    assert h.secrets.ensure_calls == 2
    assert h.secrets.version_adds == 1
    assert h.built == 2
    assert h.closed == ["stale"]


async def test_a_capacity_exhausted_event_triggers_fallback_before_the_timeout(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.runner.submit(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(first, "SCHEDULED", at=h.now)
    h.batch.set_state(
        first,
        "SCHEDULED",
        at=h.now,
        description=(
            "VM in Managed Instance Group meets error: Batch Error: code - "
            "CODE_GCE_ZONE_RESOURCE_POOL_EXHAUSTED, description - error count is 1"
        ),
    )
    h.now += timedelta(seconds=60)  # well under placement_timeout_seconds
    handle = await h.runner.status(handle)
    assert h.batch.cancelled == [first]
    assert _typed(handle).fallback_pending is True


def _reserving(tmp_path: Path, available: set[tuple[str, str]]) -> Harness:
    h = Harness(
        tmp_path,
        settings=_settings(
            reserve_first=True,
            zones=["us-east1-b", "us-east1-c"],
            fallback_machine_type="c2d-standard-4",
        ),
    )
    h.reservations = FakeReservations(available)  # type: ignore[attr-defined]
    return h


async def test_reserve_first_holds_capacity_before_the_batch_job(
    tmp_path: Path,
) -> None:
    # e2 (the default) is exhausted everywhere; c2d exists in the second zone.
    h = _reserving(tmp_path, {("us-east1-c", "c2d-standard-4")})
    spec = h.spec()
    handle = await h.runner.submit(spec)

    [request] = h.batch.requests
    assert request.machine_type == "c2d-standard-4" and request.zone == "us-east1-c"
    typed = _typed(handle)
    assert (
        typed.agent.reservation == f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    )
    assert typed.agent.zone == "us-east1-c"
    assert list(h.reservations.held) == [typed.agent.reservation]  # type: ignore[attr-defined]

    # Agent done: its reservation is released before the grader reserves its own.
    h.batch.set_state(
        request.job_id and h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED
    )
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert h.reservations.released == [
        f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    ]  # type: ignore[attr-defined]
    assert typed.agent.reservation is None
    assert typed.grader is not None and typed.grader.reservation is not None
    assert h.batch.requests[1].zone == "us-east1-c"

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.SUCCEEDED
    assert h.reservations.held == {}  # type: ignore[attr-defined]


async def test_no_capacity_anywhere_queues_unpinned_on_batch(tmp_path: Path) -> None:
    h = _reserving(tmp_path, set())
    spec = h.spec()
    await h.runner.submit(spec)
    [request] = h.batch.requests
    assert request.zone is None and request.machine_type == h.settings.machine_type
    assert h.reservations.held == {}  # type: ignore[attr-defined]


async def test_reconcile_releases_reservations_of_terminal_jobs(tmp_path: Path) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    live = h.spec()
    await h.runner.submit(live)
    gone = h.spec()
    await h.runner.submit(gone)
    report = await h.runner.reconcile(
        active_job_ids=[live.job_id], known_job_ids=[live.job_id, gone.job_id]
    )
    assert report.released_reservations == [
        f"{batch_job_id(gone.job_id, BatchPhase.AGENT)}-res"
    ]
    assert list(h.reservations.held) == [  # type: ignore[attr-defined]
        f"{batch_job_id(live.job_id, BatchPhase.AGENT)}-res"
    ]


async def test_a_reservation_left_by_a_crash_is_adopted_not_duplicated(
    tmp_path: Path,
) -> None:
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "c2d-standard-4")}
    )
    spec = h.spec()
    name = f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    # A previous attempt reserved the fallback in the second zone, then died.
    h.reservations.held[name] = ("us-east1-c", "c2d-standard-4")  # type: ignore[attr-defined]

    handle = await h.runner.submit(spec)
    [request] = h.batch.requests
    assert request.machine_type == "c2d-standard-4" and request.zone == "us-east1-c"
    assert list(h.reservations.held) == [name]  # type: ignore[attr-defined]
    typed = _typed(handle)
    assert typed.agent.machine_type == "c2d-standard-4"
    assert typed.machine_type == h.settings.machine_type


async def test_spot_phases_do_not_hold_on_demand_reservations(tmp_path: Path) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    await h.runner.submit(h.spec(provisioning_model="SPOT"))
    [request] = h.batch.requests
    assert request.provisioning_model == "SPOT" and request.zone is None
    assert h.reservations.held == {}  # type: ignore[attr-defined]


async def test_provider_metadata_reports_the_machine_type_each_phase_ran_on(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-c", "c2d-standard-4")})
    spec = h.spec()
    handle = await h.runner.submit(spec)
    phases = json.loads(
        (h.runner.job_dir(spec.job_id) / "batch-phases.json").read_text()
    )
    assert phases["phases"]["agent"]["machine_type"] == "c2d-standard-4"
    assert phases["machine_type"] == h.settings.machine_type  # what was asked for
    assert _typed(handle).machine_type == h.settings.machine_type


async def test_the_grader_retries_the_preferred_machine_type_after_an_agent_fallback(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "c2d-standard-4")})
    spec = h.spec()
    handle = await h.runner.submit(spec)
    assert h.batch.requests[0].machine_type == "c2d-standard-4"

    # Capacity for the preferred type appears before the grader phase.
    h.reservations.available = {("us-east1-b", "e2-standard-4")}  # type: ignore[attr-defined]
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    assert h.batch.requests[1].machine_type == "e2-standard-4"
    typed = _typed(handle)
    assert typed.agent.machine_type == "c2d-standard-4"
    assert typed.grader is not None and typed.grader.machine_type == "e2-standard-4"


def test_an_older_phase_record_schema_ignores_newer_fields() -> None:
    from ge_core.gcp_batch.handle import PhaseRecord

    record = PhaseRecord.model_validate(
        {"job_name": "projects/p/locations/r/jobs/x", "future_phase_field": 1}
    )
    assert record.job_name.endswith("/x") and not hasattr(record, "future_phase_field")


async def test_a_grader_can_fall_back_even_after_the_agent_did(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.runner.submit(spec)
    agent0 = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(agent0, "SCHEDULED", at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)  # agent fallback requested
    h.batch.set_state(agent0, CANCELLED)
    handle = await h.runner.status(handle)  # agent recreated as -r1
    assert _typed(handle).placement_attempts == 1

    agent1 = _typed(handle).agent.job_name
    h.batch.set_state(agent1, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)  # grader created, attempts reset
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER and typed.placement_attempts == 0

    grader0 = typed.grader.job_name  # type: ignore[union-attr]
    h.batch.set_state(grader0, "SCHEDULED", at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    assert grader0 in h.batch.cancelled  # the grader's own fallback fires
    h.batch.set_state(grader0, CANCELLED)
    handle = await h.runner.status(handle)
    assert _typed(handle).grader.job_name.endswith("-grader-r1")  # type: ignore[union-attr]
