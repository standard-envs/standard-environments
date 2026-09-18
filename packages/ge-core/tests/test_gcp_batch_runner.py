"""`GcpBatchRunner` against in-memory Batch and Secret Manager fakes.

No cloud credentials: the fakes record every request so the tests can assert
on the exact job spec the estate would receive.
"""

from __future__ import annotations

import asyncio
import errno
import json
from collections.abc import Callable, Sequence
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
    BUILT_AT_LABEL,
    MANIFEST_SCHEMA_LABEL,
    SECRET_ENV_NAME,
    SOURCE_BRANCH_LABEL,
    SOURCE_COMMIT_LABEL,
    SOURCE_PATH_PLACEHOLDER,
    TASK_PATH_SCHEME,
    BatchPhase,
    CasLocation,
    PhaseDone,
    PhaseManifest,
    SecretPayload,
    done_object,
    manifest_object,
    manifest_schema_hash,
)
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.gcp_batch.placement import (
    BOOT_DISK_METRIC,
    GLOBAL_CPUS_METRIC,
    INSTANCES_METRIC,
    PREEMPTIBLE_METRIC,
    QUOTA_METRIC_BY_FAMILY,
)
from ge_core.models.credential import CredentialMaterial
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import (
    JobSpec,
    RunHandle,
    RunStatus,
    RuntimeState,
    SettledPlacement,
)
from ge_core.runner_contract import HARBOR_COMMIT_LABEL, contract_digest

PROJECT = "proj"
REGION = "us-east1"
DIGEST = "sha256:" + "a" * 64

#: 426: fake images carry the two ingredient labels the Dockerfile bakes; a
#: distinct Harbor commit per fixture gives each image its own contract.
IMAGE_PIN, WORKER_PIN, SAME_PIN, EAST_PIN = "1" * 40, "2" * 40, "3" * 40, "4" * 40


def _image_labels(harbor_commit: str) -> dict[str, str]:
    return {
        MANIFEST_SCHEMA_LABEL: manifest_schema_hash(),
        HARBOR_COMMIT_LABEL: harbor_commit,
    }


def _contract_for(harbor_commit: str) -> str:
    return contract_digest(
        manifest_schema=manifest_schema_hash(), harbor_commit=harbor_commit
    )


class FakeBatch:
    def __init__(self, reservations: FakeReservations | None = None) -> None:
        self.requests: list[BatchJobRequest] = []
        self.requests_by_name: dict[str, BatchJobRequest] = {}
        self.jobs: dict[str, BatchJobView] = {}
        self.cancelled: list[str] = []
        self.deleted: list[str] = []
        self.fail_get = False
        self.fail_get_error: Exception | None = None
        self.list_jobs_error: Exception | None = None
        self.cancel_error: Exception | None = None
        self.cancel_attempts = 0
        self.reservations = reservations
        #: Opt in: a new job is RUNNING only when bound to a held reservation in
        #: its zone, else SCHEDULED. Off, jobs start QUEUED and tests set states.
        self.simulate_placement = False

    def _name(self, job_id: str, region: str = REGION) -> str:
        return f"projects/{PROJECT}/locations/{region}/jobs/{job_id}"

    def _bound(self, request: BatchJobRequest) -> bool:
        """Does `request` name a reservation the fake holds in the request's zone?"""
        if self.reservations is None or not request.reservation or not request.zone:
            return False
        hold = self.reservations.held.get(request.reservation)
        return hold is not None and hold[0] == request.zone

    #: Number of leading create_job calls that raise (transient API failure).
    create_failures: int = 0

    async def create_job(self, request: BatchJobRequest) -> BatchJobView:
        name = self._name(request.job_id, request.region)
        if name in self.jobs:
            raise BatchJobExists(name)
        if self.create_failures > 0:
            self.create_failures -= 1
            raise RuntimeError("batch create: 503")
        self.requests.append(request)
        self.requests_by_name[name] = request
        view = BatchJobView(
            name=name,
            uid=f"uid-{len(self.jobs)}",
            state=QUEUED,
            labels=dict(request.labels),
            create_time=datetime(2026, 8, 28, 12, 0, tzinfo=UTC),
            region=request.region,
        )
        self.jobs[name] = view
        if self.simulate_placement:
            self.set_state(name, RUNNING if self._bound(request) else "SCHEDULED")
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

    async def list_jobs(
        self, label_filter: str, *, regions: Sequence[str]
    ) -> list[BatchJobView]:
        if self.list_jobs_error is not None:
            raise self.list_jobs_error
        self.listed_regions = list(regions)
        return [v for v in self.jobs.values() if v.region in regions]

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
        self.jobs[name] = replace(view, state=state, events=events)
        request = self.requests_by_name.get(name)
        if request is not None and self._bound(request) and self.reservations:
            # A bound VM consumes the hold exactly while the job is RUNNING.
            assert request.reservation is not None
            self.reservations.consumed[request.reservation] = int(state == RUNNING)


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
        #: In-use VM count per held reservation name (what `in_use_count` reads).
        self.consumed: dict[str, int] = {}
        self.released: list[str] = []
        #: Every insert asked for, in order: (name, zone, machine_type).
        self.attempts: list[tuple[str, str, str]] = []
        #: Leading inserts that raise a transport error.
        self.failures = 0
        #: (zone, machine_type) pairs Compute rejects as not offered there.
        self.not_offered: set[tuple[str, str]] = set()
        #: Called once per insert: a test's stand-in for the ~15 s a probe costs.
        self.tick: Callable[[], None] | None = None
        self.in_use_calls = 0
        #: fpFEU: a `find()` recovery can report Compute's real creation time.
        self.created_at: dict[str, datetime] = {}

    async def find(self, name: str) -> ReservationHold | None:
        if name not in self.held:
            return None
        zone, machine_type = self.held[name]
        return ReservationHold(
            name=name,
            zone=zone,
            machine_type=machine_type,
            created_at=self.created_at.get(name),
        )

    async def reserve(
        self, name: str, *, zone: str, machine_type: str
    ) -> ReservationHold | None:
        if name in self.held:  # AlreadyExists: adopt, whatever was asked for
            return await self.find(name)
        self.attempts.append((name, zone, machine_type))
        if self.tick is not None:
            self.tick()
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("compute reservations.insert: 503")
        if (zone, machine_type) in self.not_offered:
            raise RuntimeError(
                "Invalid value for field 'resource.specificReservation."
                f"instanceProperties.machineType': '{machine_type}'. "
                f"Machine type not found in zone {zone}"
            )
        if (zone, machine_type) not in self.available:
            return None
        self.held[name] = (zone, machine_type)
        return ReservationHold(name=name, zone=zone, machine_type=machine_type)

    async def release(self, name: str, *, zone: str) -> None:
        self.held.pop(name, None)
        self.consumed.pop(name, None)
        self.released.append(name)

    async def in_use_count(self, name: str, *, zone: str) -> int:
        self.in_use_calls += 1
        hold = self.held.get(name)
        if hold is None or hold[0] != zone:
            return 0
        return self.consumed.get(name, 0)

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


class FakeCapacity:
    """Everything offered with ample quota unless a test says otherwise."""

    def __init__(self) -> None:
        self.quota: dict[tuple[str, str], tuple[float, float]] = {}
        self.not_offered: set[tuple[str, str]] = set()
        #: Regions whose quota read raises instead of answering.
        self.raises: dict[str, Exception] = {}
        self.project: dict[str, tuple[float, float]] = {}

    async def region_quotas(self, region: str) -> dict[str, tuple[float, float]]:
        if region in self.raises:
            raise self.raises[region]
        metrics = set(QUOTA_METRIC_BY_FAMILY.values()) | {
            INSTANCES_METRIC,
            PREEMPTIBLE_METRIC,
            BOOT_DISK_METRIC,
        }
        metrics |= {m for r, m in self.quota if r == region}
        return {m: self.quota.get((region, m), (1000.0, 0.0)) for m in metrics}

    async def region_quota(
        self, region: str, metric: str
    ) -> tuple[float, float] | None:
        return (await self.region_quotas(region)).get(metric)

    async def machine_type_offered(self, zone: str, machine_type: str) -> bool:
        return (zone, machine_type) not in self.not_offered

    async def project_quotas(self) -> dict[str, tuple[float, float]]:
        return dict(self.project)


def _as_settled(answer: int | SettledPlacement) -> SettledPlacement:
    return answer if isinstance(answer, SettledPlacement) else SettledPlacement(answer)


class RecordingObserver:
    def __init__(self, *, cancel: bool = False) -> None:
        self.cancel = cancel
        self.cancel_checks = 0
        self.events: list[tuple[object, ...]] = []
        #: (kind, phase) per event; the phase rides beside the tuple form above.
        self.phases: list[tuple[str, str]] = []
        #: `next_candidate_index` per ended event, in order.
        self.next_candidates: list[int | None] = []
        #: What a shared group decision answers back, when it differs.
        self.answer: int | SettledPlacement | None = None
        #: What the group already sits at when a start is behind it.
        self.started_answer: int | SettledPlacement | None = None
        #: What a pre-create re-read of the decision returns.
        self.current_answer: int | SettledPlacement | None = None
        #: A confirmed zero wave `attempt_started` must return outright,
        #: same index or not — the real observer's fpFEQ veto contract.
        self.zero_wave_answer: SettledPlacement | None = None

    async def cancel_requested(self) -> bool:
        self.cancel_checks += 1
        return self.cancel

    async def attempt_started(
        self,
        candidate_index: int,
        region: str,
        zone: str | None,
        machine_type: str,
        attempt: int,
        *,
        phase: str,
    ) -> None:
        self.events.append(
            ("started", candidate_index, region, zone, machine_type, attempt)
        )
        self.phases.append(("started", phase))
        if self.zero_wave_answer is not None:
            return self.zero_wave_answer
        if self.started_answer is None:
            return None
        settled = _as_settled(self.started_answer)
        reshaped = settled.candidate_index == candidate_index and (
            settled.machine_type not in (None, machine_type)
        )
        return (
            settled if settled.candidate_index > candidate_index or reshaped else None
        )

    async def attempt_ended(
        self,
        candidate_index: int,
        attempt: int,
        outcome: str,
        reason_code: str | None,
        *,
        phase: str,
        next_candidate_index: int | None = None,
    ) -> None:
        self.events.append(("ended", candidate_index, attempt, outcome, reason_code))
        self.phases.append(("ended", phase))
        self.next_candidates.append(next_candidate_index)
        return None if self.answer is None else _as_settled(self.answer)

    async def current_placement(self) -> SettledPlacement | None:
        return None if self.current_answer is None else _as_settled(self.current_answer)

    def ended(self) -> list[tuple[object, ...]]:
        return [e for e in self.events if e[0] == "ended"]


class FakeImages:
    """Answers a tag with a digest and counts how often it was asked."""

    def __init__(
        self,
        digest: str,
        *,
        schema_hash: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> None:
        self.digest = digest
        self.asked: list[str] = []
        #: 187: `None` mimics a pre-187 image (no label); the runner fails open.
        self.schema_hash = schema_hash
        #: 233a: OCI labels the resolved digest carries.
        self.labels = labels or {}

    async def digest_for(self, reference: str) -> str:
        self.asked.append(reference)
        if "@sha256:" in reference:
            return reference
        return f"{reference.rsplit(':', 1)[0]}@{self.digest}"

    async def manifest_schema_hash_for(self, reference: str) -> str | None:
        return self.schema_hash

    async def labels_for(self, reference: str) -> dict[str, str]:
        return self.labels


class Harness:
    def __init__(self, tmp_path: Path, settings: GcpBatchSettings | None = None):
        self.batch = FakeBatch()
        self.secrets = FakeSecrets()
        self.named = LocalNamedObjectStore(tmp_path / "named")
        self.cas = LocalFileStorage(tmp_path / "batch-cas")
        self.capacity: FakeCapacity | None = FakeCapacity()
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
        self.images: FakeImages | None = None

    async def _clients(self) -> GcpBatchClients:
        return GcpBatchClients(
            batch=self.batch,
            secrets=self.secrets,
            named=self.named,
            images=self.images,
            batch_cas=self.cas,
            reservations=getattr(self, "reservations", None),
            capacity=self.capacity,
        )

    async def launch(
        self, spec: JobSpec, observer: RecordingObserver | None = None
    ) -> RunHandle:
        """Submit (Deciding) then one poll: Reserving -> Creating."""
        handle = await self.runner.submit(spec)
        return await self.runner.status(handle, observer=observer)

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

    async def launch(self) -> RunHandle:
        """Deciding -> Creating: the first poll makes the Batch job (164)."""
        handle = await self.runner.submit(self.spec)
        return await self.runner.status(handle)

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
    handle = await h.launch(spec)

    assert handle.status is RunStatus.RUNNING
    typed = _typed(handle)
    assert typed.phase is BatchPhase.AGENT
    assert typed.machine_type == "e2-standard-8"
    assert typed.schema_version == 2
    assert typed.agent.region == REGION and typed.agent.attempt == 0
    assert typed.agent.candidate_index == 0
    assert typed.agent.reservation_state is None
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
    assert request.region == REGION
    assert request.subnetwork == f"regions/{REGION}/subnetworks/ge-batch-subnet"
    assert request.machine_type == "e2-standard-8"
    assert request.max_run_seconds == h.settings.max_run_seconds
    assert request.args[:4] == ["--phase", "agent", "--job-id", str(spec.job_id)]
    # The only secret the VM receives is the role payload, by reference; the
    # Deciding handle outlives the create call, so both phases resolve `latest`.
    secret_name = f"projects/{PROJECT}/secrets/ge-job-{spec.job_id}"
    assert request.secret_env == {SECRET_ENV_NAME: f"{secret_name}/versions/latest"}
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


async def test_submit_starts_a_regrade_directly_in_the_grader_phase(
    tmp_path: Path,
) -> None:
    """182 scope item 2: a regrade replacement starts in the grader phase
    directly -- no agent phase is ever placed."""
    h = Harness(tmp_path)
    foreign_digest = "b" * 64
    source_job_id = uuid4()
    spec = h.spec()
    spec = spec.model_copy(
        update={
            "harbor_job_config": {
                "tasks": spec.harbor_job_config["tasks"],
                "verifier": {"env": {"REWARDKIT_JUDGE": "codex"}},
                "source_jobs": [
                    {
                        "action": "regrade",
                        "type": "cas",
                        "path": f"{TASK_PATH_SCHEME}{foreign_digest}:{source_job_id}",
                    }
                ],
            }
        }
    )

    handle = await h.runner.submit(spec)

    assert handle.status is RunStatus.RUNNING
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER
    assert typed.agent.output_digest == foreign_digest
    # 182: the retained tree's own directory layout is keyed by the job
    # that first archived it, not this regrade-only job's fresh id.
    assert typed.regrade_source_job_id == source_job_id
    assert typed.grader is not None
    assert typed.grader.candidate_index == 0
    # No agent placement is ever attempted for a regrade-only submission.
    assert h.batch.requests == []
    assert handle.retained_output_ref == f"cas:{foreign_digest}:{source_job_id}"

    grader = PhaseManifest.model_validate_json(
        await h.named.read(manifest_object(spec.job_id, BatchPhase.GRADER))
    )
    assert grader.source_output_digest == foreign_digest
    assert grader.source_job_id == source_job_id
    assert grader.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
    ]
    assert "agents" not in grader.harbor_job_config
    assert grader.harbor_job_config["tasks"] == [
        {"path": f"{TASK_PATH_SCHEME}{DIGEST}"}
    ]
    assert grader.model_route is None
    with pytest.raises(FileNotFoundError):
        await h.named.read(manifest_object(spec.job_id, BatchPhase.AGENT))


async def test_grading_only_regrade_refuses_a_platform_image_collision(
    tmp_path: Path,
) -> None:
    """182 finding #2: a grading-only regrade may not silently replace the
    egress sidecar or a platform image (Macroscope PR 244 review)."""
    from ge_core.gcp_batch.egress import sidecar_local_name

    h = Harness(tmp_path)
    foreign_digest = "c" * 64
    source_job_id = uuid4()
    evil = "us-east1-docker.pkg.dev/proj/ge/evil@sha256:" + "b" * 64
    spec = h.spec(images={sidecar_local_name(): evil})
    spec = spec.model_copy(
        update={
            "harbor_job_config": {
                "tasks": spec.harbor_job_config["tasks"],
                "verifier": {"env": {"REWARDKIT_JUDGE": "codex"}},
                "source_jobs": [
                    {
                        "action": "regrade",
                        "type": "cas",
                        "path": f"{TASK_PATH_SCHEME}{foreign_digest}:{source_job_id}",
                    }
                ],
            }
        }
    )

    with pytest.raises(GcpBatchRefused, match="platform image"):
        await h.runner.submit(spec)


async def test_submit_is_idempotent_on_the_batch_job_id(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    first = await h.launch(spec)
    # Lose the local handle: a fresh worker retrying the same job.
    h.runner._handle_path(spec.job_id).unlink()
    second = await h.launch(spec)
    assert len(h.batch.requests) == 1
    assert _typed(first).agent.job_name == _typed(second).agent.job_name
    # And with the handle present, submit is a pure re-read.
    third = await h.runner.submit(spec)
    assert len(h.batch.requests) == 1
    assert _typed(third).agent.job_name == _typed(first).agent.job_name


@pytest.mark.parametrize("protocol", [1, 2, 3])
async def test_state_machine_agent_then_grader_then_materialised_terminal(
    tmp_path: Path,
    protocol,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    manifest_name = manifest_object(spec.job_id, BatchPhase.GRADER)
    staged = json.loads(await h.named.read(manifest_name))
    assert staged["source_build_protocol"] == 3
    staged["source_build_protocol"] = protocol
    await h.named.write(manifest_name, json.dumps(staged).encode())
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
    assert grader_manifest.source_build_protocol == protocol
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
    handle = await h.launch(spec)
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
    handle = await h.launch(spec)
    name = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(name, FAILED)
    current = await h.runner.status(handle)
    assert current.status is RunStatus.FAILED
    assert current.error is not None and "batch agent job failed" in current.error
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]

    h2 = Harness(tmp_path / "two")
    spec2 = h2.spec()
    handle2 = await h2.launch(spec2)
    h2.batch.set_state(h2.job_name(spec2.job_id, BatchPhase.AGENT), SUCCEEDED)
    current2 = await h2.runner.status(handle2)
    assert current2.status is RunStatus.FAILED
    assert current2.error is not None and "wrote no done.json" in current2.error


async def test_harbor_failure_inside_the_vm_is_failed_and_still_materialised(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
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
    handle = await h.launch(spec)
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
    await h.launch(spec)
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
    await h.launch(live)
    live_name = h.job_name(live.job_id, BatchPhase.AGENT)

    orphan = h.spec()
    await h.launch(orphan)
    orphan_name = h.job_name(orphan.job_id, BatchPhase.AGENT)
    old = h.now - timedelta(days=2)
    h.batch.set_state(orphan_name, SUCCEEDED, at=old)

    # Live on the estate but terminal in this database: the lease was lost.
    ghost = h.spec()
    await h.launch(ghost)
    ghost_name = h.job_name(ghost.job_id, BatchPhase.AGENT)
    h.batch.set_state(ghost_name, RUNNING)

    # Another deployment's job (no row here): reported, never touched.
    foreign = h.spec()
    await h.launch(foreign)
    foreign_name = h.job_name(foreign.job_id, BatchPhase.AGENT)
    h.batch.set_state(foreign_name, RUNNING)

    report = await h.runner.reconcile(
        active_job_ids=[live.job_id],
        known_job_ids=[live.job_id, orphan.job_id, ghost.job_id],
    )
    assert report.deleted_jobs == [orphan_name]
    assert h.batch.listed_regions == [REGION]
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
        region=REGION,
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


def _bound_request(**overrides: object) -> BatchJobRequest:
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
        region=REGION,
        zone="us-east1-c",
        reservation="ge-x-agent-res",
    )
    return replace(request, **overrides)  # type: ignore[arg-type]


def test_google_batch_job_binds_the_exact_reservation_and_its_zone() -> None:
    from ge_core.gcp_batch.client import GoogleBatchClient

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    job = client._build(_bound_request())
    policy = job.allocation_policy.instances[0].policy
    assert policy.reservation == "ge-x-agent-res"
    assert list(job.allocation_policy.location.allowed_locations) == [
        "zones/us-east1-c"
    ]


def test_google_batch_job_without_a_reservation_keeps_todays_shape() -> None:
    from ge_core.gcp_batch.client import GoogleBatchClient

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    assert _bound_request(reservation=None, zone=None).reservation is None
    unpinned = client._build(_bound_request(reservation=None, zone=None))
    assert unpinned.allocation_policy.instances[0].policy.reservation == ""
    assert list(unpinned.allocation_policy.location.allowed_locations) == []
    pinned = client._build(_bound_request(reservation=None))
    assert pinned.allocation_policy.instances[0].policy.reservation == ""
    assert list(pinned.allocation_policy.location.allowed_locations) == [
        "zones/us-east1-c"
    ]


class _RecordingReservationsApi:
    """Stands in for `compute_v1.ReservationsClient`; records the insert."""

    def __init__(self) -> None:
        self.inserted: list[object] = []
        self.in_use = 0

    def insert(self, *, project: str, zone: str, reservation_resource: object):
        self.inserted.append(reservation_resource)

        class _Op:
            def result(self, timeout: int) -> None:
                return None

        return _Op()

    def get(self, *, project: str, zone: str, reservation: str):
        from google.cloud import compute_v1

        return compute_v1.Reservation(
            name=reservation,
            specific_reservation=compute_v1.AllocationSpecificSKUReservation(
                count=1, in_use_count=self.in_use
            ),
        )


async def test_google_reservation_insert_is_exclusive_and_reports_in_use() -> None:
    from google.cloud import compute_v1

    from ge_core.gcp_batch.client import GoogleReservationClient

    client = GoogleReservationClient.__new__(GoogleReservationClient)
    api = _RecordingReservationsApi()
    client._project = PROJECT
    client._compute = compute_v1
    client._client = api  # type: ignore[assignment]

    hold = await client.reserve("ge-x-agent-res", zone="us-east1-c", machine_type="e2")
    assert hold == ReservationHold("ge-x-agent-res", "us-east1-c", "e2")
    [inserted] = api.inserted
    assert inserted.specific_reservation_required is True  # type: ignore[attr-defined]
    assert inserted.specific_reservation.count == 1  # type: ignore[attr-defined]

    assert await client.in_use_count("ge-x-agent-res", zone="us-east1-c") == 0
    api.in_use = 1
    assert await client.in_use_count("ge-x-agent-res", zone="us-east1-c") == 1


async def test_dataset_selects_its_baked_boot_image_for_both_phases(
    tmp_path: Path,
) -> None:
    baked = "projects/proj/global/images/family/ge-batch-apex-agents"
    h = Harness(
        tmp_path,
        settings=_settings(dataset_boot_images={"apex-agents": baked}),
    )
    spec = h.spec(dataset="apex-agents", provisioning_model="SPOT")
    handle = await h.launch(spec)
    assert h.batch.requests[0].boot_image == baked
    assert h.batch.requests[0].provisioning_model == "SPOT"
    assert _typed(handle).boot_image == baked

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    await h.runner.status(handle)
    assert h.batch.requests[1].boot_image == baked
    assert h.batch.requests[1].provisioning_model == "SPOT"

    other = await h.launch(h.spec(dataset="unbaked"))
    assert h.batch.requests[2].boot_image == h.settings.boot_image
    assert h.batch.requests[2].provisioning_model == "STANDARD"
    assert _typed(other).provisioning_model == "STANDARD"


async def test_a_stalled_placement_advances_to_the_candidates_next_machine_type(
    tmp_path: Path,
) -> None:
    """Machine-type fallback is the candidate's ordered machine list (164 U4)."""
    h = Harness(tmp_path)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(first, SCHEDULED, at=h.now)

    # Under the per-attempt limit (measured from SCHEDULED, not QUEUED): nothing moves.
    h.now += timedelta(seconds=300)
    handle = await h.runner.status(handle)
    assert len(h.batch.requests) == 1 and h.batch.cancelled == []

    # Past it: cancellation is requested, the target is durable, no replacement
    # until Batch confirms the original is CANCELLED.
    h.now += timedelta(seconds=400)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert h.batch.cancelled == [first]
    assert len(h.batch.requests) == 1
    target = _typed(handle).advance_pending
    assert target is not None
    assert (target.candidate_index, target.region, target.zone) == (0, REGION, None)
    assert target.machine_type == "n2-standard-4" and not target.skip_quota_check
    handle = await h.runner.status(handle)
    assert len(h.batch.requests) == 1

    h.batch.set_state(first, CANCELLED)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 2
    assert h.batch.requests[1].job_id == batch_job_id(spec.job_id, BatchPhase.AGENT, 1)
    assert h.batch.requests[1].machine_type == "n2-standard-4"
    assert h.batch.requests[1].region == REGION
    typed = _typed(handle)
    assert typed.agent.machine_type == "n2-standard-4" and typed.agent.attempt == 1
    assert typed.agent.candidate_index == 0 and typed.agent.region == REGION
    assert typed.machine_type == h.settings.machine_type  # the request's preference
    assert typed.advance_pending is None
    assert typed.agent.job_name is not None
    assert typed.agent.job_name.endswith("-agent-r1")

    # The candidate list is exhausted: a second stall waits for the total budget
    # instead of looping, and the budget then terminalizes retryably.
    h.batch.set_state(typed.agent.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)  # 1400 s since the first reserve attempt
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 2 and h.batch.cancelled == [first]
    h.now += timedelta(seconds=500)  # 1900 s: past placement_total_seconds
    handle = await h.runner.status(handle)
    # Devin r7: the live job is cancelled first; nothing is released until
    # Batch reports it stopped.
    assert handle.status is RunStatus.RUNNING
    assert h.batch.cancelled == [first, typed.agent.job_name]
    assert h.secrets.deleted == []
    h.batch.set_state(typed.agent.job_name, CANCELLED)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "capacity_unavailable"
    assert handle.failure_stage == "agent" and handle.failure_retryable is True
    assert h.batch.cancelled == [first, typed.agent.job_name]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]


async def test_a_pre_upgrade_handle_with_instance_template_still_polls(
    tmp_path: Path,
) -> None:
    """Exact schema-version-1 handle written before inline policies (PR 129)."""
    h = Harness(tmp_path)
    spec = h.spec()
    live = await h.launch(spec)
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
    newer["agent"]["future_phase_field"] = 1
    handle = GcpBatchHandle.model_validate(newer)
    assert handle.project == "p" and not hasattr(handle, "future_field")
    assert handle.agent.job_name == "projects/p/locations/r/jobs/x"
    assert not hasattr(handle.agent, "future_phase_field")


async def test_a_failed_fallback_cancel_is_retried_on_a_later_poll(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    h.batch.async_cancel = True
    h.batch.cancel_failures = 1
    spec = h.spec()
    handle = await h.launch(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(first, "SCHEDULED", at=h.now)
    h.now += timedelta(seconds=700)

    with pytest.raises(RuntimeError):
        await h.runner.status(handle)
    # Intent was written before the cancel call failed.
    assert _typed(h.runner.read_handle(spec.job_id)).advance_pending is not None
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
    handle = await h.launch()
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
    handle = await h.launch()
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
    handle = await h.launch()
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
    handle = await h.launch()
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
    handle = await h.launch()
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


async def test_factory_bundle_close_invokes_all_six_gcp_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ge_core.adapters import factory as factory_module
    from ge_core.gcp_batch import client as client_module
    from ge_core.gcp_batch import objects as objects_module
    from ge_core.gcp_batch import placement as placement_module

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
        placement_module,
        "GoogleCapacityClient",
        lambda **_kwargs: Closable("capacity"),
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

    assert sorted(closed) == [
        "batch",
        "capacity",
        "cas",
        "named",
        "reservations",
        "secrets",
    ]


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
    handle = await h.launch()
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
    handle = await h.launch(spec)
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
    target = _typed(handle).advance_pending
    assert target is not None and target.machine_type == "n2-standard-4"
    assert target.candidate_index == 0 and target.region == REGION


def _reserving(
    tmp_path: Path, available: set[tuple[str, str]], **overrides: object
) -> Harness:
    h = Harness(
        tmp_path,
        settings=_settings(
            reserve_first=True,
            zones=["us-east1-b", "us-east1-c"],
            fallback_machine_type="c2d-standard-4",
            **overrides,
        ),
    )
    h.reservations = FakeReservations(available)  # type: ignore[attr-defined]
    h.batch.reservations = h.reservations  # type: ignore[attr-defined]
    return h


TWO_REGIONS = [
    {
        "region": "us-east1",
        "zones": ["us-east1-b", "us-east1-c"],
        "machine_types": ["e2-standard-4"],
    },
    {
        "region": "us-central1",
        "zones": ["us-central1-a"],
        "subnetwork": "ge-batch-subnet-us-central1",
        "machine_types": ["e2-standard-4"],
    },
]
ALL_TWO_REGION_ZONES = {
    ("us-east1-b", "e2-standard-4"),
    ("us-east1-c", "e2-standard-4"),
    ("us-central1-a", "e2-standard-4"),
}


def _two_regions(
    tmp_path: Path, available: set[tuple[str, str]], **overrides: object
) -> Harness:
    h = Harness(
        tmp_path,
        settings=_settings(reserve_first=True, placements=TWO_REGIONS, **overrides),
    )
    h.reservations = FakeReservations(available)  # type: ignore[attr-defined]
    h.batch.reservations = h.reservations  # type: ignore[attr-defined]
    return h


async def test_reserve_first_holds_capacity_before_the_batch_job(
    tmp_path: Path,
) -> None:
    # e2 (the default) is exhausted everywhere; c2d exists in the second zone.
    h = _reserving(tmp_path, {("us-east1-c", "c2d-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)

    [request] = h.batch.requests
    assert request.machine_type == "c2d-standard-4" and request.zone == "us-east1-c"
    typed = _typed(handle)
    assert (
        typed.agent.reservation == f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    )
    assert typed.agent.zone == "us-east1-c"
    assert typed.agent.reservation_state == "held"
    # AE3: the Batch job names the exact hold and allows only its zone.
    assert request.reservation == typed.agent.reservation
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
    assert typed.agent.reservation_state == "released"
    assert typed.grader is not None and typed.grader.reservation is not None
    assert h.batch.requests[1].zone == "us-east1-c"
    assert h.batch.requests[1].reservation == typed.grader.reservation

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.SUCCEEDED
    assert h.reservations.held == {}  # type: ignore[attr-defined]


async def test_a_reservation_hold_marks_capacity_acquired_before_boot(
    tmp_path: Path,
) -> None:
    """183: reserve-then-run secures the VM at the hold, well ahead of Batch's
    own RUNNING event; `started_at` (boot) still waits for that event."""
    h = _reserving(tmp_path, {("us-east1-c", "c2d-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)
    typed = _typed(handle)
    assert typed.agent.reservation_state == "held"
    assert typed.agent.capacity_acquired_at is not None
    assert typed.agent.running_at is None
    assert handle.capacity_acquired_at is not None
    assert handle.started_at is None

    h.batch.set_state(typed.agent.job_name, RUNNING)
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert typed.agent.running_at is not None
    assert typed.agent.capacity_acquired_at < typed.agent.running_at
    assert handle.started_at == typed.agent.running_at
    assert handle.capacity_acquired_at == typed.agent.capacity_acquired_at


async def test_on_demand_placement_has_no_earlier_signal_than_running(
    tmp_path: Path,
) -> None:
    """183: without a reservation, Batch's own RUNNING is the only capacity
    signal available, so `capacity_acquired_at` and `started_at` coincide."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    typed = _typed(handle)
    assert typed.agent.capacity_acquired_at is None
    assert handle.capacity_acquired_at is None
    assert handle.started_at is None

    h.batch.set_state(typed.agent.job_name, RUNNING)
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert typed.agent.capacity_acquired_at == typed.agent.running_at
    assert handle.capacity_acquired_at == handle.started_at


async def test_no_capacity_anywhere_creates_no_batch_job(tmp_path: Path) -> None:
    """183: a genuine zone stockout everywhere refuses promptly and retryably
    instead of queueing an unbound job that would sit SCHEDULED."""
    h = _reserving(tmp_path, set())
    spec = h.spec()
    handle = await h.launch(spec)
    assert h.batch.requests == []
    assert h.reservations.held == {}  # type: ignore[attr-defined]
    # Every zone x machine type was probed once before refusing.
    assert len(h.reservations.attempts) == 4  # type: ignore[attr-defined]
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "placement_no_capacity"
    assert handle.failure_retryable is True


async def test_no_capacity_waits_when_the_pacer_is_global(tmp_path: Path) -> None:
    """183: when CPUS_ALL_REGIONS is what binds, no region or zone move can
    help, so the runner waits for the next wave rather than refusing."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    assert h.capacity is not None
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)  # no headroom project-wide
    spec = h.spec()
    handle = await h.launch(spec)
    assert h.batch.requests == []
    assert handle.status is RunStatus.RUNNING
    assert handle.failure_reason is None


async def test_no_capacity_stays_at_the_seeded_candidate(tmp_path: Path) -> None:
    """Macroscope r5: no eligible capacity anywhere must not drag a sibling, and
    with it the group's decision, to the last declared region."""
    h = _two_regions(tmp_path, set())
    obs = RecordingObserver()
    handle = await h.launch(h.spec(placement_candidate_index=0), observer=obs)
    assert h.batch.requests == []
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "placement_no_capacity"
    started = [e for e in obs.events if e[0] == "started"]
    assert started[-1][1] == 0 and started[-1][2] == "us-east1"


async def test_reconcile_releases_reservations_of_terminal_jobs(tmp_path: Path) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    live = h.spec()
    await h.launch(live)
    gone = h.spec()
    await h.launch(gone)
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

    handle = await h.launch(spec)
    [request] = h.batch.requests
    assert request.machine_type == "c2d-standard-4" and request.zone == "us-east1-c"
    assert list(h.reservations.held) == [name]  # type: ignore[attr-defined]
    typed = _typed(handle)
    assert typed.agent.machine_type == "c2d-standard-4"
    assert typed.machine_type == h.settings.machine_type


async def test_a_crash_left_reservation_keeps_computes_own_creation_time(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    name = f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    # A previous attempt reserved capacity well before this poll ever ran.
    h.reservations.held[name] = ("us-east1-b", "e2-standard-4")  # type: ignore[attr-defined]
    actually_acquired = h.now - timedelta(minutes=45)
    h.reservations.created_at[name] = actually_acquired  # type: ignore[attr-defined]

    handle = await h.launch(spec)
    typed = _typed(handle)
    assert typed.agent.capacity_acquired_at == actually_acquired


async def test_provider_metadata_reports_the_machine_type_each_phase_ran_on(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-c", "c2d-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)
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
    handle = await h.launch(spec)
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


async def test_a_grader_can_advance_even_after_the_agent_did(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    agent0 = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(agent0, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)  # agent advance requested
    h.batch.set_state(agent0, CANCELLED)
    handle = await h.runner.status(handle)  # agent recreated as -r1
    assert _typed(handle).agent.attempt == 1

    agent1 = _typed(handle).agent.job_name
    assert agent1 is not None
    h.batch.set_state(agent1, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)  # grader created with its own attempt count
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER and typed.grader is not None
    assert typed.grader.attempt == 0 and typed.advance_pending is None
    # The grader retries the preferred machine type at the agent's candidate.
    assert h.batch.requests[2].machine_type == h.settings.machine_type
    assert typed.placement_started_at == h.now

    grader0 = typed.grader.job_name
    assert grader0 is not None
    h.batch.set_state(grader0, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    assert grader0 in h.batch.cancelled  # the grader's own advance fires
    h.batch.set_state(grader0, CANCELLED)
    handle = await h.runner.status(handle)
    grader = _typed(handle).grader
    assert grader is not None and grader.job_name is not None
    assert grader.job_name.endswith("-grader-r1")
    assert grader.machine_type == "n2-standard-4" and grader.attempt == 1
    assert handle.failure_reason is None


class _RecordingBatchApi:
    """Stands in for `batch_v1.BatchServiceClient`; records the parents asked for."""

    def __init__(self) -> None:
        self.created: list[tuple[str, str]] = []
        self.listed: list[str] = []
        self.jobs_by_parent: dict[str, list[str]] = {}

    def create_job(self, request: object) -> object:
        from google.cloud import batch_v1

        parent, job_id = request.parent, request.job_id  # type: ignore[attr-defined]
        self.created.append((parent, job_id))
        return batch_v1.Job(name=f"{parent}/jobs/{job_id}", uid="u-1")

    def list_jobs(self, *, request: object) -> list[object]:
        from google.cloud import batch_v1

        parent = request.parent  # type: ignore[attr-defined]
        self.listed.append(parent)
        return [
            batch_v1.Job(name=f"{parent}/jobs/{job}", uid=job)
            for job in self.jobs_by_parent.get(parent, [])
        ]


def _google_batch(api: _RecordingBatchApi) -> object:
    from ge_core.gcp_batch.client import GoogleBatchClient

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    client._project = PROJECT
    client._default_region = REGION
    client._client = api  # type: ignore[assignment]
    return client


async def test_google_batch_client_creates_under_the_requests_region() -> None:
    api = _RecordingBatchApi()
    client = _google_batch(api)
    view = await client.create_job(  # type: ignore[attr-defined]
        _bound_request(region="us-central1", zone="us-central1-a")
    )
    assert api.created == [("projects/proj/locations/us-central1", "ge-x-agent")]
    assert view.name == "projects/proj/locations/us-central1/jobs/ge-x-agent"
    assert view.region == "us-central1"


async def test_google_batch_client_lists_the_union_over_regions_tagged() -> None:
    api = _RecordingBatchApi()
    api.jobs_by_parent = {
        "projects/proj/locations/us-east1": ["a"],
        "projects/proj/locations/us-central1": ["b", "c"],
        "projects/proj/locations/us-west1": ["never-asked"],
    }
    client = _google_batch(api)
    views = await client.list_jobs(  # type: ignore[attr-defined]
        'labels.ge-managed="true"', regions=["us-east1", "us-central1"]
    )
    assert [(v.uid, v.region) for v in views] == [
        ("a", "us-east1"),
        ("b", "us-central1"),
        ("c", "us-central1"),
    ]
    assert api.listed == [
        "projects/proj/locations/us-east1",
        "projects/proj/locations/us-central1",
    ]


async def test_a_phase_request_derives_its_subnetwork_from_its_region(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    request = h.runner._job_request(
        uuid4(),
        BatchPhase.AGENT,
        secret_version="v",
        machine_type="e2-standard-4",
        boot_image="img",
        provisioning_model="STANDARD",
        region="us-central1",
    )
    assert request.region == "us-central1"
    # Devin r10: the home subnet exists in the home region only; never fabricate it.
    assert request.subnetwork is None
    named = h.runner._job_request(
        uuid4(),
        BatchPhase.AGENT,
        secret_version="v",
        machine_type="e2-standard-4",
        boot_image="img",
        provisioning_model="STANDARD",
        region="us-central1",
        subnetwork="ge-batch-subnet-us-central1",
    )
    assert (
        named.subnetwork
        == "regions/us-central1/subnetworks/ge-batch-subnet-us-central1"
    )
    default = h.runner._job_request(
        uuid4(),
        BatchPhase.AGENT,
        secret_version="v",
        machine_type="e2-standard-4",
        boot_image="img",
        provisioning_model="STANDARD",
    )
    assert default.region == REGION
    assert default.subnetwork == f"regions/{REGION}/subnetworks/ge-batch-subnet"


def _version_1(external_ref: str | None) -> dict[str, object]:
    old = json.loads(external_ref or "{}")
    old["schema_version"] = 1
    for key in ("advance_pending", "placement_started_at"):
        old.pop(key, None)
    for key in (
        "region",
        "candidate_index",
        "attempt",
        "reservation_state",
        "capacity_wait_started_at",
    ):
        old["agent"].pop(key, None)
    return old


async def test_a_version_1_handle_upgrades_with_the_estate_region(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    live = await h.launch(spec)
    old = _version_1(live.external_ref)
    assert "region" not in old["agent"]  # type: ignore[operator]
    h.runner._handle_path(spec.job_id).write_text(json.dumps(old))

    typed = h.runner.read_typed_handle(spec.job_id)
    assert typed is not None
    assert typed.schema_version == 2
    assert typed.agent.region == REGION and typed.agent.attempt == 0
    assert typed.advance_pending is None

    # The same upgrade when only the database column survives.
    h.runner._handle_path(spec.job_id).unlink()
    current = await h.runner.status(
        RunHandle(job_id=spec.job_id, external_ref=json.dumps(old))
    )
    assert current.status is RunStatus.RUNNING
    assert _typed(current).schema_version == 2
    assert _typed(current).agent.region == REGION
    assert len(h.batch.requests) == 1


async def test_a_version_1_fallback_pending_recreates_on_the_fallback_type(
    tmp_path: Path,
) -> None:
    """v1 carried the recreate intent as a bool; the upgrade must not drop it."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    old = _version_1(handle.external_ref)
    old["fallback_pending"] = True
    h.runner._handle_path(spec.job_id).write_text(json.dumps(old))
    h.batch.set_state(first, CANCELLED)

    adopted = h.runner.read_typed_handle(spec.job_id)
    assert adopted is not None and adopted.fallback_pending is False
    assert adopted.advance_pending is not None
    assert adopted.advance_pending.candidate_index == 0
    assert adopted.advance_pending.machine_type == "n2-standard-4"

    resumed = await h.runner.status(RunHandle(job_id=spec.job_id))
    assert resumed.status is RunStatus.RUNNING  # not terminalized CANCELLED
    assert len(h.batch.requests) == 2
    assert h.batch.requests[1].machine_type == "n2-standard-4"
    typed = _typed(resumed)
    assert typed.agent.attempt == 1 and typed.advance_pending is None


async def test_a_version_1_live_handle_starts_the_budget_clock_at_creation(
    tmp_path: Path,
) -> None:
    """With no clock an upgraded live placement would never spend its budget."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.runner._handle_path(spec.job_id).write_text(
        json.dumps(_version_1(handle.external_ref))
    )

    typed = h.runner.read_typed_handle(spec.job_id)
    assert typed is not None
    assert typed.placement_started_at == typed.agent.created_at

    h.now += timedelta(seconds=1900)  # past placement_total_seconds
    expiring = await h.runner.status(RunHandle(job_id=spec.job_id))
    assert expiring.status is RunStatus.RUNNING  # cancel requested, not yet stopped
    assert h.batch.cancelled == [h.job_name(spec.job_id, BatchPhase.AGENT)]
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), CANCELLED)
    expired = await h.runner.status(RunHandle(job_id=spec.job_id))
    assert expired.status is RunStatus.FAILED
    assert expired.failure_reason == "capacity_unavailable"
    assert expired.failure_stage == "agent" and expired.failure_retryable is True
    assert h.batch.cancelled == [h.job_name(spec.job_id, BatchPhase.AGENT)]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]


FOUR_REGIONS = [
    {
        "region": r,
        "zones": [f"{r}-a"],
        "subnetwork": "ge-batch-subnet" if r == REGION else f"ge-batch-subnet-{r}",
        "machine_types": ["e2-standard-4"],
    }
    for r in ("us-east1", "us-west1", "us-west2", "us-central1")
]


async def test_a_stall_reports_the_candidate_actually_chosen_next(
    tmp_path: Path,
) -> None:
    """Deriving `candidate_index + 1` would start siblings in a dead region."""
    h = Harness(tmp_path, settings=_settings(placements=FOUR_REGIONS))
    assert h.capacity is not None
    for region in ("us-west1", "us-west2"):
        h.capacity.quota[(region, "CPUS")] = (8.0, 8.0)  # no headroom
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    live = _typed(handle).agent
    assert live.candidate_index == 0 and live.job_name is not None

    h.batch.set_state(live.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle, observer=obs)

    target = _typed(handle).advance_pending
    assert target is not None
    assert (target.candidate_index, target.region) == (3, "us-central1")
    assert obs.ended()[-1] == ("ended", 0, 0, "stalled", "placement_timeout")
    assert obs.next_candidates[-1] == 3


async def test_a_newer_handle_schema_is_refused_and_never_replaced(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    live = await h.launch(spec)
    newer = json.loads(live.external_ref or "{}")
    newer["schema_version"] = 3
    h.runner._handle_path(spec.job_id).write_text(json.dumps(newer))

    with pytest.raises(GcpBatchRefused, match="schema_version 3"):
        h.runner.read_typed_handle(spec.job_id)
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.UNKNOWN
    with pytest.raises(GcpBatchRefused, match="schema_version 3"):
        await h.runner.submit(spec)
    assert len(h.batch.requests) == 1  # placement was not re-entered
    with pytest.raises(GcpBatchRefused, match="schema_version 3"):
        await h.runner.status(
            RunHandle(job_id=spec.job_id, external_ref=json.dumps(newer))
        )
    # Devin r5: a v3 handle whose required fields changed is refused by its
    # version before validation can fail, so submit never overwrites it.
    stripped = {k: v for k, v in newer.items() if k != "agent"}
    h.runner._handle_path(spec.job_id).write_text(json.dumps(stripped))
    with pytest.raises(GcpBatchRefused, match="schema_version 3"):
        await h.runner.submit(spec)
    assert len(h.batch.requests) == 1
    assert json.loads(h.runner._handle_path(spec.job_id).read_text()) == stripped
    # A malformed handle is a refusal too, never "absent" (that path relaunches).
    h.runner._handle_path(spec.job_id).write_text("not json")
    with pytest.raises(GcpBatchRefused, match="not a gcpbatch handle"):
        h.runner.read_typed_handle(spec.job_id)


def test_preflight_accepts_any_declared_candidate_region() -> None:
    settings = _settings(
        placements=[
            {"region": REGION, "zones": [], "machine_types": ["e2-standard-4"]},
            {
                "region": "us-central1",
                "subnetwork": "ge-batch-subnet-us-central1",
                "zones": [],
                "machine_types": ["e2-standard-4"],
            },
        ]
    )
    cas = CasLocation(bucket="b", project=PROJECT)
    for region in (REGION, "us-central1"):
        assert (
            preflight_reasons(
                settings,
                task_cas=cas,
                environment_kwargs={"project_id": PROJECT, "region": region},
            )
            == []
        )
    refused = preflight_reasons(
        settings,
        task_cas=cas,
        environment_kwargs={"project_id": PROJECT, "region": "europe-west1"},
    )
    assert refused == [
        "region 'europe-west1' is not a declared placement candidate "
        "['us-east1', 'us-central1']"
    ]


# -- 164 U4: placement state machine with budgets ---------------------------


async def test_submit_writes_a_deciding_handle_and_status_places_it(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    handle = await h.runner.submit(spec)
    assert handle.status is RunStatus.RUNNING
    typed = _typed(handle)
    assert typed.agent.job_name is None and typed.agent.candidate_index == 0
    assert typed.agent.attempt == 0 and typed.advance_pending is None
    assert typed.placement_started_at == h.now
    # Nothing on Compute or Batch yet; manifests and the secret are staged.
    assert h.batch.requests == [] and h.reservations.attempts == []  # type: ignore[attr-defined]
    assert f"ge-job-{spec.job_id}" in h.secrets.payloads
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.ACTIVE
    # A retried submit is a pure re-read; the clock is not restarted.
    h.now += timedelta(seconds=30)
    assert (
        _typed(await h.runner.submit(spec)).placement_started_at
        == typed.placement_started_at
    )

    handle = await h.runner.status(handle)
    [request] = h.batch.requests
    typed = _typed(handle)
    assert (
        request.zone == "us-east1-b" and request.reservation == typed.agent.reservation
    )
    assert typed.agent.job_name == h.job_name(spec.job_id, BatchPhase.AGENT)
    assert typed.agent.reservation_state == "held" and typed.agent.candidate_index == 0
    assert typed.placement_started_at == h.now - timedelta(seconds=30)


async def test_the_group_decision_index_seeds_the_first_candidate(
    tmp_path: Path,
) -> None:
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    spec = h.spec(placement_candidate_index=1)
    handle = await h.launch(spec)
    assert _typed(handle).agent.candidate_index == 1
    [request] = h.batch.requests
    assert request.region == "us-central1" and request.zone == "us-central1-a"
    assert [a[1] for a in h.reservations.attempts] == ["us-central1-a"]  # type: ignore[attr-defined]


async def test_a_stall_in_zone_b_persists_the_target_then_releases_then_tries_zone_c(
    tmp_path: Path,
) -> None:
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.zone == "us-east1-b" and first.reservation_state == "held"
    assert first.job_name is not None and first.reservation is not None

    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    assert h.batch.cancelled == [first.job_name]
    target = typed.advance_pending
    assert target is not None
    assert (target.candidate_index, target.zone) == (0, "us-east1-c")
    assert target.machine_type == "e2-standard-4" and target.region == REGION
    # Intent is durable before the hold is released.
    assert h.reservations.released == []  # type: ignore[attr-defined]
    assert typed.agent.reservation_state == "held"
    assert len(h.batch.requests) == 1
    # Staying on candidate 0 is a zone outcome; the group is not advanced (review #8).
    assert obs.ended()[-1] == ("ended", 0, 0, "stalled_zone", "placement_timeout")

    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    assert len(h.batch.requests) == 2
    second = h.batch.requests[1]
    assert second.job_id == batch_job_id(spec.job_id, BatchPhase.AGENT, 1)
    assert second.zone == "us-east1-c" and second.reservation == typed.agent.reservation
    assert typed.agent.reservation != first.reservation
    assert typed.agent.attempt == 1 and typed.advance_pending is None
    assert typed.agent.zone == "us-east1-c" and typed.agent.reservation_state == "held"
    assert obs.events[-1] == ("started", 0, REGION, "us-east1-c", "e2-standard-4", 1)


async def test_all_zones_of_region_1_exhausted_places_in_region_2(
    tmp_path: Path,
) -> None:
    h = _two_regions(tmp_path, {("us-central1-a", "e2-standard-4")})
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    [request] = h.batch.requests
    assert request.region == "us-central1" and request.zone == "us-central1-a"
    assert (
        request.subnetwork
        == "regions/us-central1/subnetworks/ge-batch-subnet-us-central1"
    )
    typed = _typed(handle)
    assert typed.agent.region == "us-central1" and typed.agent.candidate_index == 1
    assert typed.agent.job_name is not None
    assert typed.agent.job_name.startswith(f"projects/{PROJECT}/locations/us-central1/")
    assert obs.events[0] == ("started", 0, "us-east1", "us-east1-b", "e2-standard-4", 0)
    assert obs.ended() == [
        ("ended", 0, 0, "stockout", "ZONE_RESOURCE_POOL_EXHAUSTED"),
        ("ended", 0, 0, "stockout", "ZONE_RESOURCE_POOL_EXHAUSTED"),
    ]
    assert obs.cancel_checks >= 3


async def test_a_not_offered_error_advances_to_the_next_zone(tmp_path: Path) -> None:
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.reservations.not_offered = {("us-east1-b", "e2-standard-4")}  # type: ignore[attr-defined]
    obs = RecordingObserver()
    handle = await h.launch(h.spec(), obs)
    assert _typed(handle).agent.zone == "us-east1-c"
    assert obs.ended() == [("ended", 0, 0, "not_offered", "MACHINE_TYPE_NOT_OFFERED")]


async def test_eligibility_filters_candidates_before_any_probe(tmp_path: Path) -> None:
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    assert h.capacity is not None
    h.capacity.quota[("us-east1", "CPUS")] = (8.0, 8.0)  # no headroom (KD4)
    handle = await h.launch(h.spec())
    assert _typed(handle).agent.region == "us-central1"
    assert [a[1] for a in h.reservations.attempts] == ["us-central1-a"]  # type: ignore[attr-defined]

    unoffered = _two_regions(tmp_path / "unoffered", ALL_TWO_REGION_ZONES)
    assert unoffered.capacity is not None
    unoffered.capacity.not_offered = {("us-east1-b", "e2-standard-4")}
    handle = await unoffered.launch(unoffered.spec())
    assert _typed(handle).agent.zone == "us-east1-c"
    assert [a[1] for a in unoffered.reservations.attempts] == ["us-east1-c"]  # type: ignore[attr-defined]

    # No capacity client: the declared candidates are used unfiltered.
    bare = _two_regions(tmp_path / "bare", ALL_TWO_REGION_ZONES)
    bare.capacity = None
    handle = await bare.launch(bare.spec())
    assert _typed(handle).agent.zone == "us-east1-b"


async def test_a_crash_after_advance_pending_creates_exactly_the_target(
    tmp_path: Path,
) -> None:
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    h.batch.set_state(first.job_name, CANCELLED)

    # Crash one: after release, before the replacement exists.
    h.batch.create_failures = 1
    with pytest.raises(RuntimeError):
        await h.runner.status(handle)
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    resumed = h.runner.read_handle(spec.job_id)
    assert resumed is not None and _typed(resumed).advance_pending is not None

    # Crash two: the local handle is gone; only the database column remains.
    h.runner._handle_path(spec.job_id).unlink()
    rebuilt = RunHandle(job_id=spec.job_id, external_ref=resumed.external_ref)
    handle = await h.runner.status(rebuilt)
    typed = _typed(handle)
    # Zone b has capacity again, but the persisted target is zone c: no re-decision.
    assert len(h.batch.requests) == 2 and h.batch.requests[1].zone == "us-east1-c"
    assert typed.agent.zone == "us-east1-c" and typed.agent.attempt == 1
    assert typed.advance_pending is None
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]


async def test_a_crash_inside_the_reserve_loop_keeps_the_original_clock(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-c", "e2-standard-4")})
    h.reservations.failures = 1  # type: ignore[attr-defined]
    spec = h.spec()
    started = h.now
    handle = await h.runner.submit(spec)
    h.now += timedelta(seconds=100)
    with pytest.raises(RuntimeError):
        await h.runner.status(handle)
    assert h.batch.requests == []

    h.now += timedelta(seconds=100)
    resumed = h.runner.read_handle(spec.job_id)
    assert resumed is not None
    handle = await h.runner.status(resumed)
    typed = _typed(handle)
    assert typed.placement_started_at == started
    [request] = h.batch.requests
    assert request.zone == "us-east1-c"


async def test_budget_expiry_between_candidates_with_no_job_is_capacity_unavailable(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, set(), placement_total_seconds=30)

    def probe_costs_twenty_seconds() -> None:
        h.now += timedelta(seconds=20)

    h.reservations.tick = probe_costs_twenty_seconds  # type: ignore[attr-defined]
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.runner.submit(spec)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_stage == "agent"
    assert handle.failure_reason == "capacity_unavailable"
    assert handle.failure_retryable is True
    assert handle.error is not None and "capacity" in handle.error
    # Two probes fit the budget; the third check refused to insert.
    assert len(h.reservations.attempts) == 2  # type: ignore[attr-defined]
    assert h.batch.requests == [] and h.reservations.held == {}  # type: ignore[attr-defined]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]
    assert obs.ended()[-1] == ("ended", 0, 0, "budget_expired", "capacity_unavailable")
    typed = _typed(handle)
    assert typed.secret_deleted and typed.agent.job_name is None
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.INACTIVE


async def test_a_confirmed_zero_wave_vetoes_creation_at_the_stale_position(
    tmp_path: Path,
) -> None:
    """fpFEQ: the observer's own group-wide sweep just confirmed nothing fits
    anywhere; the runner must not create from this position even though the
    zone here is physically free, or the group queues with no capacity."""
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    obs = RecordingObserver()
    obs.zero_wave_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": "CPUS",
            "headroom": 0.0,
            "limit": 0.0,
            "wave_size": 0,
            "group_size": 3,
        },
    )
    spec = h.spec()
    handle = await h.launch(spec, obs)
    assert h.batch.requests == []
    assert h.reservations.attempts == []  # type: ignore[attr-defined]
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "placement_no_capacity"


async def test_the_total_budget_survives_a_candidate_change(tmp_path: Path) -> None:
    """AE5: expiry at 1800 s cancels, releases, deletes the secret, fails retryably."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle)
    second = _typed(handle).agent
    assert second.zone == "us-east1-c" and second.job_name is not None
    assert _typed(handle).placement_started_at == h.now - timedelta(seconds=700)

    h.batch.set_state(second.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=500)  # 1200 s total; 500 s on this attempt
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 2 and h.batch.cancelled == [first.job_name]

    h.now += timedelta(seconds=600)  # 1800 s total: the ceiling wins over advancing
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING  # cancel requested first
    assert h.batch.cancelled == [first.job_name, second.job_name]
    h.batch.set_state(second.job_name, CANCELLED)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_stage == "agent"
    assert handle.failure_reason == "capacity_unavailable"
    assert handle.failure_retryable is True
    assert h.batch.cancelled == [first.job_name, second.job_name]
    assert len(h.batch.requests) == 2
    assert h.reservations.held == {}  # type: ignore[attr-defined]
    assert h.reservations.released == [first.reservation, second.reservation]  # type: ignore[attr-defined]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]
    typed = _typed(handle)
    assert typed.agent.reservation_state == "released" and typed.advance_pending is None


async def test_a_quota_check_stall_revalidates_before_trusting_the_global_pace(
    tmp_path: Path,
) -> None:
    """fpFEK: the persisted decision is a pre-creation snapshot; a QUOTA_CHECK
    stall must trigger a fresh routine re-check before the runner trusts it
    to suppress every move for another four hours."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    # A paced-but-running wave (a zero wave would veto the create itself: fpFEQ).
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 32.0,
            "limit": 64.0,
            "wave_size": 8,
            "group_size": 50,
        },
    )
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    obs.events.clear()
    await h.runner.status(handle, observer=obs)
    # A routine re-check ran at the current candidate before the stale
    # globally-paced flag was ever trusted.
    started = [e for e in obs.events if e[0] == "started"]
    assert started and started[0][1] == 0


async def test_a_quota_check_stall_recreates_the_same_candidate_with_the_skip_label(
    tmp_path: Path,
) -> None:
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    target = typed.advance_pending
    assert target is not None and target.skip_quota_check is True
    assert (target.candidate_index, target.zone) == (0, "us-east1-b")
    assert h.batch.cancelled == [first.job_name]
    assert obs.ended()[-1] == ("ended", 0, 0, "quota_recreate", "QUOTA_CHECK")

    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    second = h.batch.requests[1]
    assert second.labels["goog-batch-skip-quota-check"] == "true"
    assert second.job_id == batch_job_id(spec.job_id, BatchPhase.AGENT, 1)
    assert second.reservation == first.reservation and second.zone == "us-east1-b"
    assert h.reservations.released == []  # type: ignore[attr-defined]
    assert typed.agent.skip_quota_check and typed.agent.attempt == 1
    assert typed.agent.reservation == first.reservation
    assert typed.agent.reservation_state == "held" and typed.advance_pending is None
    second_name = h.batch._name(second.job_id)

    # The labelled attempt stalls again: that is a real advance to zone c.
    h.batch.set_state(second_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    target = _typed(handle).advance_pending
    assert target is not None and target.zone == "us-east1-c"
    assert target.skip_quota_check is False
    h.batch.set_state(second_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    third = h.batch.requests[2]
    assert (
        third.zone == "us-east1-c" and "goog-batch-skip-quota-check" not in third.labels
    )
    assert typed.agent.attempt == 2 and not typed.agent.skip_quota_check


async def test_a_same_index_zero_wave_vetoes_a_skip_quota_check_recreate(
    tmp_path: Path,
) -> None:
    """Devin (PR 245): the zero-wave veto must also cover the skip-quota-check
    advance branch, or an exhausted region keeps cancel-and-recreate cycling."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    target = _typed(handle).advance_pending
    assert target is not None and target.skip_quota_check is True

    obs.zero_wave_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": "CPUS",
            "headroom": 2.0,
            "limit": 64.0,
            "wave_size": 0,
            "group_size": 3,
        },
    )
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)

    assert len(h.batch.requests) == 1  # no replacement created on a zero wave
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    assert handle.status in (RunStatus.RUNNING, RunStatus.FAILED)
    if handle.status is RunStatus.FAILED:
        assert handle.failure_reason == "placement_no_capacity"


async def test_a_same_index_shape_refresh_is_followed_before_creating(
    tmp_path: Path,
) -> None:
    """frJNI/frL_P: the group's decision kept the candidate but moved to the
    fallback shape; this sibling must launch on that shape, not split the group."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-b", "c2d-standard-4")}
    )
    obs = RecordingObserver()
    obs.started_answer = SettledPlacement(0, "c2d-standard-4", None)
    handle = await h.launch(h.spec(), obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).agent.machine_type == "c2d-standard-4"
    assert [r.machine_type for r in h.batch.requests] == ["c2d-standard-4"]


async def test_a_refresh_to_the_primary_is_followed_after_a_fallback_request(
    tmp_path: Path,
) -> None:
    """frvNr: the worker seeded this job on the fallback, so it arrives requesting
    it; a refresh to the candidate's primary must still be placeable."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-b", "c2d-standard-4")}
    )
    obs = RecordingObserver()
    obs.started_answer = SettledPlacement(0, "e2-standard-4", None)
    handle = await h.launch(h.spec(machine_type="c2d-standard-4"), obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).agent.machine_type == "e2-standard-4"


async def test_an_explicit_request_never_falls_through_to_the_excluded_primary(
    tmp_path: Path,
) -> None:
    """frzvn: without a group refresh, an explicit request and its fallbacks
    exhausted must not launch the candidate's excluded primary."""
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})  # only the primary
    handle = await h.launch(h.spec(machine_type="c2d-standard-4"), RecordingObserver())
    assert h.batch.requests == []
    assert _typed(handle).agent.job_name is None


async def test_a_reshape_to_the_primary_during_the_probe_is_followed(
    tmp_path: Path,
) -> None:
    """fsSK0: the group refreshed to the excluded primary while the reservation
    probe was in flight; the post-probe re-read must rebuild positions for it."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-b", "c2d-standard-4")}
    )
    obs = RecordingObserver()
    obs.current_answer = SettledPlacement(0, "e2-standard-4", None)  # seen post-probe
    handle = await h.launch(h.spec(machine_type="c2d-standard-4"), obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).agent.machine_type == "e2-standard-4"
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-4"]


async def test_a_zero_wave_arriving_during_the_probe_vetoes_the_create(
    tmp_path: Path,
) -> None:
    """frJNU: the post-probe re-read must honour a same-index zero wave too:
    release the fresh hold and never create."""
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    obs = RecordingObserver()
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": "CPUS",
            "headroom": 0.0,
            "limit": 64.0,
            "wave_size": 0,
            "group_size": 3,
        },
    )
    handle = await h.launch(h.spec(), obs)
    assert h.batch.requests == []
    assert len(h.reservations.released) == len(h.reservations.attempts)  # type: ignore[attr-defined]
    assert handle.status in (RunStatus.RUNNING, RunStatus.FAILED)


async def test_an_unoffered_requested_shape_is_refused_not_held(tmp_path: Path) -> None:
    """frGTt: `e2-standard-999999` exhausts the global metric on paper but no zone
    offers it; refuse as a config fault instead of a four-hour quota hold."""
    h = _quota_bound(tmp_path)
    h.capacity.not_offered.add(("us-east1-b", "e2-standard-999999"))
    h.capacity.not_offered.add(("us-east1-b", "e2-standard-4"))  # the fallback too
    h.capacity.project = {GLOBAL_CPUS_METRIC: (32.0, 32.0)}
    handle = await h.launch(
        h.spec(machine_type="e2-standard-999999"), RecordingObserver()
    )
    assert h.batch.requests == []
    assert handle.status is RunStatus.FAILED
    assert handle.error is not None and "not offered" in handle.error


async def test_a_grader_quota_check_stall_revalidates_the_global_pace_live(
    tmp_path: Path,
) -> None:
    """frL_O: the observer ignores grader starts, so a grader stall must re-read
    the live metric; a stale global marker must not suppress its move."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    agent = _typed(handle).agent
    assert agent.job_name is not None
    h.batch.set_state(agent.job_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle, observer=obs)
    grader = _typed(handle).grader
    assert grader is not None and grader.job_name is not None

    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 0.0,
            "limit": 32.0,
            "wave_size": 0,
            "group_size": 3,
        },
    )
    h.capacity.quota[("us-east1", "CPUS")] = (4.0, 4.0)  # regional, not global
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(grader.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).advance_pending is not None  # moved, not held


async def test_a_recovered_global_wait_credits_the_hold_to_the_placement_clock(
    tmp_path: Path,
) -> None:
    """fo2lr: `_adopt()` must clear a carried hold through `_apply_quota_hold`,
    or the pause it covered stays charged against the budget and the job
    created once capacity returns is cancelled on its very first status()."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    assert h.capacity is not None
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)  # no headroom project-wide
    spec = h.spec()
    handle = await h.launch(spec)
    assert h.batch.requests == []
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).agent.quota_held_at == h.now

    # The wave stays paced for far longer than the base placement ceiling.
    h.now += timedelta(seconds=5000)
    h.capacity.project[GLOBAL_CPUS_METRIC] = (64.0, 0.0)  # headroom returns
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert typed.agent.job_name is not None  # a job was finally created
    assert typed.agent.quota_held_at is None
    assert typed.placement_started_at == h.now  # the 5000s pause credited back

    # The brand-new job's very first status() must not see a spent budget.
    h.batch.set_state(typed.agent.job_name, SCHEDULED, at=h.now)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING


async def test_a_globally_paced_quota_stall_waits_instead_of_moving(
    tmp_path: Path,
) -> None:
    """180: CPUS_ALL_REGIONS caps every candidate alike, so cancelling to
    recreate elsewhere only burns a cycle; the stall-mover waits instead."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 32.0,
            "limit": 32.0,
            "wave_size": 8,
            "group_size": 50,
        },
    )
    spec = h.spec()
    handle = await h.launch(spec, obs)
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)  # live: exhausted
    first = _typed(handle).agent
    assert first.job_name is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    assert typed.advance_pending is None
    assert h.batch.cancelled == []
    assert handle.status is RunStatus.RUNNING


async def test_a_regionally_paced_quota_stall_still_recreates_the_same_candidate(
    tmp_path: Path,
) -> None:
    """180: a regional pacer (not global) leaves the existing quota-recreate
    behaviour untouched — only the global cap makes a move pointless."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": "CPUS",
            "headroom": 8.0,
            "limit": 24.0,
            "wave_size": 2,
            "group_size": 6,
        },
    )
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    target = typed.advance_pending
    assert target is not None and target.skip_quota_check is True
    assert h.batch.cancelled == [first.job_name]


def _quota_bound(tmp_path: Path) -> Harness:
    """One zone, one machine type: a quota stall has nowhere to advance to."""
    h = Harness(
        tmp_path,
        settings=_settings(
            reserve_first=True,
            zones=["us-east1-b"],
            fallback_machine_type="e2-standard-4",
        ),
    )
    h.reservations = FakeReservations({("us-east1-b", "e2-standard-4")})  # type: ignore[attr-defined]
    h.batch.reservations = h.reservations  # type: ignore[attr-defined]
    return h


async def test_a_hold_on_our_own_quota_does_not_spend_the_placement_budget(
    tmp_path: Path,
) -> None:
    """Behind the project's CPU cap the job is queued behind its siblings, not
    without capacity: 4 of 23 jobs failed at the 32 vCPU cap (2026-09-04)."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    second_name = h.batch._name(h.batch.requests[1].job_id)

    # The labelled attempt is still quota-held with no zone left to try.
    h.batch.set_state(second_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).agent.quota_held_at == h.now
    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).budget_expired is False
    assert _typed(handle).terminal_status is None

    # Quota frees and the VM runs: the hold is over.
    h.batch.set_state(second_name, RUNNING, at=h.now)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).agent.quota_held_at is None


async def test_releasing_a_quota_hold_advances_the_placement_clock(
    tmp_path: Path,
) -> None:
    """The paused span must be credited back on release, or the whole quota
    wait counts against the budget and the job is cancelled on the spot."""
    h = _quota_bound(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    typed = _typed(handle)
    held = await h.runner._track_quota_hold(typed, ("stalled", "QUOTA_CHECK"), None)
    assert held.agent.quota_held_at == h.now

    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    assert h.runner._budget_expired(held) is False  # its own longer ceiling

    released = await h.runner._track_quota_hold(held, None, None)
    assert released.agent.quota_held_at is None
    assert h.runner._budget_expired(released) is False


async def test_a_quota_hold_has_its_own_longer_ceiling(tmp_path: Path) -> None:
    """A hold on our quota pauses the placement budget but not forever: past
    `quota_hold_total_seconds` the attempt fails as capacity_unavailable."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    second_name = h.batch._name(h.batch.requests[1].job_id)
    h.batch.set_state(second_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).agent.quota_held_at == h.now

    h.now += timedelta(seconds=h.settings.quota_hold_total_seconds + 60)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).budget_expired is True
    h.batch.set_state(second_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "capacity_unavailable"


async def test_a_globally_paced_trial_survives_the_base_placement_timeout(
    tmp_path: Path,
) -> None:
    """180 addendum 2: waiting behind a global pacer is a normal queue, not a
    capacity outage — it must not fail at the base placement timeout."""
    h = _quota_bound(tmp_path)
    obs = RecordingObserver()
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 32.0,
            "limit": 32.0,
            "wave_size": 8,
            "group_size": 50,
        },
    )
    spec = h.spec()
    handle = await h.launch(spec, obs)
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)  # live: exhausted
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(
        first.job_name, SCHEDULED, at=h.now
    )  # queued, no Batch quota text
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).agent.quota_held_at == h.now

    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).budget_expired is False
    assert _typed(handle).terminal_status is None


async def test_a_stale_global_marker_does_not_extend_the_placement_budget(
    tmp_path: Path,
) -> None:
    """frRZd: the stored decision still says globally paced, but the live read
    shows quota recovered; the ordinary placement budget applies."""
    h = _quota_bound(tmp_path)
    h.capacity.project[GLOBAL_CPUS_METRIC] = (400.0, 0.0)  # live: room for the group
    obs = RecordingObserver()
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 0.0,
            "limit": 32.0,
            "wave_size": 8,
            "group_size": 50,
        },
    )
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)  # queued, no quota text
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).agent.quota_held_at is None

    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).budget_expired is True


async def test_partial_global_recovery_keeps_the_quota_hold(tmp_path: Path) -> None:
    """frXXq: room for one VM is not recovery for a group of fifty; every queued
    sibling keeps its hold instead of restarting the placement clock."""
    h = _quota_bound(tmp_path)
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.capacity.project[GLOBAL_CPUS_METRIC] = (36.0, 32.0)  # live: one VM of headroom
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 4.0,
            "limit": 36.0,
            "wave_size": 1,
            "group_size": 50,
        },
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).agent.quota_held_at == h.now

    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).budget_expired is False


async def test_a_globally_paced_grader_phase_also_survives_the_base_timeout(
    tmp_path: Path,
) -> None:
    """180 addendum 2: the grader phase inherits the same quota-paced rule."""
    h = _quota_bound(tmp_path)
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    agent = _typed(handle).agent
    assert agent.job_name is not None
    h.batch.set_state(agent.job_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER and typed.grader is not None
    grader = typed.grader
    assert grader.job_name is not None

    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)  # live: exhausted
    obs.current_answer = SettledPlacement(
        grader.candidate_index or 0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 32.0,
            "limit": 32.0,
            "wave_size": 8,
            "group_size": 50,
        },
    )
    h.batch.set_state(grader.job_name, SCHEDULED, at=h.now)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).grader.quota_held_at == h.now

    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).budget_expired is False


async def test_runtime_state_is_active_while_an_advance_is_pending(
    tmp_path: Path,
) -> None:
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent.job_name
    assert first is not None
    h.batch.set_state(first, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    h.batch.set_state(first, CANCELLED)
    assert h.batch.jobs[first].state == CANCELLED
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.ACTIVE
    # And from the database column alone, on a host that never saw the job.
    h.runner._handle_path(spec.job_id).unlink()
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.INACTIVE
    assert (
        await h.runner.runtime_state(spec.job_id, external_ref=handle.external_ref)
        is RuntimeState.ACTIVE
    )


async def test_cancel_intent_during_an_advance_creates_nothing_and_releases(
    tmp_path: Path,
) -> None:
    """AE2 through the observer: the worker's DB row carries the intent."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    h.batch.set_state(first.job_name, CANCELLED)

    done = await h.runner.status(handle, observer=RecordingObserver(cancel=True))
    assert done.status is RunStatus.CANCELLED
    assert len(h.batch.requests) == 1
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    assert h.reservations.held == {}  # type: ignore[attr-defined]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]
    typed = _typed(done)
    assert typed.advance_pending is None and typed.agent.reservation_state == "released"
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.INACTIVE


async def test_a_pending_advance_still_gets_the_quota_hold_before_it_completes(
    tmp_path: Path,
) -> None:
    """fo2lp: the group becomes globally paced while a stalled job's cancel
    is completing; the resumed advance must see the hold before the CANCELLED
    branch's own budget check, or it expires on the short ceiling instead."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)  # past placement_timeout_seconds (600)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).advance_pending is not None

    # The group's shared decision is now globally paced, and the live read agrees.
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)  # live: exhausted
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 32.0,
            "limit": 32.0,
            "wave_size": 8,
            "group_size": 50,
        },
    )
    h.now += timedelta(seconds=1200)  # total 1900s: past the short ceiling (1800)
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)

    # Held, not expired on the short ceiling (the wave decides when it recreates).
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).budget_expired is False


async def test_cancel_on_a_pending_advance_or_deciding_handle_never_creates(
    tmp_path: Path,
) -> None:
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)  # old job CANCELLATION_IN_PROGRESS

    pending = await h.runner.cancel(handle)
    assert pending.status is RunStatus.RUNNING and len(h.batch.requests) == 1
    assert h.batch.cancelled == [first.job_name]  # not requested twice
    h.batch.set_state(first.job_name, CANCELLED)
    # The database column still says "advance pending, no cancel"; the runner
    # must not complete the advance from it.
    stale = RunHandle(job_id=spec.job_id, external_ref=handle.external_ref)
    h.runner._handle_path(spec.job_id).unlink()
    done = await h.runner.cancel(stale)
    assert done.status is RunStatus.CANCELLED
    assert len(h.batch.requests) == 1
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]

    deciding = _reserving(tmp_path / "deciding", {("us-east1-b", "e2-standard-4")})
    spec2 = deciding.spec()
    handle2 = await deciding.runner.submit(spec2)
    # A hold a crashed loop left behind is found by name and released.
    name = f"{batch_job_id(spec2.job_id, BatchPhase.AGENT)}-res"
    deciding.reservations.held[name] = ("us-east1-b", "e2-standard-4")  # type: ignore[attr-defined]
    done2 = await deciding.runner.cancel(handle2)
    assert done2.status is RunStatus.CANCELLED
    assert deciding.batch.requests == []
    assert deciding.reservations.released == [name]  # type: ignore[attr-defined]
    assert deciding.secrets.deleted == [f"ge-job-{spec2.job_id}"]
    assert await deciding.runner.runtime_state(spec2.job_id) is RuntimeState.INACTIVE


async def test_cancel_intent_between_candidates_aborts_the_reserve_loop(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-c", "e2-standard-4")})

    class CancelAfterFirstProbe(RecordingObserver):
        async def attempt_ended(
            self,
            candidate_index: int,
            attempt: int,
            outcome: str,
            reason_code: str | None,
            *,
            phase: str,
            next_candidate_index: int | None = None,
        ) -> None:
            await super().attempt_ended(
                candidate_index,
                attempt,
                outcome,
                reason_code,
                phase=phase,
                next_candidate_index=next_candidate_index,
            )
            self.cancel = True

    obs = CancelAfterFirstProbe()
    spec = h.spec()
    done = await h.launch(spec, obs)
    assert done.status is RunStatus.CANCELLED
    assert h.batch.requests == [] and h.reservations.held == {}  # type: ignore[attr-defined]
    assert len(h.reservations.attempts) == 1  # type: ignore[attr-defined]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]

    class CancelOnceHeld(RecordingObserver):
        async def attempt_started(
            self,
            candidate_index: int,
            region: str,
            zone: str | None,
            machine_type: str,
            attempt: int,
            *,
            phase: str,
        ) -> None:
            await super().attempt_started(
                candidate_index, region, zone, machine_type, attempt, phase=phase
            )
            self.cancel = zone == "us-east1-c"

    held = _reserving(tmp_path / "held", {("us-east1-c", "e2-standard-4")})
    spec2 = held.spec()
    done2 = await held.launch(spec2, CancelOnceHeld())
    assert done2.status is RunStatus.CANCELLED
    assert held.batch.requests == []
    assert held.reservations.released == [  # type: ignore[attr-defined]
        f"{batch_job_id(spec2.job_id, BatchPhase.AGENT)}-res"
    ]
    assert held.reservations.held == {}  # type: ignore[attr-defined]


async def test_a_bound_running_job_consumes_then_releases_exactly_once(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)
    agent = _typed(handle).agent
    assert agent.job_name is not None and agent.reservation is not None
    h.batch.set_state(agent.job_name, RUNNING)
    h.reservations.consumed[agent.reservation] = 0  # type: ignore[attr-defined]
    handle = await h.runner.status(handle)
    assert (
        _typed(handle).agent.reservation_state == "held"
    )  # RUNNING alone is not proof
    h.reservations.consumed[agent.reservation] = 1  # type: ignore[attr-defined]
    handle = await h.runner.status(handle)
    assert _typed(handle).agent.reservation_state == "consumed"
    probes = h.reservations.in_use_calls  # type: ignore[attr-defined]
    handle = await h.runner.status(handle)
    assert h.reservations.in_use_calls == probes  # type: ignore[attr-defined]
    assert _typed(handle).agent.reservation_state == "consumed"

    h.batch.set_state(agent.job_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert typed.agent.reservation_state == "released"
    assert typed.grader is not None and typed.grader.reservation_state == "held"
    grader_res = typed.grader.reservation
    assert typed.grader.job_name is not None
    h.batch.set_state(typed.grader.job_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.SUCCEEDED
    assert h.reservations.released == [agent.reservation, grader_res]  # type: ignore[attr-defined]
    assert _typed(handle).grader.reservation_state == "released"  # type: ignore[union-attr]


async def test_spot_phases_follow_the_candidate_order_without_reservations(
    tmp_path: Path,
) -> None:
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    h.batch.async_cancel = True
    spec = h.spec(provisioning_model="SPOT")
    handle = await h.launch(spec)
    [request] = h.batch.requests
    assert request.region == "us-east1" and request.zone is None
    assert request.reservation is None and request.provisioning_model == "SPOT"
    assert h.reservations.attempts == []  # type: ignore[attr-defined]
    first = _typed(handle).agent
    assert first.job_name is not None and first.candidate_index == 0

    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    target = _typed(handle).advance_pending
    assert target is not None
    assert (target.candidate_index, target.region, target.zone) == (
        1,
        "us-central1",
        None,
    )
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle)
    second = h.batch.requests[1]
    assert second.region == "us-central1" and second.zone is None
    assert (
        second.subnetwork
        == "regions/us-central1/subnetworks/ge-batch-subnet-us-central1"
    )
    typed = _typed(handle)
    assert typed.agent.candidate_index == 1 and typed.agent.attempt == 1
    assert h.reservations.attempts == []  # type: ignore[attr-defined]


async def test_the_grader_starts_at_the_agents_final_zone_with_a_fresh_budget(
    tmp_path: Path,
) -> None:
    h = _two_regions(tmp_path, {("us-central1-a", "e2-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)
    agent = _typed(handle).agent
    assert agent.region == "us-central1" and agent.job_name is not None
    probes_before = len(h.reservations.attempts)  # type: ignore[attr-defined]

    h.now += timedelta(seconds=1000)
    h.batch.set_state(agent.job_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER and typed.grader is not None
    assert typed.placement_started_at == h.now
    assert typed.grader.candidate_index == 1 and typed.grader.attempt == 0
    grader_request = h.batch.requests[1]
    assert (
        grader_request.region == "us-central1"
        and grader_request.zone == "us-central1-a"
    )
    # One probe, in the agent's zone: region 1 was not re-tried.
    assert h.reservations.attempts[probes_before:] == [  # type: ignore[attr-defined]
        (
            f"{batch_job_id(spec.job_id, BatchPhase.GRADER)}-res",
            "us-central1-a",
            "e2-standard-4",
        )
    ]


async def test_the_grader_leads_with_the_agents_final_zone_not_the_candidates_first(
    tmp_path: Path,
) -> None:
    """Devin r11: an agent that landed in the candidate's second zone hands the
    grader that zone first, not a fresh sweep from the candidate's first zone."""
    h = _two_regions(
        tmp_path, {("us-east1-c", "e2-standard-4"), ("us-central1-a", "e2-standard-4")}
    )
    spec = h.spec()
    handle = await h.launch(spec)
    agent = _typed(handle).agent
    assert (agent.candidate_index, agent.zone) == (0, "us-east1-c")
    assert agent.job_name is not None
    probes_before = len(h.reservations.attempts)  # type: ignore[attr-defined]

    h.batch.set_state(agent.job_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER and typed.grader is not None
    assert typed.grader.zone == "us-east1-c"
    assert h.reservations.attempts[probes_before:] == [  # type: ignore[attr-defined]
        (
            f"{batch_job_id(spec.job_id, BatchPhase.GRADER)}-res",
            "us-east1-c",
            "e2-standard-4",
        )
    ]


async def test_a_denied_capacity_read_fails_the_job_instead_of_queueing_unbound(
    tmp_path: Path,
) -> None:
    """Live 2026-09-03: five jobs queued unbound because the worker lacked
    compute.regions.get. A denial is terminal, named, and creates no Batch job."""

    class Denied(Exception):
        code = 403

    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    assert h.capacity is not None
    h.capacity.raises["us-east1"] = Denied(
        "403 GET .../regions/us-east1: Required 'compute.regions.get' permission"
    )
    spec = h.spec()
    handle = await h.runner.status(await h.runner.submit(spec))
    assert handle.status is RunStatus.FAILED
    assert handle.failure_retryable is False
    assert "compute.regions.get" in (handle.error or "")
    assert h.batch.requests == []
    assert h.reservations.attempts == []  # type: ignore[attr-defined]


async def test_a_malformed_external_ref_probes_unknown_not_inactive(
    tmp_path: Path,
) -> None:
    """Macroscope r1: INACTIVE would let the worker relaunch over a live Batch job."""
    h = Harness(tmp_path)
    assert (
        await h.runner.runtime_state(uuid4(), external_ref="{not json")
        is RuntimeState.UNKNOWN
    )
    assert await h.runner.runtime_state(uuid4()) is RuntimeState.INACTIVE


async def test_a_dropped_zone_moves_to_the_candidates_next_zone_not_the_next_region(
    tmp_path: Path,
) -> None:
    """Macroscope r1: the live position vanished from eligibility (its zone no
    longer offers the type); the same candidate's other zones still come first."""
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    spec = h.spec()
    handle = await h.launch(spec)
    agent = _typed(handle).agent
    assert (agent.candidate_index, agent.zone) == (0, "us-east1-b")
    assert h.capacity is not None
    h.capacity.not_offered.add(("us-east1-b", "e2-standard-4"))
    assert agent.job_name is not None
    h.batch.set_state(agent.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    target = _typed(handle).advance_pending
    assert target is not None
    assert (target.candidate_index, target.zone) == (0, "us-east1-c")


async def test_a_config_fault_while_advancing_cancels_and_fails_the_stalled_job(
    tmp_path: Path,
) -> None:
    """Macroscope r1: the advance path refuses like the initial one, instead of
    raising out of every poll while the Batch job and hold stay live."""

    class Denied(Exception):
        code = 403

    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    spec = h.spec()
    handle = await h.launch(spec)
    agent = _typed(handle).agent
    assert agent.job_name is not None and agent.reservation is not None
    assert h.capacity is not None
    h.capacity.raises["us-east1"] = Denied("Required 'compute.regions.get' permission")
    h.batch.set_state(agent.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_retryable is False
    assert "compute.regions.get" in (handle.error or "")
    assert agent.job_name in h.batch.cancelled
    assert h.reservations.held == {}  # type: ignore[attr-defined]


async def test_the_initiating_runner_follows_the_groups_sized_decision(
    tmp_path: Path,
) -> None:
    """Macroscope r1: the group moved to a later candidate for every sibling; the
    runner that triggered it must land there too, not at its own proposal."""
    h = Harness(tmp_path, settings=_settings(placements=FOUR_REGIONS))
    obs = RecordingObserver()
    obs.answer = 3
    spec = h.spec()
    handle = await h.runner.status(await h.runner.submit(spec), observer=obs)
    agent = _typed(handle).agent
    assert agent.candidate_index == 0 and agent.job_name is not None
    h.batch.set_state(agent.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle, observer=obs)
    target = _typed(handle).advance_pending
    assert target is not None
    assert (target.candidate_index, target.region) == (3, "us-central1")
    assert obs.next_candidates[-1] == 1  # the runner's own proposal was told first


async def test_a_sibling_launching_behind_the_group_follows_it_before_creating(
    tmp_path: Path,
) -> None:
    """Macroscope r4: the group moved after this sibling read its decision; the
    start is validated under the decision lock and no Batch job lands behind it."""
    h = Harness(tmp_path, settings=_settings(placements=FOUR_REGIONS))
    obs = RecordingObserver()
    obs.started_answer = 2
    handle = await h.launch(h.spec(), observer=obs)
    agent = _typed(handle).agent
    assert agent.job_name is not None
    assert (agent.candidate_index, agent.region) == (2, "us-west2")
    assert [e[1] for e in obs.events if e[0] == "started"] == [0, 2]
    assert all("locations/us-east1/" not in job for job in h.batch.jobs)


async def test_an_unclassified_settled_failure_is_not_reported_as_capacity(
    tmp_path: Path,
) -> None:
    """Macroscope r1: no terminal record means the worker classifies, never
    a retryable capacity failure invented on re-read."""
    h = Harness(tmp_path)
    handle = await h.launch(h.spec())
    typed = _typed(handle).model_copy(
        update={"terminal_status": "failed", "terminal_failure": None}
    )
    settled = h.runner._settled(typed)
    assert settled.status is RunStatus.FAILED
    assert settled.failure_reason is None and settled.failure_retryable is None


async def test_a_pending_advance_keeps_cancelling_a_job_that_reached_running(
    tmp_path: Path,
) -> None:
    """Macroscope r2: the cancel is asynchronous; RUNNING before it lands must not
    orphan the durable advance."""
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    agent = _typed(handle).agent
    assert agent.job_name is not None
    h.batch.set_state(agent.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    assert _typed(handle).advance_pending is not None
    assert h.batch.cancelled == [agent.job_name]
    h.batch.set_state(agent.job_name, RUNNING)  # the VM came up before the cancel
    handle = await h.runner.status(handle)
    assert _typed(handle).advance_pending is not None
    assert h.batch.cancelled == [agent.job_name, agent.job_name]


async def test_a_bad_candidate_index_is_refused_before_any_external_write(
    tmp_path: Path,
) -> None:
    """Macroscope r2: no manifest, no secret, no handle for a malformed kwarg."""
    h = Harness(tmp_path)
    spec = h.spec()
    spec = spec.model_copy(
        update={
            "environment_kwargs": {
                **spec.environment_kwargs,
                "placement_candidate_index": "west",
            }
        }
    )
    with pytest.raises(GcpBatchRefused, match="placement_candidate_index"):
        await h.runner.submit(spec)
    assert h.secrets.payloads == {}
    assert h.runner.read_handle(spec.job_id) is None


async def test_a_spot_job_releases_a_hold_a_reserving_predecessor_left(
    tmp_path: Path,
) -> None:
    """Macroscope r2: not reserving now must still not leak the earlier hold."""
    h = _reserving(tmp_path, ALL_TWO_REGION_ZONES)
    spec = h.spec(provisioning_model="SPOT")
    handle = await h.runner.submit(spec)
    name = f"{batch_job_id(spec.job_id, BatchPhase.AGENT, 0)}-res"
    await h.reservations.reserve(name, zone="us-east1-b", machine_type="e2-standard-4")
    assert name in h.reservations.held  # type: ignore[attr-defined]
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert name not in h.reservations.held  # type: ignore[attr-defined]
    assert _typed(handle).agent.reservation is None


async def test_the_budget_expiring_after_a_probe_creates_nothing_and_releases(
    tmp_path: Path,
) -> None:
    """Macroscope r2: gates are re-read after the awaits that precede a create."""
    h = _reserving(tmp_path, ALL_TWO_REGION_ZONES)
    spec = h.spec()
    handle = await h.runner.submit(spec)
    typed = _typed(handle)
    assert typed.placement_started_at is not None
    original_reserve = h.reservations.reserve

    async def reserve_then_expire(*args: object, **kwargs: object) -> object:
        hold = await original_reserve(*args, **kwargs)
        h.now += timedelta(seconds=h.runner._settings.placement_total_seconds + 1)
        return hold

    h.reservations.reserve = reserve_then_expire  # type: ignore[method-assign]
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "capacity_unavailable"
    assert h.batch.requests == []
    assert h.reservations.held == {}  # type: ignore[attr-defined]


async def test_a_quota_recreate_adopted_after_a_crash_keeps_the_prior_hold(
    tmp_path: Path,
) -> None:
    """Macroscope r1: the -r1 job runs under the -r0 hold; adopting it without the
    hold would leave that reservation billing forever."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle)
    before_create = _typed(handle)  # durable skip-quota intent, -r0 hold recorded
    assert before_create.advance_pending is not None
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle)
    after = _typed(handle)
    assert after.agent.attempt == 1 and after.agent.reservation == first.reservation
    # Crash between create and write: the -r1 job exists, the handle does not know.
    h.runner._write_handle(before_create)
    resumed = _typed(await h.runner.status(h.runner.read_handle(spec.job_id)))
    assert len(h.batch.requests) == 2, "adopted, not recreated"
    assert resumed.agent.attempt == 1
    assert resumed.agent.reservation == first.reservation
    assert resumed.agent.reservation_state == "held"


async def test_a_quota_recreate_follows_a_group_that_moved_and_drops_its_hold(
    tmp_path: Path,
) -> None:
    """Greptile r5: the skip-quota target is stale once the group has moved on;
    the -r1 job lands with the group and the kept -r0 hold is released."""
    h = _two_regions(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-central1-a", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    handle = await h.launch(h.spec(), observer=obs)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    assert first.candidate_index == 0
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).advance_pending is not None
    h.batch.set_state(first.job_name, CANCELLED)
    obs.started_answer = 1  # a sibling moved the group meanwhile
    handle = await h.runner.status(handle, observer=obs)
    agent = _typed(handle).agent
    assert (agent.candidate_index, agent.region) == (1, "us-central1")
    assert agent.job_name is not None and "us-central1" in agent.job_name
    assert first.reservation in h.reservations.released  # type: ignore[attr-defined]
    assert agent.reservation not in (None, first.reservation)


async def test_a_left_behind_hold_is_dropped_when_the_group_moved_on(
    tmp_path: Path,
) -> None:
    """Greptile r5: a hold left by a crashed reserve loop sits behind the group."""
    h = _two_regions(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-central1-a", "e2-standard-4")}
    )
    spec = h.spec()
    handle = await h.runner.submit(spec)
    name = f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    h.reservations.held[name] = ("us-east1-b", "e2-standard-4")  # type: ignore[attr-defined]
    obs = RecordingObserver()
    obs.started_answer = 1
    handle = await h.runner.status(handle, observer=obs)
    agent = _typed(handle).agent
    assert (agent.candidate_index, agent.region) == (1, "us-central1")
    assert h.reservations.released == [name]  # type: ignore[attr-defined]
    assert len(h.batch.requests) == 1 and h.batch.requests[0].region == "us-central1"
    assert [e[1] for e in obs.events if e[0] == "started"] == [0, 1]


async def test_no_capacity_still_follows_a_group_that_moved_meanwhile(
    tmp_path: Path,
) -> None:
    """Macroscope r6 / Greptile r7, as amended by 183: no capacity anywhere and
    the group moved on while this sibling reported its start; the refusal is
    still reported at the candidate the group settled on, and no job is created."""
    h = _two_regions(tmp_path, set())
    obs = RecordingObserver()
    obs.started_answer = 1
    handle = await h.launch(h.spec(placement_candidate_index=0), observer=obs)
    assert h.batch.requests == []
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "placement_no_capacity"
    # us-east1 stalls to us-central1 mid-queue, then the fallback re-affirms it.
    assert [e[1] for e in obs.events if e[0] == "started"] == [0, 1, 1]


async def test_the_initiating_runner_takes_the_groups_sized_shape_too(
    tmp_path: Path,
) -> None:
    """Macroscope r6: same candidate, different shape; the group's fitted machine
    type wins over the runner's own proposal."""
    placements = [
        {
            "region": "us-east1",
            "zones": ["us-east1-a"],
            "machine_types": ["e2-standard-4"],
        },
        {
            "region": "us-west1",
            "zones": ["us-west1-a"],
            "subnetwork": "ge-batch-subnet-us-west1",
            "machine_types": ["e2-standard-4", "n2-standard-4"],
        },
    ]
    h = Harness(tmp_path, settings=_settings(placements=placements))
    obs = RecordingObserver()
    obs.answer = SettledPlacement(1, "n2-standard-4")
    handle = await h.runner.status(await h.runner.submit(h.spec()), observer=obs)
    agent = _typed(handle).agent
    assert agent.candidate_index == 0 and agent.job_name is not None
    h.batch.set_state(agent.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle, observer=obs)
    target = _typed(handle).advance_pending
    assert target is not None
    assert (target.candidate_index, target.machine_type) == (1, "n2-standard-4")


async def test_a_group_move_during_the_probe_releases_the_hold_and_follows(
    tmp_path: Path,
) -> None:
    """Macroscope r7: the decision moved while this sibling was reserving; the
    hold it just took is released and the bound create lands with the group."""
    h = _two_regions(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-central1-a", "e2-standard-4")}
    )
    obs = RecordingObserver()
    obs.current_answer = 1  # what the pre-create re-read sees after the probe
    handle = await h.launch(h.spec(), observer=obs)
    agent = _typed(handle).agent
    assert (agent.candidate_index, agent.region) == (1, "us-central1")
    assert agent.reservation is not None and agent.zone == "us-central1-a"
    [request] = h.batch.requests
    assert request.region == "us-central1" and request.reservation == agent.reservation
    assert len(h.reservations.released) == 1  # type: ignore[attr-defined]
    assert "us-east1" not in str(list(h.reservations.held.values()))  # type: ignore[attr-defined]
    assert ("ended", 0, 0, "superseded", None) in obs.events


async def test_a_queued_job_follows_a_group_that_moved_after_its_create(
    tmp_path: Path,
) -> None:
    """Macroscope r8: the create raced a sibling's advance; the next poll cancels
    the queued job, releases its hold and places it with the group."""
    h = _two_regions(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-central1-a", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    handle = await h.launch(h.spec(), observer=obs)
    first = _typed(handle).agent
    assert (first.candidate_index, first.zone) == (0, "us-east1-b")
    assert first.job_name is not None and first.reservation is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    obs.current_answer = 1  # the group moved on right after this create
    handle = await h.runner.status(handle, observer=obs)
    target = _typed(handle).advance_pending
    assert target is not None and target.candidate_index == 1
    assert first.job_name in h.batch.cancelled
    assert ("ended", 0, 0, "superseded", "GROUP_MOVED") in obs.events
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    agent = _typed(handle).agent
    assert (agent.candidate_index, agent.region, agent.attempt) == (1, "us-central1", 1)
    assert first.reservation in h.reservations.released  # type: ignore[attr-defined]
    assert agent.reservation is not None and agent.zone == "us-central1-a"


async def test_a_running_job_is_not_moved_when_the_group_advances(
    tmp_path: Path,
) -> None:
    """Moving a VM that already executes would waste its work; only queued jobs
    follow the decision."""
    h = _two_regions(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-central1-a", "e2-standard-4")}
    )
    obs = RecordingObserver()
    handle = await h.launch(h.spec(), observer=obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, RUNNING, at=h.now)
    obs.current_answer = 1
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).advance_pending is None
    assert first.job_name not in h.batch.cancelled


async def test_runtime_state_from_external_ref_finishes_a_v1_fallback(
    tmp_path: Path,
) -> None:
    """Macroscope r8: recovery without a handle file must not read a cancelled v1
    job with a pending fallback as INACTIVE."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    old = _version_1(handle.external_ref)
    old["fallback_pending"] = True
    h.runner._handle_path(spec.job_id).unlink()
    h.batch.set_state(first, CANCELLED)
    state = await h.runner.runtime_state(spec.job_id, external_ref=json.dumps(old))
    assert state is RuntimeState.ACTIVE


async def test_provider_metadata_carries_placement_for_each_phase(
    tmp_path: Path,
) -> None:
    h = _two_regions(tmp_path, {("us-central1-a", "e2-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)
    payload = h.runner.provider_metadata(spec.job_id)
    assert payload is not None
    agent = payload["phases"]["agent"]
    assert agent["region"] == "us-central1" and agent["candidate_index"] == 1
    assert agent["attempt"] == 0 and agent["reservation_state"] == "held"
    assert payload["placement_attempts"] == 0
    assert payload["placement_started_at"] == h.now.isoformat()
    assert _typed(handle).agent.job_name == agent["job_name"]


async def test_the_runner_exposes_its_capacity_client_for_group_decisions(
    tmp_path: Path,
) -> None:
    """KTD3: the worker sizes a run group's shared placement against live headroom."""
    h = Harness(tmp_path)
    assert await h.runner.capacity_client() is h.capacity
    h.capacity = None
    h.runner._clients = None
    assert await h.runner.capacity_client() is None


# --- review fixes: budget/cancel gates, config faults, phase, v1 attempts ----


async def test_a_left_behind_hold_is_released_when_the_budget_is_already_spent(
    tmp_path: Path,
) -> None:
    """Review #3: the left-behind branch created a job past the ceiling."""
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    handle = await h.runner.submit(spec)
    name = f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    h.reservations.held[name] = ("us-east1-b", "e2-standard-4")  # type: ignore[attr-defined]
    h.now += timedelta(seconds=h.settings.placement_total_seconds)

    obs = RecordingObserver()
    done = await h.runner.status(handle, observer=obs)
    assert done.status is RunStatus.FAILED
    assert done.failure_reason == "capacity_unavailable"
    assert done.failure_retryable is True
    assert h.batch.requests == []
    assert h.reservations.released == [name]  # type: ignore[attr-defined]
    assert h.reservations.held == {}  # type: ignore[attr-defined]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]


async def test_a_cancel_request_releases_a_left_behind_hold_before_terminalising(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    handle = await h.runner.submit(spec)
    name = f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    h.reservations.held[name] = ("us-east1-b", "e2-standard-4")  # type: ignore[attr-defined]

    done = await h.runner.status(handle, observer=RecordingObserver(cancel=True))
    assert done.status is RunStatus.CANCELLED
    assert h.batch.requests == []
    assert h.reservations.released == [name]  # type: ignore[attr-defined]
    assert h.reservations.held == {}  # type: ignore[attr-defined]


def test_preflight_refuses_a_machine_type_with_no_quota_metric_row() -> None:
    """Review #5: `status()` would raise forever on an unmapped family."""
    s = _settings(fallback_machine_type="zz-standard-4")
    kwargs = {"project_id": PROJECT, "region": REGION}
    reasons = preflight_reasons(
        s, task_cas=CasLocation(bucket="b", project=PROJECT), environment_kwargs=kwargs
    )
    assert any("zz" in r and "quota metric" in r for r in reasons)

    chosen = preflight_reasons(
        _settings(),
        task_cas=CasLocation(bucket="b", project=PROJECT),
        environment_kwargs={**kwargs, "machine_type": "e2-standard"},
    )
    assert any("vCPU" in r for r in chosen)
    assert (
        preflight_reasons(
            _settings(),
            task_cas=CasLocation(bucket="b", project=PROJECT),
            environment_kwargs=kwargs,
        )
        == []
    )


async def test_a_placement_config_fault_fails_the_job_instead_of_polling_forever(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.runner.submit(spec)
    # A settings-declared type that never reached preflight's candidate list.
    h.settings.placements[0].machine_types.append("zz-standard-4")

    done = await h.runner.status(handle)
    assert done.status is RunStatus.FAILED
    assert done.failure_stage == "agent" and done.failure_retryable is False
    assert done.failure_reason is not None and "zz" in done.failure_reason
    assert h.batch.requests == []
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]


async def test_a_settled_config_fault_is_re_reported_verbatim_on_every_poll(
    tmp_path: Path,
) -> None:
    """PR210 r2: `_settled` relabelled every no-job failure as retryable capacity."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.runner.submit(spec)
    h.settings.placements[0].machine_types.append("zz-standard-4")

    first = await h.runner.status(handle)
    assert first.status is RunStatus.FAILED and first.failure_retryable is False
    second = await h.runner.status(first)
    assert second.status is RunStatus.FAILED
    assert second.failure_retryable is False
    assert second.failure_stage == first.failure_stage
    assert second.failure_reason == first.failure_reason
    assert second.error == first.error
    assert h.batch.requests == []


async def test_a_settled_budget_expiry_stays_retryable_capacity_on_every_poll(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, set(), placement_total_seconds=30)

    def probe_costs_twenty_seconds() -> None:
        h.now += timedelta(seconds=20)

    h.reservations.tick = probe_costs_twenty_seconds  # type: ignore[attr-defined]
    handle = await h.runner.submit(h.spec())

    first = await h.runner.status(handle)
    assert first.failure_reason == "capacity_unavailable"
    second = await h.runner.status(first)
    assert second.status is RunStatus.FAILED
    assert second.failure_stage == "agent"
    assert second.failure_reason == "capacity_unavailable"
    assert second.failure_retryable is True
    assert second.error == first.error


async def test_a_rehydrated_settled_handle_keeps_its_terminal_failure(
    tmp_path: Path,
) -> None:
    """The record must survive `external_ref` when the worker lost its work dir."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.runner.submit(spec)
    h.settings.placements[0].machine_types.append("zz-standard-4")

    first = await h.runner.status(handle)
    settled = _typed(first).terminal_failure
    assert settled is not None and settled.retryable is False
    assert settled.stage == "agent" and settled.error == first.error
    (h.runner.job_dir(spec.job_id) / "handle.json").unlink()

    rehydrated = await h.runner.status(first)
    assert rehydrated.status is RunStatus.FAILED
    assert rehydrated.failure_retryable is False
    assert rehydrated.failure_reason == first.failure_reason
    assert rehydrated.error == first.error


async def test_a_grader_attempt_reports_its_phase_to_the_observer(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    assert obs.phases == [("started", "agent")]

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    await h.runner.status(handle, observer=obs)
    assert obs.phases[-1] == ("started", "grader")


async def test_a_cross_candidate_stall_reports_stalled_not_stalled_zone(
    tmp_path: Path,
) -> None:
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.candidate_index == 0 and first.zone == "us-east1-b"
    assert first.job_name is not None

    # Zone c of the same candidate is next: a zone outcome, not a region one.
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle, observer=obs)
    assert obs.ended()[-1] == ("ended", 0, 0, "stalled_zone", "placement_timeout")
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    second = _typed(handle).agent
    assert second.zone == "us-east1-c" and second.job_name is not None

    # Candidate 0 is now spent; the next target is us-central1: a region stall.
    h.batch.set_state(second.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    await h.runner.status(handle, observer=obs)
    assert obs.ended()[-1] == ("ended", 0, 1, "stalled", "placement_timeout")
    assert obs.phases[-1] == ("ended", "agent")


async def test_a_version_1_handle_reads_its_attempt_from_the_job_name(
    tmp_path: Path,
) -> None:
    """Review #1: v1 counted retries only in the `-rN` suffix."""
    h = Harness(tmp_path)
    spec = h.spec()
    live = await h.launch(spec)
    old = _version_1(live.external_ref)
    agent = old["agent"]
    assert isinstance(agent, dict)
    agent["job_name"] = (
        f"projects/{PROJECT}/locations/{REGION}/jobs/"
        f"{batch_job_id(spec.job_id, BatchPhase.AGENT, 1)}"
    )
    h.runner._handle_path(spec.job_id).write_text(json.dumps(old))

    typed = h.runner.read_typed_handle(spec.job_id)
    assert typed is not None
    assert typed.agent.attempt == 1
    assert batch_job_id(
        spec.job_id, BatchPhase.AGENT, typed.agent.attempt + 1
    ).endswith("-r2")


async def test_a_crash_between_create_and_write_adopts_the_job_not_a_twin(
    tmp_path: Path,
) -> None:
    """Devin r3: a Spot create that returned before the handle write is adopted."""
    from ge_core.gcp_batch.handle import AdvanceTarget, PhaseRecord
    from ge_core.gcp_batch.placement import PlacementCandidate

    two = _settings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                subnetwork="ge-batch-subnet",
                machine_types=["e2-standard-4"],
            ),
            PlacementCandidate(
                region="us-east4",
                zones=["us-east4-a"],
                subnetwork="ge-batch-subnet-us-east4",
                machine_types=["e2-standard-4"],
            ),
        ]
    )
    h = Harness(tmp_path, settings=two)
    spec = h.spec(dataset="apex-agents", provisioning_model="SPOT")
    handle = await h.launch(spec)
    created = _typed(handle)
    assert created.agent.job_name is not None and len(h.batch.requests) == 1

    # Rewind the handle to the instant before create_job returned: the intent
    # is durable, the job name is not.
    pre = created.model_copy(
        update={
            "agent": PhaseRecord(attempt=created.agent.attempt),
            "advance_pending": AdvanceTarget(
                candidate_index=0,
                region="us-east1",
                zone=None,
                machine_type="e2-standard-4",
            ),
        }
    )
    h.runner._write_handle(pre)
    # Region 0 now has no headroom, so a re-decision would pick us-east4.
    h.capacity.quota[("us-east1", "CPUS")] = (8.0, 8.0)

    resumed = await h.runner.status(h.runner.read_handle(spec.job_id))
    typed = _typed(resumed)
    assert len(h.batch.requests) == 1, "no second paid job"
    assert typed.agent.job_name == created.agent.job_name
    assert typed.agent.region == "us-east1" and typed.advance_pending is None


async def test_a_zoneless_candidate_places_region_level_after_quota(
    tmp_path: Path,
) -> None:
    """Devin r3: an empty zones list means region-level placement, not exclusion."""
    from ge_core.gcp_batch.placement import PlacementCandidate

    zoneless = _settings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=[],
                subnetwork="ge-batch-subnet",
                machine_types=["e2-standard-4"],
            )
        ]
    )
    h = Harness(tmp_path, settings=zoneless)
    handle = await h.launch(h.spec())
    typed = _typed(handle)
    assert typed.agent.job_name is not None
    assert h.batch.requests[0].zone is None and h.batch.requests[0].reservation is None
    assert typed.agent.region == "us-east1" and typed.agent.reservation is None


def test_preflight_accepts_shared_core_machine_types() -> None:
    """Devin r4: e2-micro is a valid Batch shape and must not be refused at submit."""
    from ge_core.adapters.gcp_batch_runner import _machine_type_reasons

    assert _machine_type_reasons(_settings(), {"machine_type": "e2-micro"}) == []
    assert _machine_type_reasons(_settings(), {"machine_type": "e2-standard"}) != []


async def test_candidate_machine_preferences_lead_without_a_job_override(
    tmp_path: Path,
) -> None:
    """Devin r5: a candidate leads with its own machine type unless the job chose."""
    from ge_core.gcp_batch.placement import PlacementCandidate

    two = _settings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                subnetwork="ge-batch-subnet",
                machine_types=["n2-standard-4", "e2-standard-4"],
            ),
            PlacementCandidate(
                region="us-east4",
                zones=["us-east4-a"],
                subnetwork="ge-batch-subnet-us-east4",
                machine_types=["c2-standard-4"],
            ),
        ]
    )
    h = Harness(tmp_path, settings=two)
    h.reservations = FakeReservations(
        {
            ("us-east1-b", "n2-standard-4"),
            ("us-east1-b", "e2-standard-4"),
            ("us-east4-a", "c2-standard-4"),
        }
    )
    h.batch = FakeBatch(h.reservations)
    handle = await h.launch(h.spec())
    assert _typed(handle).agent.machine_type == "n2-standard-4"

    chosen = await h.launch(h.spec(machine_type="e2-standard-4"))
    assert _typed(chosen).agent.machine_type == "e2-standard-4"


def test_preflight_checks_every_candidate_fallback_type() -> None:
    """Devin r6: an invalid fallback in an explicit candidate is refused at submit."""
    from ge_core.adapters.gcp_batch_runner import _machine_type_reasons
    from ge_core.gcp_batch.placement import PlacementCandidate

    s = _settings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                machine_types=["e2-standard-4", "zz-standard-4"],
            )
        ]
    )
    reasons = _machine_type_reasons(s, {"machine_type": "e2-standard-4"})
    assert any("zz" in r for r in reasons)


async def _expiring_live_job(tmp_path: Path) -> tuple[Harness, RunHandle, str]:
    """A live SCHEDULED job whose placement budget has just expired."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    job = _typed(handle).agent.job_name
    assert job is not None
    h.batch.set_state(job, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=1900)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING and h.batch.cancelled == [job]
    return h, handle, job


async def test_budget_expiry_outranks_a_job_that_starts_running(tmp_path: Path) -> None:
    """Devin r8: RUNNING after the cancel request keeps cancelling, never grades."""
    h, handle, job = await _expiring_live_job(tmp_path)
    h.batch.set_state(job, RUNNING)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert h.batch.cancelled == [job, job]  # re-requested, idempotent
    assert _typed(handle).grader is None
    h.batch.set_state(job, CANCELLED)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "capacity_unavailable"


async def test_budget_expiry_settles_a_racing_terminal_as_capacity(
    tmp_path: Path,
) -> None:
    """Devin r8: SUCCEEDED or FAILED after expiry still settles as capacity."""
    for terminal in (SUCCEEDED, FAILED):
        h, handle, job = await _expiring_live_job(tmp_path / terminal.lower())
        h.batch.set_state(job, terminal)
        handle = await h.runner.status(handle)
        assert handle.status is RunStatus.FAILED
        assert handle.failure_reason == "capacity_unavailable"
        assert handle.failure_retryable is True


async def test_an_explicit_cancel_during_budget_cancellation_wins(
    tmp_path: Path,
) -> None:
    """Devin r8: the user's cancel outranks the capacity classification."""
    h, handle, job = await _expiring_live_job(tmp_path)
    h.batch.set_state(job, CANCELLATION_IN_PROGRESS)
    handle = await h.runner.cancel(handle)
    h.batch.set_state(job, CANCELLED)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.CANCELLED
    assert handle.failure_reason is None


async def test_a_tagged_runner_image_is_resolved_to_its_digest_at_launch(
    tmp_path: Path,
) -> None:
    """No digest is pinned in settings (principal, 2026-09-03): the tag is
    asked of the registry at every launch and the VM runs what it answered."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages("sha256:" + "e" * 64)
    handle = await h.launch(h.spec())

    assert handle.status is RunStatus.RUNNING
    [request] = h.batch.requests
    expected = "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "e" * 64
    assert request.image == expected
    assert request.plain_env["GE_RUNNER_IMAGE"] == expected
    # 187: submit preflights the tag once more before the phase resolves it.
    assert h.images.asked and set(h.images.asked) == {tag}


async def test_an_absent_manifest_schema_label_proceeds_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """187: a pre-187 image carries no label; the launch fails open, once."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages("sha256:" + "e" * 64, schema_hash=None)

    with caplog.at_level("WARNING"):
        handle = await h.launch(h.spec())

    assert handle.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 1
    assert any("no ge.manifest_schema label" in r.message for r in caplog.records)


async def test_a_stale_manifest_schema_label_refuses_the_submit(
    tmp_path: Path,
) -> None:
    """187: an older image is refused before a manifest or Batch job exists."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages("sha256:" + "e" * 64, schema_hash="stale-hash")
    spec = h.spec()

    with pytest.raises(GcpBatchRefused, match="different manifest schema") as excinfo:
        await h.runner.submit(spec)

    message = str(excinfo.value)
    assert "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "e" * 64 in message
    assert "GE_BATCH_REGISTRY=us-east1-docker.pkg.dev/proj/ge" in message
    assert "DOCKER_HOST=ssh://beast make build-batch-runner" in message
    assert h.batch.requests == []
    for phase in (BatchPhase.AGENT, BatchPhase.GRADER):
        assert not await h.named.exists(manifest_object(spec.job_id, phase))


async def test_a_stale_manifest_schema_label_fails_the_grader_phase(
    tmp_path: Path,
) -> None:
    """187: the tag can move between phases; a stale image is refused at every
    phase's image resolution, not only at submit."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages("sha256:" + "e" * 64, schema_hash=manifest_schema_hash())
    spec = h.spec()
    handle = await h.launch(spec)
    assert handle.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 1
    agent = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(agent, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    created_before = len(h.batch.requests)

    h.images.schema_hash = "stale-hash"
    handle = await h.runner.status(handle)

    assert handle.status is RunStatus.FAILED
    assert handle.error is not None and "different manifest schema" in handle.error
    assert len(h.batch.requests) == created_before
    grader = _typed(handle).grader
    assert grader is None or grader.job_name is None
    # Devin (PR 252): the diagnostic must survive later polls of the settled handle.
    again = await h.runner.status(handle)
    assert again.status is RunStatus.FAILED
    assert again.error is not None and "different manifest schema" in again.error
    assert again.failure_reason == "runner_image_stale"
    assert again.failure_retryable is False


async def test_runner_image_provenance_labels_are_surfaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """233a: labels are read and exposed, never a launch gate."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.build_info.worker_source_commit",
        lambda: "abc1234",
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages(
        "sha256:" + "e" * 64,
        labels={
            SOURCE_COMMIT_LABEL: "abc1234",
            SOURCE_BRANCH_LABEL: "main",
            BUILT_AT_LABEL: "2026-09-09T00:00:00Z",
        },
    )

    handle = await h.launch(h.spec())

    assert handle.status is RunStatus.RUNNING
    assert h.runner.runner_image_info == {
        "digest": "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "e" * 64,
        "source_commit": "abc1234",
        "source_branch": "main",
        "built_at": "2026-09-09T00:00:00Z",
        # 233c: no `ge.runner_contract` label on this fixture -- tolerated.
        "contract_mismatch": None,
    }


async def test_a_non_ancestor_source_commit_warns_naming_both_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """233a rescope: never a refusal -- a non-ancestor image still launches."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.build_info.worker_source_commit",
        lambda: "aaaaaaa",
    )
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.build_info.is_ancestor",
        lambda *a, **k: False,
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages("sha256:" + "e" * 64, labels={SOURCE_COMMIT_LABEL: "bbbbbbb"})

    with caplog.at_level("WARNING"):
        handle = await h.launch(h.spec())

    assert handle.status is RunStatus.RUNNING
    warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert any("bbbbbbb" in m and "aaaaaaa" in m for m in warnings)


async def test_missing_source_commit_label_is_tolerated_silently(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """233a: a pre-233a image (no label) launches clean, no warning at all."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages("sha256:" + "e" * 64, labels={})

    with caplog.at_level("WARNING"):
        handle = await h.launch(h.spec())

    assert handle.status is RunStatus.RUNNING
    assert h.runner.runner_image_info is not None
    assert h.runner.runner_image_info["source_commit"] is None
    assert not any(
        "not an ancestor" in r.message
        for r in caplog.records
        if r.levelname == "WARNING"
    )


@pytest.mark.parametrize(
    "malformed_commit",
    [12345670, ["abc1234"], "abc123\x00"],
    ids=["int", "list", "nul-byte"],
)
async def test_a_malformed_source_commit_label_never_raises(
    tmp_path: Path, malformed_commit: object
) -> None:
    """233a review round 3 #2: a syntactically valid config whose
    ge.source_commit is the wrong type or contains a NUL must not escape
    the awaited provenance probe -- it is treated as unreadable and
    launch continues."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages(
        "sha256:" + "e" * 64, labels={SOURCE_COMMIT_LABEL: malformed_commit}
    )

    handle = await h.launch(h.spec())  # must not raise

    assert handle.status is RunStatus.RUNNING
    assert h.runner.runner_image_info is not None
    assert h.runner.runner_image_info["source_commit"] is None


async def test_the_provenance_info_line_is_logged_once_per_digest(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """233a: the INFO line does not repeat on every phase's own resolution."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages("sha256:" + "e" * 64, labels={SOURCE_COMMIT_LABEL: "abc1234"})
    spec = h.spec()

    with caplog.at_level("INFO"):
        await h.launch(spec)
        agent = h.job_name(spec.job_id, BatchPhase.AGENT)
        h.batch.set_state(agent, SUCCEEDED)
        await h.ship_done(spec.job_id, BatchPhase.AGENT)

    info_lines = [
        r.message
        for r in caplog.records
        if r.levelname == "INFO" and "built from" in r.message
    ]
    assert len(info_lines) == 1


async def test_runner_image_info_is_replaced_not_stale_on_a_new_digest(
    tmp_path: Path,
) -> None:
    """233a review round 3 #1: when the mutable tag resolves to a new digest
    and its schema-label read fails, `runner_image_info` must describe the
    new digest (provenance unknown), never the previous one's stale data."""
    from ge_core.gcp_batch.registry import ImageResolveError

    class MutableImages(FakeImages):
        """The runner caches its `GcpBatchClients` (and this images object)
        for its own lifetime, so the digest/failure mode must flip in
        place -- swapping in a whole new `h.images` would go unseen."""

        def __init__(self, digest: str) -> None:
            super().__init__(digest)
            self.fail_schema = False

        async def manifest_schema_hash_for(self, reference: str) -> str | None:
            if self.fail_schema:
                raise ImageResolveError("registry unreachable")
            return self.schema_hash

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = MutableImages("sha256:" + "a" * 64)
    h.images.schema_hash = manifest_schema_hash()
    h.images.labels = {SOURCE_COMMIT_LABEL: "abc1234"}

    digest_a = await h.runner._runner_image()
    assert h.runner.runner_image_info is not None
    assert h.runner.runner_image_info["digest"] == digest_a
    assert h.runner.runner_image_info["source_commit"] == "abc1234"

    h.images.digest = "sha256:" + "b" * 64
    h.images.fail_schema = True
    h.images.labels = {SOURCE_COMMIT_LABEL: "bbbbbbb"}

    digest_b = await h.runner._runner_image()

    assert digest_a != digest_b
    assert h.runner.runner_image_info["digest"] == digest_b
    assert h.runner.runner_image_info["source_commit"] is None


async def test_a_schema_read_failure_skips_the_redundant_provenance_read(
    tmp_path: Path,
) -> None:
    """233a review #3: a registry outage during the schema check must not
    trigger a second, separately-failing provenance fetch in the same
    `_runner_image()` call."""
    from ge_core.gcp_batch.registry import ImageResolveError

    class OutageImages(FakeImages):
        def __init__(self, digest: str) -> None:
            super().__init__(digest)
            self.schema_calls = 0

        async def manifest_schema_hash_for(self, reference: str) -> str | None:
            self.schema_calls += 1
            raise ImageResolveError("registry unreachable")

        async def labels_for(self, reference: str) -> dict[str, str]:
            raise AssertionError(
                "provenance read must be skipped after a schema read failure"
            )

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = OutageImages("sha256:" + "e" * 64)

    digest = await h.runner._runner_image()  # a single call, in isolation

    assert digest == f"{tag.rsplit(':', 1)[0]}@sha256:" + "e" * 64
    assert h.images.schema_calls == 1  # exactly one attempt for this call


async def test_the_non_ancestor_warning_is_logged_once_per_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """233a review #3: only the INFO line was gated per digest before; the
    WARNING must be too, or every phase's own resolution floods the log."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.build_info.worker_source_commit",
        lambda: "aaaaaaa",
    )
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.build_info.is_ancestor",
        lambda *a, **k: False,
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages("sha256:" + "e" * 64, labels={SOURCE_COMMIT_LABEL: "bbbbbbb"})
    spec = h.spec()

    with caplog.at_level("WARNING"):
        await h.launch(spec)  # 1st _runner_image() call: submit preflight + create
        agent = h.job_name(spec.job_id, BatchPhase.AGENT)
        h.batch.set_state(agent, SUCCEEDED)
        await h.ship_done(spec.job_id, BatchPhase.AGENT)  # 2nd: grader's own resolve

    warnings = [
        r.message
        for r in caplog.records
        if r.levelname == "WARNING" and "not an ancestor" in r.message
    ]
    assert len(warnings) == 1


async def test_provenance_probes_run_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """233a review #5: `subprocess.run` must never execute directly on the
    event loop thread -- asyncio.to_thread dispatches the git probes."""
    import subprocess
    import threading

    from ge_core import build_info

    main_thread = threading.get_ident()
    off_loop_calls: list[int] = []

    def guarded_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
        if threading.get_ident() == main_thread:
            raise AssertionError("subprocess.run called on the event loop thread")
        off_loop_calls.append(threading.get_ident())
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr("ge_core.build_info.subprocess.run", guarded_run)
    monkeypatch.delenv("GE_SOURCE_COMMIT", raising=False)
    build_info.clear_caches()

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages("sha256:" + "e" * 64, labels={SOURCE_COMMIT_LABEL: "abc1234"})

    handle = await h.launch(h.spec())

    assert handle.status is RunStatus.RUNNING
    assert off_loop_calls  # the probe ran, just never on the loop thread


async def test_the_egress_sidecar_is_staged_under_harbors_name(tmp_path: Path) -> None:
    """A no-network verifier makes Harbor look for its content-addressed sidecar
    image; the VM stages our registry build under that exact name first."""
    from ge_core.gcp_batch.egress import sidecar_local_name

    sidecar = "us-east1-docker.pkg.dev/proj/ge/harbor-egress-sidecar:main"
    h = Harness(tmp_path, settings=_settings(egress_sidecar_image=sidecar))
    h.images = FakeImages("sha256:" + "e" * 64)
    task_image = "us-east1-docker.pkg.dev/proj/ge/task-env@sha256:" + "a" * 64
    spec = h.spec(images={"task-env:1": task_image})
    await h.launch(spec)

    for phase in (BatchPhase.AGENT, BatchPhase.GRADER):
        manifest = PhaseManifest.model_validate_json(
            await h.named.read(manifest_object(spec.job_id, phase))
        )
        assert manifest.images["task-env:1"] == task_image
        assert manifest.images[sidecar_local_name()] == (
            "us-east1-docker.pkg.dev/proj/ge/harbor-egress-sidecar@sha256:" + "e" * 64
        )
    assert sidecar in h.images.asked


async def test_sandbox_images_may_not_override_the_platform_sidecar(
    tmp_path: Path,
) -> None:
    """A task-controlled images entry keyed by the sidecar's reserved local
    name would otherwise overwrite Harbor's trusted egress-control image."""
    from ge_core.gcp_batch.egress import sidecar_local_name

    sidecar = "us-east1-docker.pkg.dev/proj/ge/harbor-egress-sidecar:main"
    h = Harness(tmp_path, settings=_settings(egress_sidecar_image=sidecar))
    h.images = FakeImages("sha256:" + "e" * 64)
    evil = "us-east1-docker.pkg.dev/proj/ge/evil@sha256:" + "b" * 64
    spec = h.spec(images={sidecar_local_name(): evil})

    with pytest.raises(GcpBatchRefused, match="platform image"):
        await h.launch(spec)
    assert h.batch.requests == []


async def test_sandbox_images_may_not_alias_the_platform_sidecar(
    tmp_path: Path,
) -> None:
    """A Docker alias of the sidecar's reserved name (`library/` or
    `docker.io/library/` prefix) must not evade the collision guard."""
    from ge_core.gcp_batch.egress import sidecar_local_name

    sidecar = "us-east1-docker.pkg.dev/proj/ge/harbor-egress-sidecar:main"
    h = Harness(tmp_path, settings=_settings(egress_sidecar_image=sidecar))
    h.images = FakeImages("sha256:" + "e" * 64)
    evil = "us-east1-docker.pkg.dev/proj/ge/evil@sha256:" + "b" * 64
    alias = "library/" + sidecar_local_name()
    spec = h.spec(images={alias: evil})

    with pytest.raises(GcpBatchRefused, match="platform image"):
        await h.launch(spec)
    assert h.batch.requests == []


async def test_sandbox_images_may_not_claim_the_sidecar_name_when_unstaged(
    tmp_path: Path,
) -> None:
    """With no `egress_sidecar_image` configured, `_platform_images` reserves
    nothing on its own; the sidecar's local name must still be refused."""
    from ge_core.gcp_batch.egress import sidecar_local_name

    h = Harness(tmp_path, settings=_settings())
    h.images = FakeImages("sha256:" + "e" * 64)
    evil = "us-east1-docker.pkg.dev/proj/ge/evil@sha256:" + "b" * 64
    spec = h.spec(images={sidecar_local_name(): evil})

    with pytest.raises(GcpBatchRefused, match="platform image"):
        await h.launch(spec)
    assert h.batch.requests == []


async def test_an_unresolved_sidecar_tag_refuses_the_submit(tmp_path: Path) -> None:
    """Without the staged sidecar Harbor would build it from Docker Hub on the
    VM; a tag the registry will not resolve refuses the launch instead."""
    from ge_core.gcp_batch.registry import ImageResolveError

    class Refusing:
        async def digest_for(self, reference: str) -> str:
            raise ImageResolveError(f"{reference}: registry answered 403")

    h = Harness(
        tmp_path,
        settings=_settings(
            egress_sidecar_image="us-east1-docker.pkg.dev/proj/ge/harbor-egress-sidecar:main"
        ),
    )
    h.images = Refusing()
    with pytest.raises(GcpBatchRefused, match="egress sidecar image"):
        await h.launch(h.spec())
    assert h.batch.requests == []


async def test_a_bare_valueerror_from_split_reference_still_launches_by_tag(
    tmp_path: Path,
) -> None:
    """`split_reference` raises a plain `ValueError` (not `ImageResolveError`)
    for a malformed reference; that must degrade to the tag too."""

    class Malformed:
        async def digest_for(self, reference: str) -> str:
            raise ValueError(f"reference {reference!r} has no tag")

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = Malformed()  # type: ignore[assignment]
    handle = await h.launch(h.spec())

    assert handle.status is RunStatus.RUNNING
    [request] = h.batch.requests
    assert request.image == tag


async def test_a_bare_valueerror_from_the_sidecar_lookup_refuses_the_submit(
    tmp_path: Path,
) -> None:
    """A plain `ValueError` resolving the sidecar image must still end in
    `GcpBatchRefused`, not escape `submit` uncaught."""

    class Malformed:
        async def digest_for(self, reference: str) -> str:
            raise ValueError(f"reference {reference!r} has no tag")

    h = Harness(
        tmp_path,
        settings=_settings(
            egress_sidecar_image="us-east1-docker.pkg.dev/proj/ge/harbor-egress-sidecar:main"
        ),
    )
    h.images = Malformed()
    with pytest.raises(GcpBatchRefused, match="egress sidecar image"):
        await h.launch(h.spec())
    assert h.batch.requests == []


def test_regrade_reference_parses_an_algorithm_prefixed_digest() -> None:
    """Production references are `cas:sha256:<hex>:<job_id>`; splitting at the
    first colon misread them and sent every regrade down the agent path (PR 244)."""
    from ge_core.adapters.gcp_batch_runner import _foreign_regrade_reference

    job_id = uuid4()
    reference = _foreign_regrade_reference(
        {"source_jobs": [{"type": "cas", "path": f"cas:sha256:{'c' * 64}:{job_id}"}]}
    )
    assert reference is not None
    assert reference.source_output_digest == f"sha256:{'c' * 64}"
    assert reference.source_job_id == job_id


def test_regrade_reference_ignores_malformed_source_jobs() -> None:
    """A string, mapping, or non-mapping entry must reach Harbor's validation,
    not raise AttributeError at submit (PR 244)."""
    from ge_core.adapters.gcp_batch_runner import _foreign_regrade_reference

    assert _foreign_regrade_reference({"source_jobs": "cas:abc:def"}) is None
    assert _foreign_regrade_reference({"source_jobs": {"path": "cas:a:b"}}) is None
    assert _foreign_regrade_reference({"source_jobs": ["cas:a:b", 7, None]}) is None
    assert (
        _foreign_regrade_reference({"source_jobs": [{"path": "cas:onlydigest"}]})
        is None
    )


def test_the_rebuild_hint_strips_a_digest_reference_to_its_registry() -> None:
    """`GE_BATCH_REGISTRY` must be `host/project/repo` for a digest-pinned runner
    image too, or the hint rebuilds into a nonsense repository (Codex, PR 252)."""
    from ge_core.adapters.gcp_batch_runner import _registry_hint

    digest = "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "e" * 64
    assert _registry_hint(digest) == "us-east1-docker.pkg.dev/proj/ge"
    assert (
        _registry_hint("us-east1-docker.pkg.dev/proj/ge/batch-runner:main")
        == "us-east1-docker.pkg.dev/proj/ge"
    )


async def test_an_unresolved_tag_skips_the_schema_check_and_launches_the_tag(
    tmp_path: Path,
) -> None:
    """CodeRabbit (PR 252): when the tag lookup fails the launch uses the tag,
    so the label must not be checked against a digest Batch will not run."""
    from ge_core.gcp_batch.registry import ImageResolveError

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))

    class LookupFails(FakeImages):
        async def digest_for(self, reference: str) -> str:
            self.asked.append(reference)
            raise ImageResolveError("registry answered 403")

        async def manifest_schema_hash_for(self, reference: str) -> str | None:
            raise AssertionError(f"label checked for unresolved {reference}")

    h.images = LookupFails("sha256:" + "e" * 64, schema_hash="stale-hash")
    spec = h.spec()
    handle = await h.launch(spec)
    assert handle.status is RunStatus.RUNNING
    [request] = h.batch.requests
    assert request.image == tag


async def test_a_digest_pinned_runner_image_hint_says_to_repoint_the_setting(
    tmp_path: Path,
) -> None:
    """Codex (PR 252): rebuilding pushes a tag; a pinned digest stays stale until
    the operator updates GE_GCPBATCH__RUNNER_IMAGE, so the hint must say so."""
    pinned = "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "e" * 64
    h = Harness(tmp_path, settings=_settings(runner_image=pinned))
    h.images = FakeImages("sha256:" + "e" * 64, schema_hash="stale-hash")

    with pytest.raises(GcpBatchRefused, match="different manifest schema") as excinfo:
        await h.runner.submit(h.spec())

    assert "GE_GCPBATCH__RUNNER_IMAGE" in str(excinfo.value)


async def test_contract_reason_surfaces_a_behind_contract_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """233c: a differing `ge.runner_contract` label surfaces through
    `contract_reason()`, never a launch refusal."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(WORKER_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages(
        "sha256:" + "e" * 64,
        schema_hash=manifest_schema_hash(),
        labels=_image_labels(IMAGE_PIN),
    )

    reason = await h.runner.contract_reason()

    assert reason is not None
    assert "runner_image_behind_contract" in reason
    assert _contract_for(IMAGE_PIN) in reason
    assert _contract_for(WORKER_PIN) in reason


async def test_contract_reason_is_none_on_a_matching_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(SAME_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages(
        "sha256:" + "e" * 64,
        schema_hash=manifest_schema_hash(),
        labels=_image_labels(SAME_PIN),
    )

    assert await h.runner.contract_reason() is None


async def test_schema_mismatch_requests_a_rebuild_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An incompatible manifest must enter the same rebuild gate as runtime drift."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(WORKER_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages("sha256:" + "e" * 64, schema_hash="stale-hash")

    reason = await h.runner.contract_reason()

    assert reason is not None
    assert reason.startswith("runner_image_behind_contract:")
    assert "stale-hash" in reason
    assert manifest_schema_hash() in reason
    with pytest.raises(GcpBatchRefused, match="different manifest schema"):
        await h.runner.submit(h.spec())


async def test_contract_reason_is_cached_within_the_ttl_and_refreshes_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """233c: a readiness poll must not add a registry round trip per call."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner._monotonic", lambda: clock["now"]
    )
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(WORKER_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))

    class CountingImages(FakeImages):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            self.label_reads = 0

        async def labels_for(self, reference: str) -> dict[str, str]:
            self.label_reads += 1
            return self.labels

    h.images = CountingImages(
        "sha256:" + "e" * 64,
        schema_hash=manifest_schema_hash(),
        labels=_image_labels(IMAGE_PIN),
    )

    for _ in range(3):
        await h.runner.contract_reason()
    assert len(h.images.asked) == 1
    assert h.images.label_reads == 1

    clock["now"] += 61.0
    await h.runner.contract_reason()
    assert len(h.images.asked) == 2
    assert h.images.label_reads == 2


async def test_contract_reason_resets_on_a_new_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """233a review round 3 #1's rule applies to `contract_mismatch` too --
    a resolved digest change must not carry a stale reason forward."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(WORKER_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages(
        "sha256:" + "a" * 64,
        schema_hash=manifest_schema_hash(),
        labels=_image_labels(IMAGE_PIN),
    )
    reason = await h.runner.contract_reason()
    assert reason is not None

    h.runner._contract_reason_cache = None  # force a fresh resolve
    h.images.digest = "sha256:" + "b" * 64
    h.images.labels = _image_labels(WORKER_PIN)

    reason = await h.runner.contract_reason()
    assert reason is None
    assert h.runner.runner_image_info is not None
    assert h.runner.runner_image_info["contract_mismatch"] is None


async def test_reset_contract_cache_forces_a_fresh_registry_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """233c-2: a successful runner-image build must flip readiness without a
    worker restart -- `reset_contract_cache()` is what the build poller calls."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(WORKER_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages(
        "sha256:" + "a" * 64,
        schema_hash=manifest_schema_hash(),
        labels=_image_labels(IMAGE_PIN),
    )
    assert await h.runner.contract_reason() is not None
    reads_before = len(h.images.asked)

    h.images.labels = _image_labels(WORKER_PIN)
    assert await h.runner.contract_reason() is not None  # still cached, stale

    h.runner.reset_contract_cache()
    assert await h.runner.contract_reason() is None  # re-read, now matches
    assert len(h.images.asked) == reads_before + 1


async def test_an_unknown_worker_or_image_contract_logs_once_at_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """233c: missing/unknown means no reason, but the deployed-wheel case is
    visible in the log -- INFO only, never a WARNING."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: None,
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FakeImages(
        "sha256:" + "e" * 64,
        schema_hash=manifest_schema_hash(),
        labels=_image_labels(IMAGE_PIN),
    )

    with caplog.at_level("INFO"):
        reason = await h.runner.contract_reason()

    assert reason is None
    info_lines = [
        r
        for r in caplog.records
        if r.levelname == "INFO" and "contract not compared" in r.message
    ]
    assert len(info_lines) == 1
    assert "worker unknown" in info_lines[0].message
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


async def test_a_registry_failure_after_a_mismatch_clears_the_stale_contract_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex review round 1 finding 4: an unresolvable tag must not re-read
    and re-cache a mismatch recorded before the registry became unreachable."""
    from ge_core.gcp_batch.registry import ImageResolveError

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(WORKER_PIN),
    )

    class FlakyImages(FakeImages):
        def __init__(self, digest: str) -> None:
            super().__init__(digest)
            self.fail_resolve = False

        async def digest_for(self, reference: str) -> str:
            self.asked.append(reference)
            if self.fail_resolve:
                raise ImageResolveError("registry unreachable")
            return f"{reference.rsplit(':', 1)[0]}@{self.digest}"

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))
    h.images = FlakyImages("sha256:" + "e" * 64)
    h.images.schema_hash = manifest_schema_hash()
    h.images.labels = _image_labels(IMAGE_PIN)

    first = await h.runner.contract_reason()
    assert first is not None  # a real mismatch was recorded

    h.runner._contract_reason_cache = None  # force a fresh resolve
    h.images.fail_resolve = True

    second = await h.runner.contract_reason()
    assert second is None


async def test_a_probe_setup_failure_surfaces_as_a_readiness_reason_not_a_crash(
    tmp_path: Path,
) -> None:
    """Codex review round 1 finding 2: a broken worker credential/secret must
    not 500 the whole readiness endpoint -- it becomes a named reason."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=_settings(runner_image=tag))

    async def broken_clients_factory() -> GcpBatchClients:
        raise ValueError("worker credential secret is malformed JSON")

    h.runner._clients_factory = broken_clients_factory

    reason = await h.runner.contract_reason()

    assert reason is not None
    assert reason.startswith("gcpbatch_probe_failed: ValueError")
    assert "malformed JSON" in reason


def test_reset_contract_cache_also_forgets_the_resolver_tag_entry() -> None:
    """Round 2: the resolver caches the tag for 300 s; a rebuilt tag must re-resolve."""
    from ge_core.adapters import gcp_batch_runner as module

    class _Images:
        forgotten: list[str] = []

        def forget(self, reference: str) -> None:
            self.forgotten.append(reference)

    class _Clients:
        images = _Images()

    runner = object.__new__(module.GcpBatchRunner)
    runner._contract_reason_cache = (1.0, "stale")
    runner._clients = _Clients()
    runner._settings = type("S", (), {"runner_image": "reg/proj/batch-runner:main"})()

    runner.reset_contract_cache()

    assert runner._contract_reason_cache is None
    assert _Images.forgotten == ["reg/proj/batch-runner:main"]


async def test_two_concurrent_terminal_polls_materialise_once_without_error(
    tmp_path: Path,
) -> None:
    """Two pollers of one finished job (2026-09-14: a second worker process);
    without the per-job lock the loser reported `output not materialised`."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    agent_name = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(agent_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    assert _typed(handle).phase is BatchPhase.GRADER
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)

    first, second = await asyncio.gather(
        h.runner.status(handle), h.runner.status(handle)
    )

    assert (first.status, second.status) == (RunStatus.SUCCEEDED, RunStatus.SUCCEEDED)
    assert first.error is None and second.error is None
    agent_tree = h.runner.job_dir(spec.job_id) / "agent" / "jobs" / str(spec.job_id)
    assert json.loads((agent_tree / "result.json").read_text())["phase"] == "agent"
    assert _typed(await h.runner.status(handle)).materialised


async def test_two_concurrent_terminal_polls_of_a_regrade_keep_the_source_layout(
    tmp_path: Path,
) -> None:
    """PR 386 review: a regrade's agent archive is keyed by its source job, so
    the second poller must look for that marker, not the replacement job's."""
    h = Harness(tmp_path)
    source_job_id = uuid4()
    retained = await h.ship_done(source_job_id, BatchPhase.AGENT)
    spec = h.spec()
    spec = spec.model_copy(
        update={
            "harbor_job_config": {
                "tasks": spec.harbor_job_config["tasks"],
                "verifier": {"env": {"REWARDKIT_JUDGE": "codex"}},
                "source_jobs": [
                    {
                        "action": "regrade",
                        "type": "cas",
                        "path": (
                            f"{TASK_PATH_SCHEME}{retained.output_digest}:{source_job_id}"
                        ),
                    }
                ],
            }
        }
    )
    handle = await h.launch(spec)
    assert _typed(handle).phase is BatchPhase.GRADER
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)

    first, second = await asyncio.gather(
        h.runner.status(handle), h.runner.status(handle)
    )

    assert (first.status, second.status) == (RunStatus.SUCCEEDED, RunStatus.SUCCEEDED)
    assert first.error is None and second.error is None
    agent_tree = h.runner.job_dir(spec.job_id) / "agent" / "jobs" / str(source_job_id)
    assert json.loads((agent_tree / "result.json").read_text())["phase"] == "agent"


async def test_a_launch_names_its_boot_disk_and_the_default_is_fifty(
    tmp_path: Path,
) -> None:
    """Ticket 415: `disk_gb` in the sandbox kwargs sizes the VM boot disk and is
    kept on the handle; absent, the settings default (50 GB, not 100) applies."""
    sized = Harness(tmp_path / "sized")
    handle = await sized.launch(sized.spec(disk_gb="80"))
    assert sized.batch.requests[0].boot_disk_gb == 80
    assert _typed(handle).boot_disk_gb == 80

    plain = Harness(tmp_path / "plain")
    assert plain.settings.boot_disk_gb == 50
    await plain.launch(plain.spec())
    assert plain.batch.requests[0].boot_disk_gb == 50


def test_preflight_caps_a_launch_named_boot_disk_at_the_estate_maximum() -> None:
    """Codex (PR 392): the schema's 2000 GB is shape; the estate cap
    (`boot_disk_gb_max`, 500) refuses a larger disk at submit, and a malformed
    value never reaches Batch."""
    kwargs = {"project_id": PROJECT, "region": REGION}
    cas = CasLocation(bucket="b", project=PROJECT)
    assert (
        preflight_reasons(
            _settings(), task_cas=cas, environment_kwargs={**kwargs, "disk_gb": 400}
        )
        == []
    )
    over = preflight_reasons(
        _settings(), task_cas=cas, environment_kwargs={**kwargs, "disk_gb": 800}
    )
    assert any("exceeds the estate cap 500 GB" in r for r in over)
    bad = preflight_reasons(
        _settings(), task_cas=cas, environment_kwargs={**kwargs, "disk_gb": "big"}
    )
    assert any("not a whole number" in r for r in bad)


async def test_materialise_keeps_the_live_state_the_worker_pulled(
    tmp_path: Path,
) -> None:
    """The worker pulls `.ge-live/` into the grader tree while the VM runs
    (414 layer 3); terminal materialisation must keep it, not refuse the tree."""
    from ge_core.live_relay import LOG_TAIL_NAME

    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    agent_name = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(agent_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    assert _typed(handle).phase is BatchPhase.GRADER
    assert handle.output_dir is not None
    pulled = handle.output_dir / "task__trial" / ".ge-live"
    pulled.mkdir(parents=True)
    (pulled / "relay-cursor.json").write_text('{"sequence": 3}')
    (handle.output_dir / LOG_TAIL_NAME).write_bytes(b"tail")

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    handle = await h.runner.status(handle)

    assert handle.status is RunStatus.SUCCEEDED
    assert _typed(handle).materialised
    assert (handle.output_dir / "result.json").is_file()
    assert (pulled / "relay-cursor.json").read_text() == '{"sequence": 3}'
    assert (handle.output_dir / LOG_TAIL_NAME).read_bytes() == b"tail"


async def test_live_relay_pulls_the_agent_phase_objects_into_the_output_dir(
    tmp_path: Path,
) -> None:
    """The runner hands the worker a pull bound to the lane's named store."""
    from ge_core.live_relay import LiveRelayPush
    from ge_core.live_trajectory import (
        LiveStepBatch,
        LiveTailCursor,
        append_step_batch,
        make_stream_ref,
        read_meta,
    )

    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    vm_out = tmp_path / "vm" / "jobs" / str(spec.job_id)
    trial = vm_out / "task__trial"
    (trial / "agent").mkdir(parents=True)
    append_step_batch(
        trial,
        LiveStepBatch(
            stream_ref=make_stream_ref(spec.job_id, "task__trial"),
            cursor=LiveTailCursor(
                source="agent/x.txt",
                device=1,
                inode=1,
                offset=10,
                checkpoint_sha256="sha256:" + "0" * 64,
                event_count=1,
            ),
            steps=[
                {"step_id": 1, "timestamp": None, "source": "agent", "message": "hi"}
            ],
            last_step_id=1,
        ),
    )
    await LiveRelayPush(h.named, job_id=spec.job_id, phase="agent").sync(vm_out)

    pull = await h.runner.live_relay(spec.job_id)
    assert pull is not None
    assert handle.output_dir is not None
    report = await pull.pull(handle.output_dir)

    assert report.trials == ["task__trial"]
    assert report.batches_applied == 1
    assert read_meta(handle.output_dir / "task__trial") is None  # meta not pushed
    assert (handle.output_dir / "task__trial" / ".ge-live").is_dir()


async def test_a_failed_materialisation_restores_the_pulled_live_state(
    tmp_path: Path,
) -> None:
    """A transient extraction failure must leave the pulled `.ge-live/` where the
    next attempt (and the API) finds it, not stranded in the stash (Codex, 418)."""
    from ge_core.live_relay import LOG_TAIL_NAME

    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    assert handle.output_dir is not None
    pulled = handle.output_dir / "task__trial" / ".ge-live"
    pulled.mkdir(parents=True)
    (pulled / "relay-cursor.json").write_text('{"sequence": 3}')
    (handle.output_dir / LOG_TAIL_NAME).write_bytes(b"tail")
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)

    real = h.runner._materialise_digest
    calls = 0

    async def flaky(digest: str, target: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("bucket unreachable")
        await real(digest, target)

    h.runner._materialise_digest = flaky  # type: ignore[method-assign]
    handle = await h.runner.status(handle)  # terminal; the extraction failed
    assert "output not materialised" in (handle.error or "")
    assert not _typed(handle).materialised
    assert (pulled / "relay-cursor.json").read_text() == '{"sequence": 3}'
    assert (handle.output_dir / LOG_TAIL_NAME).read_bytes() == b"tail"
    assert not (h.runner.job_dir(spec.job_id) / ".live-grader").exists()

    typed = await h.runner._materialise(_typed(handle))  # the retry
    assert typed.materialised
    assert (handle.output_dir / "result.json").is_file()
    assert (pulled / "relay-cursor.json").read_text() == '{"sequence": 3}'


async def test_collect_fetches_a_result_the_terminal_poll_failed_to_extract(
    tmp_path: Path,
) -> None:
    """The bucket is the record: six succeeded runs failed on 2026-09-18 because
    `collect` read only the local tree a failed extraction had left empty (445)."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    real = h.runner._materialise_digest
    calls = 0

    async def flaky(digest: str, target: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("bucket unreachable")
        await real(digest, target)

    h.runner._materialise_digest = flaky  # type: ignore[method-assign]
    handle = await h.runner.status(handle)  # terminal; the extraction failed
    assert handle.output_dir is not None
    assert not (handle.output_dir / "result.json").exists()

    result = await h.runner.collect(handle)

    assert isinstance(result, dict) and result
    assert (handle.output_dir / "result.json").is_file()
    typed = h.runner.read_typed_handle(spec.job_id)
    assert typed is not None and typed.materialised


async def test_collect_on_another_worker_recovers_from_the_durable_handle(
    tmp_path: Path,
) -> None:
    """Review C1 (445): recovery lands on whichever replica claims the row, which
    never held `handle.json`; `external_ref` is the handle, as `status` reads it."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    handle = await h.runner.status(handle)
    assert handle.external_ref is not None

    replica = GcpBatchRunner(
        tmp_path / "another-worker-runs",
        settings=h.settings,
        task_cas=CasLocation(bucket="proj-cas", project=PROJECT),
        clients=h._clients,
        n_concurrent_trials=2,
        clock=lambda: h.now,
    )
    # What the worker's terminalization lane builds from the database row.
    claimed = RunHandle(
        job_id=spec.job_id,
        status=RunStatus.RUNNING,
        external_ref=handle.external_ref,
        output_dir=replica._output_dir(spec.job_id),
    )

    result = await replica.collect(claimed)

    assert isinstance(result, dict) and result
    assert (replica._output_dir(spec.job_id) / "result.json").is_file()
