"""In-memory GCP Batch fakes and a runner harness, shared by the ge-core runner
tests and the worker's placement replay (as `ge_worker/testing.py` is)."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from ge_core.adapters.gcp_batch_runner import GcpBatchClients, GcpBatchRunner
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import bundle_path
from ge_core.config import GcpBatchSettings
from ge_core.gcp_batch.client import (
    CANCELLED,
    QUEUED,
    RUNNING,
    BatchEvent,
    BatchJobExists,
    BatchJobMissing,
    BatchJobRequest,
    BatchJobView,
    ReservationHold,
    SecretVersionMissing,
    TaskPreemptions,
)
from ge_core.gcp_batch.gpus import GPU_OFFERINGS
from ge_core.gcp_batch.handle import batch_job_id
from ge_core.gcp_batch.manifest import (
    BatchPhase,
    CasLocation,
    PhaseDone,
    done_object,
)
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.gcp_batch.placement import (
    ADDRESS_METRIC,
    BOOT_DISK_METRIC,
    INSTANCES_METRIC,
    PREEMPTIBLE_METRIC,
    QUOTA_METRIC_BY_FAMILY,
    CapacityClient,
)
from ge_core.gcp_batch.registry import ImageMetadata
from ge_core.models.credential import CredentialMaterial
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import JobSpec, PlacementObserver, RunHandle, RunStatus
from ge_core.runner_code import CodeWheel, RunnerCode
from ge_core.runner_contract import (
    BOOTSTRAP_LABEL,
    HARBOR_COMMIT_LABEL,
    RECIPE_LABEL,
    REQUIREMENTS_LABEL,
    bootstrap_ingredient,
    contract_digest,
    harbor_commit_ingredient,
    recipe_ingredient,
    requirements_ingredient,
)

PROJECT = "proj"
REGION = "us-east1"
DIGEST = "sha256:" + "a" * 64

#: Fake images carry the ingredient labels the Dockerfile bakes; a distinct
#: Harbor commit per fixture gives each image its own contract.
IMAGE_PIN, WORKER_PIN, SAME_PIN, EAST_PIN = "1" * 40, "2" * 40, "3" * 40, "4" * 40
REQUIREMENTS, BOOTSTRAP = "r" * 16, "b" * 16
RECIPE = recipe_ingredient()


def image_labels(harbor_commit: str) -> dict[str, str]:
    return {
        HARBOR_COMMIT_LABEL: harbor_commit,
        REQUIREMENTS_LABEL: REQUIREMENTS,
        BOOTSTRAP_LABEL: BOOTSTRAP,
        RECIPE_LABEL: RECIPE,
    }


def contract_for(harbor_commit: str) -> str:
    return contract_digest(
        harbor_commit=harbor_commit,
        requirements=REQUIREMENTS,
        bootstrap=BOOTSTRAP,
        recipe=RECIPE,
    )


def current_labels() -> dict[str, str]:
    """What an image built from this checkout carries: this worker's contract."""
    requirements = requirements_ingredient()
    assert requirements is not None
    return {
        HARBOR_COMMIT_LABEL: harbor_commit_ingredient(),
        REQUIREMENTS_LABEL: requirements,
        BOOTSTRAP_LABEL: bootstrap_ingredient(),
        RECIPE_LABEL: RECIPE,
    }


#: Named like the wheel `uv build` writes for ge-core.
CODE_WHEEL_NAME = "ge_core-0.1.0-py3-none-any.whl"


def code_wheel(directory: Path) -> CodeWheel:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / CODE_WHEEL_NAME
    path.write_bytes(b"PK\x03\x04 a built ge-core wheel")
    return CodeWheel(
        filename=path.name,
        digest="sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
        path=path,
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
        self.listed_filters: list[str] = []
        #: Every job name `get_job` was asked for, in call order.
        self.got: list[str] = []
        #: Opt in: each `get_job` yields once to the event loop, like a network read.
        self.yield_on_get = False
        #: The most `get_job` calls in flight at once; above 1 means reads overlapped.
        self.most_gets_in_flight = 0
        self._gets_in_flight = 0
        self.cancel_error: Exception | None = None
        self.cancel_attempts = 0
        #: When Google began billing each job's machine, by job name; else unknown.
        self.machine_starts: dict[str, datetime] = {}
        #: Every task group `machine_started` was asked for, in call order.
        self.machine_reads: list[str] = []
        self.machine_read_error: Exception | None = None
        #: Preemption reports by job name; unset returns no preemptions.
        self.preemptions: dict[str, TaskPreemptions] = {}
        self.preemption_reads: list[str] = []
        self.preemption_read_error: Exception | None = None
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
            task_group=f"{name}/taskGroups/group0",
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
        """Job *name* as this fake holds it. Each call counts as in flight until it
        returns, so `most_gets_in_flight` records the most at once."""
        self.got.append(name)
        self._gets_in_flight += 1
        self.most_gets_in_flight = max(self.most_gets_in_flight, self._gets_in_flight)
        try:
            if self.yield_on_get:
                await asyncio.sleep(0)
            if self.fail_get_error is not None:
                raise self.fail_get_error
            if self.fail_get:
                raise RuntimeError("api down")
            if name not in self.jobs:
                raise BatchJobMissing(name)
            return self.jobs[name]
        finally:
            self._gets_in_flight -= 1

    #: Real Batch cancels asynchronously; tests opt in to that shape.
    async_cancel: bool = False
    #: Number of leading cancel_job calls that raise (transient API failure).
    cancel_failures: int = 0

    async def spot_preempted(self, name: str) -> bool:
        """Default to an ordinary failure unless the test supplies a task event."""
        return False

    async def task_preemptions(self, name: str) -> TaskPreemptions | None:
        """Return configured `TaskPreemptions` for *name*, or raise if set."""
        self.preemption_reads.append(name)
        if self.preemption_read_error is not None:
            raise self.preemption_read_error
        return self.preemptions.get(
            name.partition("/taskGroups/")[0], TaskPreemptions()
        )

    async def machine_started(self, name: str) -> datetime | None:
        """The start the test gave the job of task group *name*, or its refusal."""
        self.machine_reads.append(name)
        if self.machine_read_error is not None:
            raise self.machine_read_error
        return self.machine_starts.get(name.partition("/taskGroups/")[0])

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
        """Return matching jobs in *regions*, honoring `status.state` filters."""
        if self.list_jobs_error is not None:
            raise self.list_jobs_error
        self.listed_regions = list(regions)
        self.listed_filters.append(label_filter)
        states = set(re.findall(r'status\.state="([^"]+)"', label_filter))
        return [
            v
            for v in self.jobs.values()
            if v.region in regions and (not states or v.state in states)
        ]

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


class FakeSecrets:
    def __init__(self) -> None:
        self.payloads: dict[str, bytes] = {}
        self.versions: dict[str, list[bytes]] = {}
        self.accessors: dict[str, str | None] = {}
        self.version_adders: dict[str, str | None] = {}
        self.deleted: list[str] = []
        self.ensure_calls = 0
        self.version_adds = 0
        self.fail_after_version = False

    async def ensure_secret(
        self,
        secret_id: str,
        payload: bytes,
        *,
        accessor: str | None,
        labels: dict[str, str],
        allow_version_add: bool = False,
        existing_version: str | None = None,
    ) -> str:
        """Adopt exact payloads while recording only requested per-secret rights."""
        self.ensure_calls += 1
        if existing_version is not None:
            version, stored = await self.resolve_secret_version(existing_version)
            if version != existing_version or not hmac.compare_digest(stored, payload):
                raise ValueError("held secret version or payload conflict")
            self.accessors[secret_id] = accessor
            return version
        if allow_version_add:
            self.version_adders[secret_id] = accessor
        if secret_id in self.payloads:
            if not hmac.compare_digest(self.payloads[secret_id], payload):
                raise ValueError("secret payload conflict")
            self.accessors[secret_id] = accessor
            version, _ = await self.resolve_secret_version(
                f"projects/{PROJECT}/secrets/{secret_id}/versions/latest"
            )
            return version
        self.payloads[secret_id] = payload
        self.versions[secret_id] = [payload]
        self.accessors[secret_id] = accessor
        self.version_adds += 1
        if self.fail_after_version:
            self.fail_after_version = False
            raise OSError(errno.EADDRNOTAVAIL, "Can't assign requested address")
        return f"projects/{PROJECT}/secrets/{secret_id}/versions/1"

    async def resolve_secret_version(self, name: str) -> tuple[str, bytes]:
        """Return `(concrete_version_name, payload)` for *name*."""
        parts = name.split("/")
        secret_id, ver = parts[3], parts[5]
        if secret_id not in self.payloads:
            raise SecretVersionMissing(name)
        versions = self.versions.get(secret_id, [self.payloads[secret_id]])
        if ver == "latest":
            ver_num = len(versions)
            return (
                f"projects/{PROJECT}/secrets/{secret_id}/versions/{ver_num}",
                self.payloads[secret_id],
            )
        idx = int(ver) - 1
        if idx < 0 or idx >= len(versions):
            raise SecretVersionMissing(name)
        return (
            f"projects/{PROJECT}/secrets/{secret_id}/versions/{idx + 1}",
            versions[idx],
        )

    async def read_secret_version(self, name: str) -> bytes:
        """Return the payload a version's resource name points at."""
        _, data = await self.resolve_secret_version(name)
        return data

    async def promote_secret(
        self, secret_id: str, payload: bytes, *, expected_prior: bytes
    ) -> str:
        """Promote an existing secret from *expected_prior* to *payload*."""
        if secret_id not in self.payloads:
            raise SecretVersionMissing(secret_id)
        current = self.payloads[secret_id]
        versions = self.versions.setdefault(secret_id, [current])
        if hmac.compare_digest(current, payload):
            return f"projects/{PROJECT}/secrets/{secret_id}/versions/{len(versions)}"
        if not hmac.compare_digest(current, expected_prior):
            raise ValueError("secret payload conflict")
        self.payloads[secret_id] = payload
        versions.append(payload)
        self.version_adds += 1
        if self.fail_after_version:
            self.fail_after_version = False
            raise OSError(errno.EADDRNOTAVAIL, "Can't assign requested address")
        return f"projects/{PROJECT}/secrets/{secret_id}/versions/{len(versions)}"

    async def delete_secret(self, secret_id: str) -> None:
        self.deleted.append(secret_id)
        self.payloads.pop(secret_id, None)
        self.versions.pop(secret_id, None)

    async def list_secret_ids(self, prefix: str) -> list[str]:
        return [s for s in self.payloads if s.startswith(prefix)]


def batch_settings(**overrides: object) -> GcpBatchSettings:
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
        worker_service_account="ge-batch-worker@proj.iam.gserviceaccount.com",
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
        #: What Compute raises for an insert at (zone, machine_type), verbatim.
        self.errors: dict[tuple[str, str], Exception] = {}
        #: Raised by the next deletes, one per call (a slow delete's timeout).
        self.release_errors: list[Exception] = []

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
        if (zone, machine_type) in self.errors:
            raise self.errors[(zone, machine_type)]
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
        if self.release_errors:
            raise self.release_errors.pop(0)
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


class FakeCapacity(CapacityClient):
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
        metrics = {m for m in QUOTA_METRIC_BY_FAMILY.values() if m is not None} | {
            ADDRESS_METRIC,
            INSTANCES_METRIC,
            PREEMPTIBLE_METRIC,
            BOOT_DISK_METRIC,
            *(o.quota_metric for o in GPU_OFFERINGS.values()),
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


class FakeImages:
    """Answers a tag with a digest and counts how often it was asked."""

    def __init__(self, digest: str, *, labels: dict[str, str] | None = None) -> None:
        self.digest = digest
        self.asked: list[str] = []
        #: 233a: OCI labels the resolved digest carries, over a current toolchain.
        self.labels = {**current_labels(), **(labels or {})}
        #: The OCI Entrypoint: the gcpbatch target's unless a test sets another.
        self.entrypoint: list[str] | None = [
            "python",
            "/opt/ge/runner_bootstrap.py",
            "ge_core.gcp_batch.runner",
        ]

    async def digest_for(self, reference: str) -> str:
        self.asked.append(reference)
        if "@sha256:" in reference:
            return reference
        return f"{reference.rsplit(':', 1)[0]}@{self.digest}"

    async def labels_for(self, reference: str) -> dict[str, str]:
        return self.labels

    async def confirm(self, reference: str) -> None:
        """Every fake pin exists unless a test overrides this."""
        self.asked.append(reference)

    async def entrypoint_for(self, reference: str) -> list[str] | None:
        """The fake image's entrypoint."""
        return self.entrypoint

    async def metadata_for(self, reference: str) -> ImageMetadata:
        """Join `labels_for` and `entrypoint_for`, so either override still applies;
        the one-read tests count requests on the real resolver, not on this fake."""
        return ImageMetadata(
            await self.labels_for(reference), await self.entrypoint_for(reference)
        )


class MemoryHandleStore:
    """A `HandleStore` for tests: one dict standing in for `runner_handles`."""

    def __init__(self) -> None:
        """No handles saved yet."""
        self.rows: dict[UUID, str] = {}

    async def load(self, job_id: UUID) -> str | None:
        """The saved handle, or None."""
        return self.rows.get(job_id)

    async def save(self, job_id: UUID, provider: str, handle: str) -> None:
        """Replace the saved handle."""
        del provider
        self.rows[job_id] = handle


class Harness:
    """A `GcpBatchRunner` over fakes for Batch, secrets, capacity and handle rows."""

    def __init__(self, tmp_path: Path, settings: GcpBatchSettings | None = None):
        """Fakes rooted at *tmp_path*, with *settings* or the test defaults."""
        self.batch = FakeBatch()
        self.secrets = FakeSecrets()
        self.named = LocalNamedObjectStore(tmp_path / "named")
        self.cas = LocalFileStorage(tmp_path / "batch-cas")
        #: U9: the shared CAS bucket (`proj-cas`) new jobs' trees and wheels go to.
        self.tree_cas = LocalFileStorage(tmp_path / "cas")
        self.capacity: FakeCapacity | None = FakeCapacity()
        self.now = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
        self.settings = settings or batch_settings()
        self.wheel = code_wheel(tmp_path / "wheels")
        self.handles = MemoryHandleStore()
        self.runner = GcpBatchRunner(
            tmp_path / "runs",
            settings=self.settings,
            handles=self.handles,
            task_cas=CasLocation(bucket="proj-cas", project=PROJECT),
            clients=self._clients,
            n_concurrent_trials=2,
            clock=lambda: self.now,
            code=RunnerCode(lambda: (self.wheel,)),
        )
        self.bundle_root = tmp_path / "bundles"
        self.images: FakeImages | None = None

    async def _clients(self) -> GcpBatchClients:
        return GcpBatchClients(
            batch=self.batch,
            secrets=self.secrets,
            named=self.named,
            images=self.images,
            tree_cas=self.tree_cas,
            reservations=getattr(self, "reservations", None),
            capacity=self.capacity,
        )

    async def launch(
        self, spec: JobSpec, observer: PlacementObserver | None = None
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
        harbor_commit: str | None = None,
    ) -> PhaseDone:
        """Stage what the VM would: an output tree in the shared CAS and a done.json."""
        tree = self.runner.job_dir(job_id).parent / f"vm-{phase.value}-{job_id}"
        out = tree / "jobs" / str(job_id)
        out.mkdir(parents=True)
        (out / "result.json").write_text(
            json.dumps({"id": str(job_id), "phase": phase})
        )
        (tree / "hmac.key").write_text("k")
        stored = await self.tree_cas.put_dir_layered(tree)
        done = PhaseDone(
            job_id=job_id,
            phase=phase,
            status=status,
            harbor_exit_code=0 if status is RunStatus.SUCCEEDED else 1,
            output_digest=stored.digest,
            started_at=self.now,
            finished_at=self.now + timedelta(minutes=3),
            image_digests={"img:1": "sha256:img"},
            harbor_commit=harbor_commit,
        )
        await self.named.write(
            done_object(job_id, phase), done.model_dump_json().encode()
        )
        return done

    def job_name(self, job_id: UUID, phase: BatchPhase) -> str:
        return self.batch._name(batch_job_id(job_id, phase))
