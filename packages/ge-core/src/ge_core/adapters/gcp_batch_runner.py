"""`JobRunner` for the GCP Batch lane (ticket 121).

Every state the per-job machine can be in is recoverable from `GcpBatchHandle`;
Batch job ids are deterministic, so a retried submit finds the job it already made.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import errno
import json
import logging
import random
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple, TypeVar
from uuid import UUID

from pydantic import TypeAdapter

from ge_core import build_info
from ge_core.bundle import (
    read_bundle_files,
    skill_reference_digests,
    task_reference_digest,
)
from ge_core.config import GcpBatchSettings, RunnerEnvironment
from ge_core.gcp_batch.client import (
    CANCELLATION_IN_PROGRESS,
    CANCELLED,
    FAILED,
    LIVE_STATES,
    QUEUED,
    RUNNING,
    SCHEDULED,
    SUCCEEDED,
    TERMINAL_STATES,
    BatchClient,
    BatchJobExists,
    BatchJobMissing,
    BatchJobRequest,
    BatchJobView,
    ReservationClient,
    ReservationHold,
    SecretClient,
    SecretVersionMissing,
    billed_start,
    event_times,
)
from ge_core.gcp_batch.egress import canonical_image_name, sidecar_local_name
from ge_core.gcp_batch.gpus import GpuUnavailable, gpu_of, gpu_requests
from ge_core.gcp_batch.handle import (
    HANDLE_SCHEMA_VERSION,
    TEAM_HANDLE_SCHEMA_VERSION,
    TEAM_REGRADE_SCHEMA_VERSION,
    AdvanceTarget,
    GcpBatchHandle,
    PhaseRecord,
    PreemptedSliceRecord,
    TerminalFailure,
    batch_job_id,
    grader_secret_id_for,
    secret_id_for,
    tree_location,
)
from ge_core.gcp_batch.machine_types import fit_to, launch_type, launched_on
from ge_core.gcp_batch.manifest import (
    AGENT_DISK_PEAK,
    BUILT_AT_LABEL,
    GRADED_IN_PLACE,
    GRADER_PEAK,
    KEPT_BOOT_DISK,
    SECRET_VERSION_ENV_NAME,
    SOURCE_COMMIT_LABEL,
    SOURCE_PATH_PLACEHOLDER,
    TASK_PATH_SCHEME,
    BatchPhase,
    CasLocation,
    ContainerLimits,
    OperatorApproval,
    PhaseDone,
    PhaseManifest,
    SecretPayload,
    done_object,
    error_object,
    manifest_object,
    usage_object,
)
from ge_core.gcp_batch.objects import NamedObjectMissing, NamedObjectStore
from ge_core.gcp_batch.placement import (
    GLOBAL_CPUS_METRIC,
    UNKNOWN_METRIC,
    CapacityClient,
    EligibleCandidate,
    PlacementCandidate,
    PlacementConfigError,
    # Review asked to export the two helpers below. Invalid. Same package.
    # phase_placement is the public entry. The runner applies that zone filter.
    _limit_zones,
    _region_sells,
    as_eligible,
    binding_metric,
    eligible_candidates,
    global_pacing_holds,
    is_zero_wave,
    machine_vcpus,
    offered_anywhere,
    phase_shapes,
    quota_metric_for,
    try_list,
)
from ge_core.gcp_batch.registry import (
    ImageMetadata,
    ImageMissingError,
    ImageNotFound,
    ImageResolveError,
    ImageResolver,
)
from ge_core.gcp_batch.shape import (
    ENVIRONMENT_COMPOSE,
    DeclaredTask,
    InvalidHostKernelMin,
    LaunchNeed,
    agent_phase_need,
    at_once_of,
    declared_task,
    grader_boot_disk_gb,
    hosted_team_shape,
    measured_boot_disk_gb,
    parse_host_kernel_min,
    parse_kernel_version,
    phase_need,
    raised_for_unbounded,
    run_seconds,
    sized_from_peak,
    sizes,
    team_vm_resources,
    trial_count,
    trial_waves,
    type_memory_mib,
    with_compose,
)
from ge_core.gcp_batch.shape import (
    boot_disk_gb as derive_boot_disk_gb,
)
from ge_core.gcp_batch.start_sh import (
    START_SH_KEY,
    literal_start_sh_args,
    start_sh_args,
)
from ge_core.gcp_batch.usage import PhaseUsage
from ge_core.harbor.attempt_outcome import ARTIFACT_COLLECTION_FAILED
from ge_core.harbor.batch_evidence import PhaseTree, load_phase_tree
from ge_core.harbor.evidence import LOCAL_JOBS_SUBDIR, EvidenceCleanupResult
from ge_core.harbor.guarded_environment import CONTAINER_CPUS_ENV, CONTAINER_MEMORY_ENV
from ge_core.harbor.lane_reservation import LANE_RESERVATION_KEY
from ge_core.harbor.launcher_inputs import FrozenLauncherInputs
from ge_core.harbor.team_contract import is_team_harness_contract
from ge_core.harbor.team_environment import is_team_job_config, team_sizing_inputs
from ge_core.layer_manifest import manifest_logical_bytes, read_layer_manifest
from ge_core.metering.shapes import machine_shape
from ge_core.models.start_env import launcher_gateway_env_names
from ge_core.ports.model_gateway import ModelRoute
from ge_core.ports.runner import (
    JobSpec,
    LaunchMeter,
    LaunchRecord,
    PhaseEnding,
    PlacementObserver,
    RunHandle,
    RunStatus,
    RuntimeState,
    SettledPlacement,
    TeamRegrade,
)
from ge_core.ports.runner_state import HandleStore
from ge_core.ports.storage import ObjectStorage
from ge_core.runner_code import TEAM_WHEEL, CodeBundleUnavailable, RunnerCode
from ge_core.runner_contract import (
    contract_mismatch_reason,
    image_contract_digest,
    worker_runner_contract_digest,
)
from ge_core.runner_images import (
    PublicationVerifier,
    RunnerImageRequest,
    RunnerPreparationPending,
    RunnerPreparationSlot,
    admit_before_create,
    build_request,
    checkpoint_runner_preparation,
    compatible_publication,
    installed_team_operator,
    prepare_before_launch,
    provider_reason,
    repository_of,
)
from ge_core.runner_publications import RunnerPublicationConfigurationError
from ge_core.task_tree import ManifestPath
from ge_core.thread_work import joined

logger = logging.getLogger(__name__)

_MODEL_ROUTE: TypeAdapter[ModelRoute] = TypeAdapter(ModelRoute)
#: The `runner_handles.provider` this runner writes.
PROVIDER = RunnerEnvironment.GCPBATCH.value
MANAGED_LABEL = "ge-managed"
JOB_LABEL = "ge-job-id"
PHASE_LABEL = "ge-phase"
#: Batch's opt-out of its own quota pre-check for a same-candidate recreate (KTD10).
SKIP_QUOTA_LABEL = "goog-batch-skip-quota-check"
#: The retryable terminal reason for a spent placement budget (R21, KTD11).
CAPACITY_UNAVAILABLE = "capacity_unavailable"
#: A phase's Batch job ended FAILED (the VM task exited non-zero).
BATCH_JOB_FAILED = "batch_job_failed"
#: A grader under limits lowered to its measured peak that was OOM-killed, timed out
#: or went unwatched: its grade is not kept and its output regrades.
GRADER_LOWERED_LIMIT_FAILURE = "grader_lowered_limit_failure"
#: A capacity expiry while the group's own decision was globally paced (180):
#: the worker's KTD11 blanket non-retryable rule carves out this one reason.
CAPACITY_UNAVAILABLE_QUOTA_PACED = "capacity_unavailable_quota_paced"
#: No candidate has room for even one VM right now (183): reported promptly,
#: retryably, instead of creating an unbound job that waits SCHEDULED.
PLACEMENT_NO_CAPACITY = "placement_no_capacity"
_T = TypeVar("_T")
_JITTER = random.SystemRandom()


@dataclass(frozen=True, slots=True)
class _RegradeReference:
    """182: which retained output to regrade, and whose job archived it --
    the CAS tree keeps the source job's own id in its directory layout."""

    source_output_digest: str
    source_job_id: UUID
    #: The one trial a trial-level regrade grades; None grades the whole tree.
    trial_name: str | None = None


def _foreign_regrade_reference(config: dict[str, Any]) -> _RegradeReference | None:
    """182: a `cas:<digest>:<job_id>` `source_jobs` path asks to regrade a
    retained output; `SOURCE_PATH_PLACEHOLDER` is only for a job's own
    agent phase, and never carries a job id component."""
    if config.get("agents"):
        return None
    sources = config.get("source_jobs")
    if not isinstance(sources, list):
        return None  # malformed configs reach Harbor's own validation
    for source in sources:
        path = source.get("path") if isinstance(source, dict) else None
        if not isinstance(path, str) or not path.startswith(TASK_PATH_SCHEME):
            continue
        # The digest may itself carry an algorithm prefix (`sha256:<hex>`).
        digest, _, job_id = path[len(TASK_PATH_SCHEME) :].rpartition(":")
        if not digest or not job_id:
            continue
        trial = source.get("trial")
        try:
            return _RegradeReference(
                digest, UUID(job_id), trial if isinstance(trial, str) else None
            )
        except ValueError:
            continue
    return None


def _graded_in_place(spec: JobSpec, kwargs: Mapping[str, Any]) -> bool:
    """Whether *spec* grades on the agent machine: explicit flag, literal `start.sh`
    arguments (including `args: []` with `literal_args: true`), or hosted team job."""
    chosen = spec.harbor_job_config.get(START_SH_KEY)
    return (
        bool(kwargs.get(GRADED_IN_PLACE))
        or (isinstance(chosen, Mapping) and literal_start_sh_args(chosen) is not None)
        or is_team_job_config(spec.harbor_job_config)
        or spec.team_execution is not None
    )


class GcpBatchRefused(ValueError):
    """The job cannot be submitted to Batch; the message is the reason."""


@dataclass(frozen=True, slots=True)
class GcpBatchClients:
    batch: BatchClient
    secrets: SecretClient
    named: NamedObjectStore
    #: U9: the shared CAS bucket (`task_cas`), where new jobs' trees and wheels go.
    tree_cas: ObjectStorage | None = None
    reservations: ReservationClient | None = None
    capacity: CapacityClient | None = None
    #: Resolves the runner image tag to its digest at launch (no pin in .env).
    images: ImageResolver | None = None
    close: Callable[[], Awaitable[None]] | None = None
    release_pause_reservation: Callable[[str], Awaitable[bool]] | None = None


@dataclass(slots=True)
class ReconcileReport:
    deleted_jobs: list[str] = field(default_factory=list)
    deleted_secrets: list[str] = field(default_factory=list)
    released_reservations: list[str] = field(default_factory=list)
    kept_jobs: list[str] = field(default_factory=list)
    #: Managed jobs no row in this database explains: another deployment's.
    foreign_jobs: list[str] = field(default_factory=list)


def preflight_reasons(
    settings: GcpBatchSettings,
    *,
    task_cas: CasLocation | None,
    environment_kwargs: dict[str, Any],
) -> list[str]:
    """Every reason this worker cannot run a gcpbatch job right now."""
    reasons = [f"{name} is unset" for name in settings.missing()]
    if task_cas is None:
        reasons.append("task storage is not GCS; a Batch VM cannot read a local CAS")
    project = environment_kwargs.get("project_id")
    region = environment_kwargs.get("region")
    if not project:
        reasons.append("sandbox kwargs lack project_id")
    elif settings.project and project != settings.project:
        reasons.append(
            f"project_id {project!r} is not the declared estate {settings.project!r}"
        )
    if not region:
        reasons.append("sandbox kwargs lack region")
    elif region not in candidate_regions(settings):
        reasons.append(
            f"region {region!r} is not a declared placement candidate "
            f"{candidate_regions(settings)!r}"
        )
    reasons.extend(_machine_type_reasons(settings, environment_kwargs))
    reasons.extend(_boot_disk_reasons(settings, environment_kwargs))
    if kernel_reason := settings.host_kernel_reason(
        environment_kwargs.get("host_kernel_min")
    ):
        reasons.append(kernel_reason)
    reasons.extend(gpu_reasons(settings, environment_kwargs))
    return reasons


def gpu_reasons(
    settings: GcpBatchSettings, environment_kwargs: dict[str, Any]
) -> list[str]:
    """Declared GPUs no registered GCP shape can hold are refused at submit."""
    reasons: list[str] = []
    for phase in BatchPhase:
        try:
            phase_shapes(settings, environment_kwargs, phase.value)
        except PlacementConfigError as exc:
            reasons.append(str(exc))
    return reasons


def _boot_disk_reasons(
    settings: GcpBatchSettings, environment_kwargs: dict[str, Any]
) -> list[str]:
    """415: a launch-named boot disk is whole GB within the estate cap (Codex, 392)."""
    requested = environment_kwargs.get("disk_gb")
    if requested is None:
        return []
    try:
        disk = int(requested)
    except (TypeError, ValueError):
        return [f"disk_gb {requested!r} is not a whole number of GB"]
    if disk > settings.boot_disk_gb_max:
        return [f"disk_gb {disk} exceeds the estate cap {settings.boot_disk_gb_max} GB"]
    return []


def _machine_type_reasons(
    settings: GcpBatchSettings, environment_kwargs: dict[str, Any]
) -> list[str]:
    """KTD10: an unmapped family is refused at submit, never mid-poll with a live
    secret."""
    requested = str(environment_kwargs.get("machine_type") or settings.machine_type)
    reasons: list[str] = []
    candidates = [
        *settings.machine_type_candidates(requested),
        *(m for candidate in settings.placements for m in candidate.machine_types),
    ]
    for machine_type in dict.fromkeys(candidates):
        try:
            quota_metric_for(machine_type)
            machine_vcpus(machine_type)
        except PlacementConfigError as exc:
            reasons.append(str(exc))
    return reasons


def candidate_regions(settings: GcpBatchSettings) -> list[str]:
    """Declared candidate regions in order, deduplicated; the estate region counts."""
    regions = [c.region for c in settings.placements] + [settings.region]
    return [r for r in dict.fromkeys(regions) if r]


def _next_attempt(record: PhaseRecord) -> int:
    """A phase that already named a Batch job is on its next attempt."""
    return record.attempt + 1 if record.job_name is not None else record.attempt


#: Surfaced by the worker when a Batch job sits in QUEUED past its patience.
QUOTA_HINT = (
    "a fresh GCP project ships with 8-24 vCPUs of Compute quota and a free "
    "trial cannot raise it; a Batch job that stays QUEUED is waiting on quota"
)


class GcpBatchRunner:
    """`Runner` over GCP Batch: agent then grader jobs, outputs in the bucket."""

    #: KTD6: the worker passes a `PlacementObserver` only to runners saying so.
    accepts_placement_observer = True

    def __init__(
        self,
        work_dir: Path,
        *,
        settings: GcpBatchSettings,
        task_cas: CasLocation | None,
        clients: Callable[[], Awaitable[GcpBatchClients]],
        handles: HandleStore,
        n_concurrent_trials: int | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        retry_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        retry_delay: Callable[[int], float] = lambda attempt: (
            min(2.0, 0.25 * (2 ** (attempt - 1))) * _JITTER.uniform(0.8, 1.2)
        ),
        code: RunnerCode | None = None,
    ) -> None:
        """A runner keeping per-job handles in *handles*; *work_dir* only prefixes the
        output path a job row records, and nothing is opened under it."""
        self._work_dir = Path(work_dir).resolve()
        self._settings = settings
        self._handles = handles
        self._task_cas = task_cas
        self._clients_factory = clients
        self._clients_owner = self
        self._clients: GcpBatchClients | None = None
        self._clients_lock = asyncio.Lock()
        self._closed = False
        self._n_concurrent_trials = n_concurrent_trials
        self._clock = clock
        self._retry_sleep = retry_sleep
        self._retry_delay = retry_delay
        self._waiting_logged: set[tuple[UUID, str, int]] = set()
        self._code = code or RunnerCode()
        #: 233a: digests whose provenance INFO line has already been logged.
        self._provenance_logged: set[str] = set()
        #: 233a review #3: digests whose non-ancestor WARNING has already
        #: been logged -- `_runner_image()` runs on every phase, not once.
        self._provenance_warned: set[str] = set()
        #: 233a review round 3 #2: digests whose malformed-label WARNING
        #: has already been logged.
        self._provenance_invalid_logged: set[str] = set()
        #: 233c: digests whose "contract side unknown" INFO line has
        #: already been logged.
        self._contract_unknown_logged: set[str] = set()
        self._launch_runner_image: ContextVar[str | None] = ContextVar(
            "gcp_launch_runner_image", default=None
        )
        self._job_runner_image: str | None = None
        # API startup and worker construction bind publication trust.
        self._publication_verifier: PublicationVerifier | None = None
        #: The worker binds one meter at startup; None reports nothing.
        self._meter: LaunchMeter | None = None

    @property
    def publication_verifier(self) -> PublicationVerifier | None:
        """Return the configured authority for signed runner publications."""
        return self._publication_verifier

    @publication_verifier.setter
    def publication_verifier(self, verifier: PublicationVerifier | None) -> None:
        """Set the publication verifier used by later inspections."""
        self._publication_verifier = verifier

    @property
    def runner_image_reference(self) -> str:
        """The configured repository remains the authority for preparation."""
        return self._settings.runner_image or ""

    def runner_image_request(self, provider: str) -> RunnerImageRequest:
        """Freeze this deployment's configured image authority before admission."""
        return build_request(provider, self.runner_image_reference)

    def use_launch_meter(self, meter: LaunchMeter) -> None:
        """Report every later launch to *meter*; job-local copies inherit it."""
        self._meter = meter

    def for_runner_image(self, reference: str) -> GcpBatchRunner:
        """Pin a job-local adapter without changing the shared configured image."""
        candidate = copy.copy(self)
        candidate._launch_runner_image = ContextVar(
            "gcp_job_runner_image", default=None
        )
        candidate._job_runner_image = reference
        return candidate

    def select_runner_image(self, reference: str) -> None:
        """Carry verified phase selection through this task's placement awaits."""
        self._launch_runner_image.set(reference)

    async def inspect_runner_image(
        self, reference: str | None = None
    ) -> tuple[list[str], str | None]:
        """Return this fresh inspection's verdict and immutable digest directly."""
        verifier = self.publication_verifier
        publication_verifier = verifier
        if reference and verifier is not None:

            async def verify_exact(
                provider: str, repository: str, contract: str, digest: str
            ) -> bool:
                """Keep signed inspection bound to its requested immutable digest."""
                return digest == reference and await verifier(
                    provider, repository, contract, digest
                )

            publication_verifier = verify_exact
        try:
            digest = await self._runner_image(
                reference=reference,
                publication_verifier=publication_verifier,
                refresh=True,
            )
            return [], digest if "@sha256:" in digest else None
        except GcpBatchRefused as exc:
            reason = str(exc)
        except RunnerPublicationConfigurationError as exc:
            reason = f"runner_publication_configuration: {exc}"
        except Exception as exc:  # Codex review round 1 #2: never 500 readiness
            logger.warning(
                "gcpbatch contract probe failed: %s: %s", type(exc).__name__, exc
            )
            reason = f"gcpbatch_probe_failed: {type(exc).__name__}: {exc}"
        return [reason], None

    # -- plumbing --------------------------------------------------------

    async def client_channels(self) -> GcpBatchClients:
        """Share trusted estate clients with purpose-specific VM runners."""
        return await self._c()

    async def _c(self) -> GcpBatchClients:
        """Job-local copies lazily acquire the registered owner's client bundle."""
        if self._clients_owner is not self:
            return await self._clients_owner._c()
        async with self._clients_lock:
            if self._closed:
                raise RuntimeError("GCP Batch runner is closed")
            if self._clients is None:
                self._clients = await self._clients_factory()
            return self._clients

    async def _resolve_image(
        self,
        reference: str,
        setting: str = "GE_GCPBATCH__RUNNER_IMAGE",
        *,
        raise_missing: bool = False,
    ) -> str:
        """Resolve tags or confirm live pins, naming the setting on ordinary refusal."""
        clients = await self._c()
        if clients.images is None:
            return reference
        if "@sha256:" in reference:
            await self._confirm_pin(
                clients.images, reference, setting, raise_missing=raise_missing
            )
            return reference
        try:
            return await clients.images.digest_for(reference)
        except ImageMissingError as exc:
            if raise_missing:
                raise
            logger.warning("image tag not resolved: %s", exc)
            return reference
        except (ImageResolveError, ValueError) as exc:
            # The launch must not wait on a lookup the worker's own role may not
            # allow (403 on 2026-09-03); also catches split_reference's bare ValueError.
            logger.warning("image tag not resolved: %s", exc)
            return reference

    async def _runner_image(
        self,
        *,
        reference: str | None = None,
        publication_verifier: PublicationVerifier | None = None,
        refresh: bool = False,
    ) -> str:
        """The digest every phase launches. A job pin skips the registry; a tag
        is still resolved and refused when its toolchain does not match."""
        reference = reference or self._job_runner_image or self._settings.runner_image
        assert reference
        if (
            not refresh
            and reference == self._job_runner_image
            and "@sha256:" in reference
        ):
            return reference
        publication_verifier = publication_verifier or self.publication_verifier
        try:
            images = (await self._c()).images
            fresh = getattr(images, "fresh_digest_for", None)
            if refresh:
                if fresh is None:
                    raise ImageResolveError("runner image fresh resolution unavailable")
                digest = await fresh(reference)
            else:
                digest = await self._resolve_image(reference, raise_missing=True)
            if digest == reference and "@sha256:" not in reference:
                logger.warning(
                    "runner image contract not checked: %s unresolved", reference
                )
                return digest
            mismatch = await self._check_source_commit(
                reference, digest, refresh=refresh
            )
            if (
                mismatch is None
                and publication_verifier is not None
                and digest != self._settings.runner_image
            ):
                contract = await asyncio.to_thread(worker_runner_contract_digest)
                if not contract or not await publication_verifier(
                    "gcpbatch", repository_of(reference), contract, digest
                ):
                    mismatch = (
                        f"runner_image_unverified: {digest} "
                        "has no trusted signed publication"
                    )
        except ImageMissingError as exc:
            publication = await compatible_publication(
                (await self._c()).images,
                reference,
                "gcpbatch",
                publication_verifier=publication_verifier,
                refresh=refresh,
            )
            if publication is None:
                raise GcpBatchRefused(
                    f"runner_image_missing: {reference}; "
                    "repoint GE_GCPBATCH__RUNNER_IMAGE to a tag or a live digest"
                ) from exc
            candidate, published = publication
            digest = candidate
            mismatch = await self._check_source_commit(
                candidate,
                candidate,
                refresh=refresh,
                published=published,
            )
        if mismatch is not None:
            publication = await compatible_publication(
                (await self._c()).images,
                reference,
                "gcpbatch",
                contract=await asyncio.to_thread(worker_runner_contract_digest),
                publication_verifier=publication_verifier,
                refresh=refresh,
            )
            if publication is None:
                raise GcpBatchRefused(mismatch)
            candidate, published = publication
            await self._check_source_commit(
                candidate,
                candidate,
                refresh=refresh,
                published=published,
            )
            return candidate
        return digest

    @staticmethod
    async def _confirm_pin(
        images: Any, reference: str, setting: str, *, raise_missing: bool = False
    ) -> None:
        """Missing runner pins may recover; ordinary pins refuse and transport
        faults remain tolerated."""
        confirm = getattr(images, "confirm", None)
        if confirm is None:
            return
        try:
            await confirm(reference)
        except ImageNotFound as exc:
            if raise_missing:
                raise ImageMissingError(str(exc)) from exc
            raise GcpBatchRefused(
                f"image {reference} is gone from the registry ({exc}); "
                f"repoint {setting} to a tag or a live digest"
            ) from exc
        except (ImageResolveError, ValueError) as exc:
            logger.warning("runner image pin not confirmed: %s", exc)

    async def _check_source_commit(
        self,
        reference: str,
        digest: str,
        *,
        refresh: bool = False,
        published: ImageMetadata | None = None,
    ) -> str | None:
        """Return the image mismatch and log its provenance.
        Reuse metadata that `compatible_publication` already read."""
        metadata: ImageMetadata | None = published
        if metadata is None:
            clients = await self._c()
            if clients.images is None:
                if refresh:
                    raise ImageResolveError(
                        "runner image metadata resolver unavailable"
                    )
                return None
            metadata_for = getattr(clients.images, "metadata_for", None)
            if metadata_for is None:
                if refresh:
                    raise ImageResolveError(
                        "runner image metadata capability unavailable"
                    )
                return None  # an older ImageResolver implementation: nothing to read
            try:
                # One config read per check gives the labels and the entrypoint; a
                # later check reads it again instead of keeping it (Code rule 13).
                metadata = await metadata_for(digest)
            except ImageMissingError:
                if refresh:
                    raise
                metadata = None
            except (ImageResolveError, ValueError) as exc:
                if refresh:
                    raise
                logger.warning("runner image provenance not read: %s", exc)
                return None
        labels = metadata.labels if metadata is not None else {}
        raw_commit = labels.get(SOURCE_COMMIT_LABEL)
        image_commit = build_info.validate_commit(raw_commit)
        # 233a review round 3 #2: a malformed label is unreadable provenance,
        # never a value that reaches a git call.
        if (
            raw_commit is not None
            and image_commit is None
            and digest not in self._provenance_invalid_logged
        ):
            self._provenance_invalid_logged.add(digest)
            logger.warning(
                "runner image %s has a malformed ge.source_commit label: %r",
                digest,
                raw_commit,
            )
        mismatch = await self._contract_mismatch(
            digest, metadata, image_commit, refresh=refresh
        )
        if digest not in self._provenance_logged:
            self._provenance_logged.add(digest)
            logger.info(
                "runner image %s built from %s at %s",
                digest,
                image_commit or "unknown",
                labels.get(BUILT_AT_LABEL) or "unknown",
            )
        # 233a review #5: git probes are blocking subprocesses; keep them
        # off the event loop that every phase's own resolution runs on.
        worker_commit = await asyncio.to_thread(build_info.worker_source_commit)
        warning = await asyncio.to_thread(
            build_info.provenance_warning, image_commit, worker_commit
        )
        # 233a review #3: WARN at most once per digest -- `_runner_image()`
        # is called for every phase, not once per job.
        if warning is not None and digest not in self._provenance_warned:
            self._provenance_warned.add(digest)
            logger.warning("%s: %s", digest, warning)
        return mismatch

    async def _contract_mismatch(
        self,
        digest: str,
        metadata: ImageMetadata | None,
        source_commit: str | None,
        *,
        refresh: bool = False,
    ) -> str | None:
        """233c: `runner_image_behind_contract`, or `None`; logs an unknown
        worker side once per digest. Reading the lock stays off the event loop."""
        # An ordinary read of a missing image has no metadata, so no entrypoint check.
        if metadata is not None:
            wrong_provider = provider_reason(digest, metadata.entrypoint, "gcpbatch")
            if wrong_provider is not None:
                return wrong_provider
        labels = metadata.labels if metadata is not None else {}
        image_contract = image_contract_digest(labels)
        worker_contract = await asyncio.to_thread(worker_runner_contract_digest)
        if worker_contract is None and refresh:
            raise ImageResolveError("worker runner contract unavailable")
        if worker_contract is None and digest not in self._contract_unknown_logged:
            self._contract_unknown_logged.add(digest)
            logger.info("runner contract not compared for %s: worker unknown", digest)
        return contract_mismatch_reason(
            image_digest=digest,
            image_contract=image_contract,
            worker_contract=worker_contract,
            source_commit=source_commit,
            built_at=labels.get(BUILT_AT_LABEL),
            configured_reference=self._settings.runner_image,
            reference_setting="GE_GCPBATCH__RUNNER_IMAGE",
        )

    @staticmethod
    def inspect_preparation_slot(external_ref: str) -> RunnerPreparationSlot:
        """Describe the active GCP phase's allocation and durable slot claim."""
        typed = _parse_handle(external_ref, "external_ref")
        live = typed.live()
        return RunnerPreparationSlot(
            idle=(
                live.job_name is None
                and live.reservation is None
                and live.reservation_state in (None, "released")
                and (
                    live.runner_preparation_held_at is not None
                    or live.quota_held_at is not None
                    or typed.user_paused_at is not None
                )
            ),
            acquired_at=live.runner_preparation_slot_acquired_at,
        )

    @staticmethod
    def claim_preparation_slot(external_ref: str, acquired_at: datetime) -> str:
        """Serialize only the active phase's worker slot without resetting clocks."""
        typed = _parse_handle(external_ref, "external_ref")
        return _with_record(
            typed,
            typed.live().model_copy(
                update={"runner_preparation_slot_acquired_at": acquired_at}
            ),
        ).model_dump_json()

    async def restore_preparation_slot(self, external_ref: str) -> None:
        """Commit the worker's slot claim into the shared durable handle row."""
        await self._write_handle(_parse_handle(external_ref, "external_ref"))

    async def _prepare_launch_image(self) -> str | None:
        """Capture the fresh immutable image for this task's placement pass."""
        token = self._launch_runner_image.set(None)
        try:
            # Stack layer 6 binds production preparation in JobService.poll;
            # layer 4 supplies the phase-boundary hook.
            await prepare_before_launch()
            return self._launch_runner_image.get()
        finally:
            self._launch_runner_image.reset(token)

    async def _code_env(self) -> dict[str, str]:
        """Ship this worker's wheels to the shared CAS the VM already reads (U9)."""
        assert self._task_cas is not None
        store = f"gs://{self._task_cas.bucket}"

        def ship(clients: GcpBatchClients) -> Awaitable[dict[str, str]]:
            """Upload the wheels the CAS lacks and name them for the VM."""
            assert clients.tree_cas is not None, "no client for the shared CAS"
            return self._code.env(clients.tree_cas, store)

        return await self._provider_action("cas.code", ship)

    async def _platform_images(self) -> dict[str, str]:
        """Images every VM stages regardless of task: Harbor's egress sidecar under
        Harbor's own name, so a no-network verifier never builds it (no Docker Hub)."""
        reference = self._settings.egress_sidecar_image
        if not reference:
            return {}
        resolved = await self._resolve_image(
            reference, setting="GE_GCPBATCH__EGRESS_SIDECAR_IMAGE"
        )
        if "@sha256:" not in resolved:
            # Launching without it would let Harbor build the sidecar from
            # Docker Hub on the VM; that is a refusal at submit, never a fallback.
            raise GcpBatchRefused(
                f"egress sidecar image {reference} did not resolve to a digest"
            )
        return {sidecar_local_name(): resolved}

    async def close(self) -> None:
        """Only the registered owner shuts down the shared client bundle."""
        if self._clients_owner is not self:
            return
        async with self._clients_lock:
            self._closed = True
            clients = self._clients
            self._clients = None
        if clients is not None:
            await self._close_clients(clients)

    @staticmethod
    async def _close_clients(clients: GcpBatchClients) -> None:
        if clients.close is None:
            return
        try:
            await clients.close()
        except Exception:  # noqa: BLE001 -- shutdown must finish every boundary
            logger.warning("closing GCP client bundle failed", exc_info=True)

    async def _discard_clients(self, failed: GcpBatchClients) -> None:
        """Transport recovery replaces the owner's bundle for every copy."""
        if self._clients_owner is not self:
            await self._clients_owner._discard_clients(failed)
            return
        async with self._clients_lock:
            if self._clients is not failed:
                return
            self._clients = None
        await self._close_clients(failed)

    async def _provider_read(
        self,
        operation_name: str,
        operation: Callable[[GcpBatchClients], Awaitable[_T]],
    ) -> _T:
        """A read is replayed once on a fresh bundle after a transport fault."""
        clients = await self._c()
        first_error: Exception | None = None
        try:
            return await operation(clients)
        except Exception as exc:
            transport = _network_transport_class(exc)
            if transport is None:
                raise
            logger.warning(
                "GCP transport recovery operation=%s attempt=1 transport=%s",
                operation_name,
                transport,
            )
            first_error = exc
            await self._discard_clients(clients)
        await self._retry_sleep(self._retry_delay(1))
        retry_clients = await self._c()
        try:
            return await operation(retry_clients)
        except Exception as retry_exc:
            transport = _network_transport_class(retry_exc)
            if transport is not None:
                await self._discard_clients(retry_clients)
                logger.warning(
                    "GCP transport recovery exhausted operation=%s "
                    "attempt=2 transport=%s",
                    operation_name,
                    transport,
                )
            raise retry_exc from first_error

    async def _provider_action(
        self,
        operation_name: str,
        operation: Callable[[GcpBatchClients], Awaitable[_T]],
    ) -> _T:
        """An action is never replayed; a transport fault only rebuilds the bundle."""
        clients = await self._c()
        try:
            return await operation(clients)
        except Exception as exc:
            transport = _network_transport_class(exc)
            if transport is not None:
                logger.warning(
                    "GCP action not replayed operation=%s attempt=1 transport=%s",
                    operation_name,
                    transport,
                )
                await self._discard_clients(clients)
            raise

    # -- provider calls, every one through the recovery layer ---------------

    async def _reserve_capacity(
        self, name: str, *, zone: str, machine_type: str
    ) -> ReservationHold | None:
        async def reserve(clients: GcpBatchClients) -> ReservationHold | None:
            if clients.reservations is None:
                return None
            return await clients.reservations.reserve(
                name, zone=zone, machine_type=machine_type
            )

        return await self._provider_action("reservations.reserve", reserve)

    async def _find_reservation(self, name: str) -> ReservationHold | None:
        async def find(clients: GcpBatchClients) -> ReservationHold | None:
            if clients.reservations is None:
                return None
            return await clients.reservations.find(name)

        return await self._provider_read("reservations.find", find)

    async def _list_reservations(self) -> list[tuple[str, str]]:
        async def list_all(clients: GcpBatchClients) -> list[tuple[str, str]]:
            if clients.reservations is None:
                return []
            return await clients.reservations.list_reservations("ge-")

        return await self._provider_read("reservations.list", list_all)

    async def _release_reservation(self, name: str, *, zone: str) -> None:
        async def release(clients: GcpBatchClients) -> None:
            if clients.reservations is not None:
                await clients.reservations.release(name, zone=zone)

        await self._provider_action("reservations.release", release)

    async def _in_use_count(self, name: str, *, zone: str) -> int:
        async def in_use(clients: GcpBatchClients) -> int:
            if clients.reservations is None:
                return 0
            return await clients.reservations.in_use_count(name, zone=zone)

        return await self._provider_read("reservations.in_use", in_use)

    async def _create_job(self, request: BatchJobRequest) -> BatchJobView:
        return await self._provider_action(
            "batch.create", lambda clients: clients.batch.create_job(request)
        )

    async def _get_job(self, name: str) -> BatchJobView:
        return await self._provider_read(
            "batch.get", lambda clients: clients.batch.get_job(name)
        )

    async def _looked(self, record: PhaseRecord, view: BatchJobView) -> PhaseRecord:
        """*record* with what *view* says, and once the phase ran, when Google began
        billing its machine; a read that failed is made again at the next look."""
        record = _merge_view(record, view)
        if record.running_at is None or record.machine_started_at is not None:
            return record
        clients = await self._c()
        started = await billed_start(view, clients.batch.machine_started)
        return record.model_copy(update={"machine_started_at": started})

    async def _with_preemptions(
        self, typed: GcpBatchHandle, record: PhaseRecord, view: BatchJobView
    ) -> PhaseRecord:
        """Record exit-50001 slices once when a non-operator Spot phase terminates."""
        if (
            typed.operator_id is not None
            or self._provisioning_of(typed) != "SPOT"
            or view.state not in TERMINAL_STATES
            or view.task_group is None
            or record.preemption_checked
        ):
            return record
        try:
            clients = await self._c()
            found = await clients.batch.task_preemptions(view.task_group)
        except Exception as exc:  # noqa: BLE001 -- usage metering must not fail a run
            logger.warning("preemption read failed for %s: %s", view.name, exc)
            return record
        if found is None:
            return record.model_copy(update={"preemption_checked": True})
        return record.model_copy(
            update={
                "preempted_slices": [
                    PreemptedSliceRecord(running_at=s.running_at, ended_at=s.ended_at)
                    for s in found.preempted_slices
                ],
                "preempted": found.final_preempted,
                "final_running_at": (
                    found.final_running_at if found.preempted_slices else None
                ),
                "preemption_checked": True,
            }
        )

    async def _list_jobs(
        self, label_filter: str, *, regions: list[str]
    ) -> list[BatchJobView]:
        return await self._provider_read(
            "batch.list",
            lambda clients: clients.batch.list_jobs(label_filter, regions=regions),
        )

    async def _cancel_job(self, name: str) -> None:
        await self._provider_action(
            "batch.cancel", lambda clients: clients.batch.cancel_job(name)
        )

    async def _delete_job(self, name: str) -> None:
        await self._provider_action(
            "batch.delete", lambda clients: clients.batch.delete_job(name)
        )

    async def _read_named(self, name: str) -> bytes:
        return await self._provider_read(
            "objects.read", lambda clients: clients.named.read(name)
        )

    async def _write_named(self, name: str, data: bytes) -> None:
        await self._provider_action(
            "objects.write", lambda clients: clients.named.write(name, data)
        )

    def _tree_store(
        self, clients: GcpBatchClients, trees: CasLocation | None, job_id: UUID
    ) -> ObjectStorage:
        """The shared CAS holding a handle's *trees*; a pre-U9 job's trees were copied
        into it, so no job reads trees from the batch bucket."""
        location = tree_location(trees, cas=self._task_cas)
        if clients.tree_cas is None:
            raise RuntimeError(
                f"job {job_id} keeps its trees in the shared CAS "
                f"({location.bucket}) and this worker has no client for it"
            )
        if location != self._task_cas:
            # The handle's record wins; this worker's CAS client reads only its bucket.
            raise RuntimeError(
                f"job {job_id} keeps its trees in {location.bucket}, not this "
                f"worker's CAS ({self._task_cas.bucket if self._task_cas else None})"
            )
        return clients.tree_cas

    def _runner_account(self, dedicated_account: str | None) -> str:
        """Use the shared runner only when the job has no dedicated account."""
        account = (
            self._settings.runner_service_account
            if dedicated_account is None
            else dedicated_account
        )
        assert account, "Batch runner service account must be set"
        return account

    async def _ensure_secret(
        self,
        secret_id: str,
        payload: bytes,
        *,
        runner_service_account: str | None,
        labels: dict[str, str],
        held: bool = False,
        existing_version: str | None = None,
    ) -> str:
        """Bind the job secret to the same identity that Batch launches; *held* keeps
        it to the worker alone."""
        accessor = None if held else self._runner_account(runner_service_account)
        return await self._provider_action(
            "secrets.ensure",
            lambda clients: clients.secrets.ensure_secret(
                secret_id,
                payload,
                accessor=accessor,
                labels=labels,
                existing_version=existing_version,
            ),
        )

    async def _promote_secret(
        self, secret_id: str, payload: bytes, *, expected_prior: bytes
    ) -> str:
        """Add *payload* onto existing *secret_id* from exact *expected_prior*."""
        return await self._provider_action(
            "secrets.promote",
            lambda clients: clients.secrets.promote_secret(
                secret_id, payload, expected_prior=expected_prior
            ),
        )

    async def _list_secret_ids(self, prefix: str) -> list[str]:
        return await self._provider_read(
            "secrets.list", lambda clients: clients.secrets.list_secret_ids(prefix)
        )

    async def _delete_secret_id(self, secret_id: str) -> None:
        await self._provider_action(
            "secrets.delete", lambda clients: clients.secrets.delete_secret(secret_id)
        )

    async def ensure_ready(self) -> None:
        if self._settings.missing():
            return  # refused per job at submit, with the names spelled out
        await self._c()

    async def capacity_client(self) -> CapacityClient | None:
        """KTD3: the worker sizes a group's shared decision against live headroom."""
        return (await self._c()).capacity

    def job_dir(self, job_id: UUID) -> Path:
        return self._work_dir / str(job_id)

    def _output_dir(self, typed: GcpBatchHandle) -> Path:
        """Where the job's Harbor result lands: the grading phase's tree."""
        phase = typed.grading_phase()
        return (
            self.job_dir(typed.job_id)
            / phase.value
            / LOCAL_JOBS_SUBDIR
            / str(typed.job_id)
        )

    async def _write_handle(self, handle: GcpBatchHandle) -> None:
        """Keep the handle as the job's row before the provider call it precedes."""
        prior = None
        if self._meter is not None:
            try:  # read only for the meter, which never refuses a launch
                raw = await self._handles.load(handle.job_id)
                prior = _parse_handle(raw, "runner_handles row") if raw else None
            except Exception:  # noqa: BLE001 -- the terminal sweep closes what it misses
                logger.warning("prior handle unreadable for %s", handle.job_id)
        await self._handles.save(
            handle.job_id, PROVIDER, handle.model_dump_json(indent=2)
        )
        if self._meter is not None:
            for attempt_key, running_at in _phase_starts(handle):
                await self._meter.started(attempt_key, running_at)
            for ending in _phase_endings(prior, handle, self._clock()):
                await self._meter.ended(ending)

    async def read_typed_handle(self, job_id: UUID) -> GcpBatchHandle | None:
        """None when no handle was kept; `GcpBatchRefused` for a newer schema or an
        unreadable one."""
        raw = await self._handles.load(job_id)
        if raw is None:
            return None
        return await self._adopt_fallback_pending(
            _parse_handle(raw, "runner_handles row")
        )

    async def _adopt_fallback_pending(self, typed: GcpBatchHandle) -> GcpBatchHandle:
        """v1's `fallback_pending` needs settings to name a target; finish it here."""
        if not typed.fallback_pending:
            return typed
        record = typed.live()
        region = record.region or typed.region
        live_type = record.machine_type or self._machine_type_of(typed)
        fallbacks = self._settings.machine_type_candidates(live_type)[1:]
        target = AdvanceTarget(
            candidate_index=next(
                (
                    i
                    for i, c in enumerate(self._settings.placements)
                    if c.region == region
                ),
                0,
            ),
            region=region,
            zone=record.zone,
            machine_type=fallbacks[0] if fallbacks else live_type,
        )
        typed = typed.model_copy(
            update={"advance_pending": target, "fallback_pending": False}
        )
        await self._write_handle(typed)
        return typed

    async def read_handle(self, job_id: UUID) -> RunHandle | None:
        """The job's handle from its row as a running `RunHandle`, or None."""
        typed = await self.read_typed_handle(job_id)
        return None if typed is None else self._run_handle(typed, RunStatus.RUNNING)

    async def _rehydrate(self, handle: RunHandle) -> GcpBatchHandle:
        """The typed handle for *handle*: its row, else its `external_ref`."""
        typed = await self.read_typed_handle(handle.job_id)
        if typed is not None:
            return typed
        if handle.external_ref:
            return await self._adopt_fallback_pending(
                _parse_handle(handle.external_ref, "external_ref")
            )
        raise GcpBatchRefused(f"no gcpbatch handle for job {handle.job_id}")

    def _run_handle(
        self,
        typed: GcpBatchHandle,
        status: RunStatus,
        *,
        error: str | None = None,
        finished: bool = False,
        failure: tuple[str, str, bool] | None = None,
    ) -> RunHandle:
        stage, reason, retryable = failure or (None, None, None)
        running = status is RunStatus.RUNNING
        return RunHandle(
            job_id=typed.job_id,
            status=status,
            external_ref=typed.model_dump_json(),
            output_dir=self._output_dir(typed),
            # 183: `started_at` means container boot (Batch RUNNING), not job
            # creation; `capacity_acquired_at` is the earlier, distinct stage.
            started_at=typed.agent.running_at,
            capacity_acquired_at=typed.agent.capacity_acquired_at,
            finished_at=self._clock() if finished else None,
            error=error,
            # 182: the retained digest plus the job id whose CAS layout it
            # uses -- its own id, or regrade_source_job_id for a regrade.
            retained_output_ref=(
                f"cas:{typed.agent.output_digest}:"
                f"{typed.regrade_source_job_id or typed.job_id}"
                if typed.agent.output_digest
                else None
            ),
            group_cancelled_at=(
                typed.grader_cancel_requested_at
                if status is RunStatus.CANCELLED
                else None
            ),
            failure_stage=stage,
            failure_reason=reason,
            failure_retryable=retryable,
            next_look_at=self._next_look(typed) if running else None,
            # A hop keeps its ended job's name until its next job: no event can come.
            # Review note: it also keeps its VM slot, so capacity counts stay as they
            # are and its next launch claims none. It can wait behind an older held
            # sibling; a stall needs every slot held by such hops with no live VM.
            parked_for_pause=running and typed.user_paused_at is not None,
            placement_held=running
            and typed.user_paused_at is None
            and (
                typed.live().job_name is None or typed.live().state in TERMINAL_STATES
            ),
        )

    def _next_look(self, typed: GcpBatchHandle) -> datetime | None:
        """The earliest deadline a live phase reaches with no Batch event: its
        placement or quota-hold ceiling, or a SCHEDULED stall's timeout."""
        record = typed.live()
        if (
            record.state == RUNNING
            or record.runner_preparation_held_at is not None
            or typed.pause_cancel_requested_at is not None
            or typed.grader_cancel_job_name is not None
            or typed.user_paused_at is not None
        ):
            return None
        target = typed.advance_pending
        quota_release = (
            target if target is not None and target.release_for_quota else None
        )
        consumed = record.reservation_state == "consumed"
        if record.state in LIVE_STATES and (
            (consumed and (record.running_at is not None or typed.budget_expired))
            or (
                quota_release is not None
                and (
                    quota_release.quota_held_before_running is not None
                    or typed.budget_expired
                )
            )
        ):
            return None
        looks = []
        if record.quota_held_at is not None:
            ceiling = timedelta(seconds=self._settings.quota_hold_total_seconds)
            looks.append(record.quota_held_at + ceiling)
        elif typed.placement_started_at is not None:
            ceiling = timedelta(seconds=self._settings.placement_total_seconds)
            looks.append(typed.placement_started_at + ceiling)
        since = record.scheduled_at or record.created_at
        if (
            record.state == SCHEDULED
            and since is not None
            and quota_release is None
            and not consumed
        ):
            timeout = timedelta(seconds=self._settings.placement_timeout_seconds)
            looks.append(since + timeout)
        return min(looks, default=None)

    # -- submit ----------------------------------------------------------

    def _task_digests(self, config: dict[str, Any]) -> list[str]:
        """The CAS digest of every task in *config*; a path task is refused."""
        digests: list[str] = []
        for task in config.get("tasks") or []:
            digest = task_reference_digest(str(task.get("path", "")))
            if digest is None:
                raise GcpBatchRefused(
                    "every task must be a digest-materialised bundle; "
                    f"{task.get('path')!r} is not"
                )
            digests.append(digest)
        if not digests:
            raise GcpBatchRefused("job names no tasks")
        return digests

    def _agent_config(
        self, spec: JobSpec, digests: list[str], *, graded_in_place: bool = False
    ) -> dict[str, Any]:
        """The agent phase's Harbor config; its verifier stays on only when the phase
        grades in place, since otherwise the grader job regrades its output."""
        config = copy.deepcopy(spec.harbor_job_config)
        for task, digest in zip(config.get("tasks") or [], digests, strict=True):
            task["path"] = f"{TASK_PATH_SCHEME}{digest}"
        # Review note (PR 840): a shared verifier runs in the agent's container with its
        # judge credentials, as `harbor run` and the local Docker lane run it. GE runs
        # what task.toml says; a task that keeps its judge from agent code declares
        # `environment_mode = "separate"`, which gets its own container even in place.
        if not graded_in_place:
            verifier = dict(config.get("verifier") or {})
            verifier["disable"] = True
            config["verifier"] = verifier
        config.pop("source_jobs", None)
        # Harbor's debug logging lands in the shipped trial.log; a remote run
        # has no other console to read.
        config.setdefault("debug", True)
        return config

    def _grader_config(self, agent: dict[str, Any]) -> dict[str, Any]:
        config = copy.deepcopy(agent)
        verifier = dict(config.get("verifier") or {})
        verifier.pop("disable", None)
        config["verifier"] = verifier
        config["source_jobs"] = [
            {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
        ]
        # Regrade runs Harbor's NopAgent; an exact agent matrix is not replayed.
        config.pop("agents", None)
        config.pop("n_attempts", None)
        # Nor is a package's launcher: it starts agents, and only they are its work.
        config.pop(START_SH_KEY, None)
        return config

    def _phase_manifest(
        self,
        spec: JobSpec,
        phase: BatchPhase,
        config: dict[str, Any],
        digests: list[str],
        images: dict[str, str],
        *,
        regrade: _RegradeReference | None = None,
    ) -> PhaseManifest:
        """Project public agent data only onto the phase that runs the agent."""
        assert self._task_cas is not None
        agent = phase is BatchPhase.AGENT
        team = spec.team_execution if agent else None
        grader = None
        if spec.team_regrade:
            installed = installed_team_operator(self._settings)
            if installed is None or regrade is None or len(digests) != 1:
                raise GcpBatchRefused("hosted team regrade requires one approved task")
            grader = TeamRegrade(
                contract_id=installed.contract_id, task_digest=digests[0]
            )
            config = {
                "tasks": [{"path": TASK_PATH_SCHEME + digests[0]}],
                "source_jobs": config["source_jobs"],
            }
        elif team is not None:
            if config.get("agents") != [{"name": team.harness}] or digests != [
                team.task_digest
            ]:
                raise GcpBatchRefused(
                    "hosted team requires one matching task and agent"
                )
            config = {
                "tasks": [{"path": TASK_PATH_SCHEME + team.task_digest}],
                "agents": config["agents"],
                "n_attempts": 1,
            }
        single = (
            grader is not None
            or team is not None
            or (regrade is None and is_team_job_config(spec.harbor_job_config))
        )
        launcher_inputs = None
        chosen = config.get(START_SH_KEY)
        if agent and isinstance(chosen, dict) and "launcher_inputs" in chosen:
            # start_sh_picks freezes the server's declaration after seat admission.
            # Keep it on the job for replay but off the launcher's own config.
            launch = chosen.copy()
            launcher_inputs = FrozenLauncherInputs.model_validate(
                launch.pop("launcher_inputs")
            )
            config = config | {START_SH_KEY: launch}
        return PhaseManifest(
            launcher_inputs=launcher_inputs,
            schema_version=3 if grader else 2 if team is not None else 1,
            team_regrade=grader,
            team_execution=team,
            job_id=spec.job_id,
            phase=phase,
            harbor_job_config=config,
            task_archive_digests=digests,
            skill_overlay_digests=skill_reference_digests(config),
            task_cas=self._task_cas,
            tree_cas=self._task_cas,
            source_output_digest=regrade.source_output_digest if regrade else None,
            source_job_id=regrade.source_job_id if regrade else None,
            source_trial_name=regrade.trial_name if regrade else None,
            extra_env=dict(spec.extra_env),
            images=images,
            model_route=(
                _MODEL_ROUTE.dump_python(spec.model_route, mode="json")
                if agent and spec.model_route is not None
                else None
            ),
            gateway_channel=config.get("gateway_channel"),
            submitted_by=spec.submitted_by,
            n_concurrent_trials=1 if single else self._n_concurrent_trials,
        )

    def _operator_payload(
        self, spec: JobSpec, manifest: PhaseManifest, runner_image: str
    ) -> SecretPayload:
        """Approve a single public phase through its separate per-job secret."""
        payload = SecretPayload.for_phase(spec, manifest.phase)
        if manifest.team_execution is not None or manifest.team_regrade is not None:
            installed = installed_team_operator(self._settings)
            if installed is None:
                raise GcpBatchRefused("hosted team execution is not enabled")
            approval = OperatorApproval(
                installed=installed,
                runner_image=runner_image,
                manifest_digest=manifest.digest(),
                contract=spec.team_contract,
            )
            try:
                approval.bind(manifest)
            except ValueError:
                raise GcpBatchRefused("invalid hosted team operator binding") from None
            payload.approval = approval
        return payload

    def _job_request(
        self,
        job_id: UUID,
        phase: BatchPhase,
        *,
        secret_version: str,
        team_operator: bool = False,
        machine_type: str,
        boot_image: str,
        provisioning_model: str,
        runner_service_account: str | None = None,
        attempt: int = 0,
        region: str | None = None,
        subnetwork: str | None = None,
        skip_quota_check: bool = False,
        runner_image: str | None = None,
        boot_disk_gb: int | None = None,
        code_env: dict[str, str] | None = None,
        max_run_seconds: int | None = None,
        limits_env: dict[str, str] | None = None,
        user_id: str | None = None,
        organization_id: str | None = None,
    ) -> BatchJobRequest:
        """One phase's Batch job request; *max_run_seconds* replaces the settings'
        `max_run_seconds` with the limit derived from the task's declared clocks."""
        s = self._settings
        assert s.project and s.region and s.bucket and s.runner_image
        runner_image = runner_image or s.runner_image
        region = region or s.region
        args = [
            "--phase",
            phase.value,
            "--job-id",
            str(job_id),
            "--bucket",
            s.bucket,
            "--project",
            s.project,
        ]
        if s.registry_host:
            args.extend(["--registry-host", s.registry_host])
        labels = {
            MANAGED_LABEL: "true",
            JOB_LABEL: str(job_id),
            PHASE_LABEL: phase.value,
        }
        if skip_quota_check:
            labels[SKIP_QUOTA_LABEL] = "true"
        return BatchJobRequest(
            job_id=batch_job_id(job_id, phase, attempt),
            image=runner_image,
            args=args,
            # The bootstrap installs this worker's verified wheel before the phase;
            # pre-bootstrap images are refused rather than running an old reader.
            secret_env={},
            plain_env={
                "GE_RUNNER_IMAGE": runner_image,
                **(code_env or {}),
                **(limits_env or {}),
                SECRET_VERSION_ENV_NAME: secret_version,
            },
            boot_image=boot_image,
            boot_disk_gb=boot_disk_gb or s.boot_disk_gb,
            provisioning_model=provisioning_model,
            service_account=self._runner_account(runner_service_account),
            machine_type=machine_type,
            max_run_seconds=max_run_seconds or s.max_run_seconds,
            labels=labels,
            region=region,
            user_id=user_id,
            organization_id=organization_id,
            notification_topic=s.events_topic,
            network=_network_path(s.network),
            external_ip=s.external_ip,
            isolate_workload_metadata=True,
            team_operator=team_operator,
            # The home subnetwork exists in the home region only (Devin r10).
            subnetwork=_subnetwork_path(
                subnetwork or (s.subnetwork if region == s.region else None), region
            ),
        )

    # -- placement (164 U4) -----------------------------------------------

    def _reserving(self, clients: GcpBatchClients, typed: GcpBatchHandle) -> bool:
        """Spot VMs cannot consume on-demand reservations; STANDARD reserves first."""
        return bool(
            self._settings.reserve_first
            and clients.reservations is not None
            and self._provisioning_of(typed) == "STANDARD"
        )

    def _budget_expired(self, typed: GcpBatchHandle) -> bool:
        """Check placement expiry; runner preparation suspends this budget."""
        if typed.live().runner_preparation_held_at is not None:
            return False
        started = typed.placement_started_at
        if started is None:
            return False
        held_since = typed.live().quota_held_at
        if held_since is not None:
            # Our own quota is queueing behind siblings, not absent capacity
            # (4 of 23 jobs, 2026-09-04); its own, longer ceiling still applies.
            ceiling = self._settings.quota_hold_total_seconds
            return (self._clock() - held_since).total_seconds() >= ceiling
        limit = self._settings.placement_total_seconds
        return (self._clock() - started).total_seconds() >= limit

    async def _track_quota_hold(
        self,
        typed: GcpBatchHandle,
        stall: tuple[str, str] | None,
        observer: PlacementObserver | None,
    ) -> GcpBatchHandle:
        """Mark the live attempt quota-held while Batch reports our quota check,
        or while the group's own wave data says the pacer is global (180)."""
        held = (stall is not None and stall[1] == "QUOTA_CHECK") or (
            await self._globally_paced_now(typed, observer)
        )
        return self._apply_quota_hold(typed, held)

    def _clear_idle_preparation_slot(self, typed: GcpBatchHandle) -> GcpBatchHandle:
        """Clear a shared slot only when this phase retains no cloud allocation."""
        record = typed.live()
        if (
            record.job_name is None
            and record.reservation is None
            and record.reservation_state in (None, "released")
            and record.runner_preparation_slot_acquired_at is not None
        ):
            record = record.model_copy(
                update={"runner_preparation_slot_acquired_at": None}
            )
            return _with_record(typed, record)
        return typed

    def _apply_quota_hold(self, typed: GcpBatchHandle, held: bool) -> GcpBatchHandle:
        """The quota-held transition itself, so a caller that already knows
        `held` (fobS0's no-Batch-job wait) need not fake a stall/observer."""
        if held:
            typed = self._clear_idle_preparation_slot(typed)
        record = typed.live()
        if held and record.quota_held_at is None:
            logger.warning(
                "batch %s %s held by project quota; placement budget paused",
                typed.job_id,
                typed.phase.value,
            )
            return _with_record(
                typed, record.model_copy(update={"quota_held_at": self._clock()})
            )
        if not held and record.quota_held_at is not None:
            updated = _with_record(
                typed, record.model_copy(update={"quota_held_at": None})
            )
            if typed.placement_started_at is not None:
                paused = self._clock() - record.quota_held_at
                updated = updated.model_copy(
                    update={"placement_started_at": typed.placement_started_at + paused}
                )
            return updated
        return typed

    def _apply_preparation_hold(
        self, typed: GcpBatchHandle, held: bool
    ) -> GcpBatchHandle:
        """Pause placement and quota clocks while the runner publication is pending."""
        record = typed.live()
        if held and record.runner_preparation_held_at is None:
            return _with_record(
                typed,
                record.model_copy(update={"runner_preparation_held_at": self._clock()}),
            )
        if not held and record.runner_preparation_held_at is not None:
            paused = self._clock() - record.runner_preparation_held_at
            updated = _with_record(
                typed,
                record.model_copy(
                    update={
                        "runner_preparation_held_at": None,
                        "quota_held_at": record.quota_held_at + paused
                        if record.quota_held_at
                        else None,
                    }
                ),
            )
            if typed.placement_started_at is not None:
                updated = updated.model_copy(
                    update={"placement_started_at": typed.placement_started_at + paused}
                )
            return updated
        return typed

    def _try_list(
        self,
        candidate: PlacementCandidate,
        requested: str,
        *,
        override: bool = True,
        derived: bool = False,
    ) -> list[str]:
        """One rule with the worker's group sizing: `placement.try_list`.

        A derived type resizes each fallback in its family; a small one is dropped."""
        shapes = try_list(candidate, requested if override else None)
        if not (override and derived):
            return shapes
        return [m for m in (fit_to(shape, requested) for shape in shapes) if m]

    async def _eligible(
        self,
        clients: GcpBatchClients,
        machine_types: Iterable[str],
        *,
        settings: GcpBatchSettings,
        provisioning_model: str = "STANDARD",
        boot_disk_gb: int | None = None,
    ) -> dict[str, dict[int, EligibleCandidate]]:
        """Each type's eligible candidates under `settings`, keyed by index."""
        s = settings
        out: dict[str, dict[int, EligibleCandidate]] = {}
        for machine_type in dict.fromkeys(machine_types):
            if clients.capacity is None:
                out[machine_type] = {
                    index: as_eligible(index, c, machine_type)
                    for index, c in enumerate(s.placements)
                    if _region_sells(c, machine_type)
                }
                continue
            found = await eligible_candidates(
                s,
                clients.capacity,
                machine_type=machine_type,
                vm_count=1,
                provisioning_model=provisioning_model,
                boot_disk_gb=boot_disk_gb,
            )
            out[machine_type] = {e.index: e for e in found}
        return out

    async def _positions(
        self,
        clients: GcpBatchClients,
        typed: GcpBatchHandle,
        *,
        reserving: bool,
        also: frozenset[str] = frozenset(),
    ) -> list[_Position]:
        """Every place the live phase may try, in declared order (R2, KTD10); the
        group's capacity ranking (183) arrives via `target`/`follow`."""
        s = self._placement_settings(typed)
        requested = self._machine_type_of(typed)
        override, derived = _chosen(typed)
        tries = [
            self._try_list(candidate, requested, override=override, derived=derived)
            for candidate in s.placements
        ]
        eligible = await self._eligible(
            clients,
            [
                requested,
                *(m for c in s.placements for m in c.machine_types),
                *(m for shapes in tries for m in shapes),
            ],
            settings=s,
            provisioning_model=self._provisioning_of(typed),
            boot_disk_gb=self._boot_disk_of(typed),
        )
        out: list[_Position] = []
        for index, candidate in enumerate(s.placements):
            # frvNr/frzvn: only an observer-directed shape (`also`) may extend an
            # explicit request's try-list; ordinary placement never does.
            shapes = tries[index]
            extra = [t for t in candidate.machine_types if t in also]
            for machine_type in dict.fromkeys([*shapes, *extra]):
                match = eligible[machine_type].get(index)
                if match is None:
                    continue
                zones: list[str | None] = (
                    list(match.zones) or [None] if reserving else [None]
                )
                for zone in zones:
                    out.append(
                        _Position(
                            candidate_index=index,
                            region=candidate.region,
                            subnetwork=candidate.subnetwork,
                            machine_type=machine_type,
                            zone=zone,
                        )
                    )
        return out

    def _position_of_hold(self, hold: ReservationHold) -> _Position:
        for index, candidate in enumerate(self._settings.placements):
            if hold.zone in candidate.zones or hold.zone.startswith(candidate.region):
                return _Position(
                    candidate_index=index,
                    region=candidate.region,
                    subnetwork=candidate.subnetwork,
                    machine_type=hold.machine_type,
                    zone=hold.zone,
                )
        return _Position(
            candidate_index=0,
            region=hold.zone.rsplit("-", 1)[0],
            subnetwork=None,
            machine_type=hold.machine_type,
            zone=hold.zone,
        )

    async def _probe(
        self, clients: GcpBatchClients, name: str, position: _Position
    ) -> tuple[ReservationHold | None, str, str | None]:
        """One reservation insert: (hold, outcome, reason_code)."""
        assert clients.reservations is not None and position.zone is not None
        try:
            hold = await self._reserve_capacity(
                name, zone=position.zone, machine_type=position.machine_type
            )
        except Exception as exc:  # noqa: BLE001 -- not-offered is an answer (KTD10)
            if any(mark in str(exc) for mark in _NOT_OFFERED_MARKS):
                logger.warning(
                    "%s not offered in %s: %s",
                    position.machine_type,
                    position.zone,
                    exc,
                )
                return None, "not_offered", "MACHINE_TYPE_NOT_OFFERED"
            # Classified here only: placement's `_denied` would read a 403 as IAM.
            failure = next(
                (row for row in _INSERT_FAILURE_MARKS if row[0] in str(exc)), None
            )
            if failure is None:
                raise
            logger.warning(
                "%s insert in %s failed (%s); waiting for the next poll: %s",
                position.machine_type,
                position.zone,
                failure[1],
                exc,
            )
            return None, failure[1], failure[0]
        if hold is None:
            return None, "stockout", "ZONE_RESOURCE_POOL_EXHAUSTED"
        return hold, "held", None

    async def _place(
        self, typed: GcpBatchHandle, observer: PlacementObserver | None
    ) -> RunHandle:
        """Reserving -> Creating for the live phase; every insert is budget-checked."""
        if typed.operator_id is not None and not typed.cancel_requested:
            installed = installed_team_operator(self._settings)
            if installed is None or installed.contract_id != typed.operator_id:
                raise GcpBatchRefused("hosted team execution is not enabled")
        clients = await self._c()
        s = self._placement_settings(typed)
        record = typed.live()
        attempt = _next_attempt(record)
        phase = typed.phase.value
        if typed.cancel_requested or await _cancel_wanted(observer):
            await self._release_left_behind(typed)
            return await self._terminal(typed, RunStatus.CANCELLED, None)
        if (cancel_at := await _group_grader_cancel_at(typed, observer)) is not None:
            target = typed.advance_pending
            if target is not None:
                adopted = await self._adopt_intended(
                    clients,
                    typed,
                    target,
                    attempt,
                    reserving=clients.reservations is not None,
                    cancel_observer=observer,
                )
                if adopted is not None:
                    return adopted
            return await self._finish_group_grader_cancel(typed, cancel_at)
        paused = await _group_pause_at(typed, observer)
        if typed.user_paused_at is not None:
            if paused:
                # A Resume coalesced with another Pause did no placement work.
                # Keep the original clock until a pass observes Resume.
                return self._run_handle(typed, RunStatus.RUNNING)
            parked_at, resumed_at = typed.user_paused_at, self._clock()
            typed = typed.model_copy(
                update={
                    "user_paused_at": None,
                    "placement_started_at": (
                        _resume_placement_clock(
                            typed.placement_started_at, parked_at, resumed_at
                        )
                        if typed.placement_started_at
                        else None
                    ),
                }
            )
            if record.quota_held_at is not None:
                typed = _with_record(
                    typed,
                    record.model_copy(
                        update={
                            "quota_held_at": _resume_placement_clock(
                                record.quota_held_at, parked_at, resumed_at
                            )
                        }
                    ),
                )
            record = typed.live()
        if paused:
            # A create that reached Batch before the worker lost its response must
            # be adopted before looking at its deterministic reservation.
            target = typed.advance_pending
            if target is not None:
                adopted = await self._adopt_intended(
                    clients,
                    typed,
                    target,
                    attempt,
                    reserving=clients.reservations is not None,
                )
                if adopted is not None:
                    assert adopted.external_ref is not None
                    return await self._status(
                        _parse_handle(adopted.external_ref, "adopted handle"), observer
                    )
            return self._run_handle(
                await self._park_for_pause(typed, paused), RunStatus.RUNNING
            )
        if self._budget_expired(typed):
            await self._release_left_behind(typed)
            return await self._expire_budget(typed, observer)
        reserving = self._reserving(clients, typed)
        if not reserving:
            # reserve_first switched off, or SPOT now: a predecessor's hold would
            # otherwise never be recorded nor released (Macroscope r2).
            await self._release_left_behind(typed)
        target = typed.advance_pending
        requested = self._machine_type_of(typed)
        #: Where the group's shared decision already sits when it is ahead of us.
        follow: SettledPlacement | None = None
        zero_wave = False
        released: set[str] = set()

        def skip_quota_at(position: _Position) -> bool:
            """Keep the bypass at the selected retry position."""
            return (
                target is not None
                and target.release_for_quota
                and target.skip_quota_check
                and target.candidate_index == position.candidate_index
                and target.machine_type == position.machine_type
                and (not reserving or target.zone == position.zone)
            )

        def clear_released_capacity(value: GcpBatchHandle) -> GcpBatchHandle:
            """Confirmed preparation cleanup invalidates the old placement grant."""
            if value.live().reservation:
                return value
            value = _with_record(
                value,
                value.live().model_copy(
                    update={
                        "skip_quota_check": False,
                        "capacity_acquired_at": None,
                        "runner_preparation_slot_acquired_at": None,
                    }
                ),
            )
            if value.advance_pending is not None:
                value = value.model_copy(
                    update={
                        "advance_pending": value.advance_pending.model_copy(
                            update={
                                "skip_quota_check": False,
                                "capacity_acquired_at": None,
                            }
                        )
                    }
                )
            return value

        if target is not None:
            if (
                reserving
                and typed.phase is BatchPhase.AGENT
                and record.state == CANCELLED
                and attempt != record.attempt
                and not target.skip_quota_check
                and record.reservation is None
                and record.reservation_state != "released"
            ):
                # A Pause delete can fail before parking. The next attempt may
                # reuse its own hold, leaving this stopped predecessor's behind.
                await self._release_reservation_if_present(
                    _reservation_name(typed.job_id, typed.phase, record.attempt)
                )
            adopted = await self._adopt_intended(
                clients,
                self._apply_preparation_hold(typed, False),
                target,
                attempt,
                reserving=reserving,
            )
            if adopted is not None:
                return adopted
        if record.runner_preparation_held_at is not None and record.reservation:
            typed = await self._release(typed, typed.phase)
            if typed.live().reservation:
                await self._write_handle(typed)
                return self._run_handle(typed, RunStatus.RUNNING)
            typed = clear_released_capacity(typed)
            await self._write_handle(typed)
            target = typed.advance_pending
        typed = self._apply_preparation_hold(typed, True)
        await self._write_handle(typed)
        await checkpoint_runner_preparation(
            typed.model_dump_json(),
            preparing=typed.live().runner_preparation_held_at is not None,
        )
        try:
            runner_image = await self._prepare_launch_image()
        # Stack layer 6 JobService.poll settles RunnerPreparationFailed;
        # this adapter returns only recoverable holds as RUNNING.
        except RunnerPreparationPending:
            had_reservation = typed.live().reservation is not None
            typed = await self._release(typed, typed.phase)
            if had_reservation:
                typed = clear_released_capacity(typed)
            await self._release_left_behind(typed)
            typed = self._clear_idle_preparation_slot(typed)
            typed = self._apply_preparation_hold(typed, True)
            await checkpoint_runner_preparation(
                typed.model_dump_json(),
                preparing=typed.live().runner_preparation_held_at is not None,
            )
            await self._write_handle(typed)
            return self._run_handle(typed, RunStatus.RUNNING)
        durable = await self.read_typed_handle(typed.job_id)
        if (
            durable is not None
            and durable.phase is typed.phase
            and durable.live().attempt == typed.live().attempt
            and durable.live().runner_preparation_slot_acquired_at is not None
        ):
            typed = _with_record(
                typed,
                typed.live().model_copy(
                    update={
                        "runner_preparation_slot_acquired_at": (
                            durable.live().runner_preparation_slot_acquired_at
                        )
                    }
                ),
            )
        if (pause_at := await _group_pause_at(typed, observer)) is not None:
            return self._run_handle(
                await self._park_for_pause(typed, pause_at), RunStatus.RUNNING
            )
        typed = self._apply_preparation_hold(typed, False)
        await self._write_handle(typed)
        await checkpoint_runner_preparation(
            typed.model_dump_json(),
            preparing=typed.live().runner_preparation_held_at is not None,
        )
        record = typed.live()
        if (
            target is not None
            and target.skip_quota_check
            and not target.release_for_quota
        ):
            kept = (
                ReservationHold(
                    record.reservation, record.zone, record.machine_type or requested
                )
                if record.reservation and record.zone
                else None
            )
            position = _Position(
                candidate_index=target.candidate_index,
                region=target.region,
                subnetwork=self._subnetwork_of(target.candidate_index, target.region),
                machine_type=target.machine_type,
                zone=target.zone,
            )
            gated = await self._gate_before_create(typed, observer, kept)
            if gated is not None:
                return gated
            settled = await _notify_started(observer, position, attempt, phase=phase)
            if settled is not None and is_zero_wave(settled.quota_paced):
                zero_wave = True  # fpFEQ/Devin: never create on a confirmed zero wave
            elif settled is None or (
                settled.candidate_index <= position.candidate_index
                and not _reshaped(settled, position)
            ):
                return await self._create(
                    typed,
                    position,
                    attempt,
                    hold=kept,
                    skip_quota_check=True,
                    runner_image=runner_image,
                    observer=observer,
                )
            else:
                follow = self._follow_group(typed, phase, position, settled)
            if (
                kept is not None
            ):  # a hold behind the group, or on a zero wave, is a bill
                await self._release_reservation(kept.name, zone=kept.zone)
                released.add(kept.name)
                typed = _with_record(
                    typed,
                    record.model_copy(
                        update={"reservation": None, "reservation_state": "released"}
                    ),
                )

        name = _reservation_name(typed.job_id, typed.phase, attempt)
        if reserving:
            assert clients.reservations is not None
            left_behind = await self._find_reservation(name)
            if left_behind is not None and left_behind.name in released:
                left_behind = None  # frlNC: already released above, never twice
            if left_behind is not None:  # a crash between reserve and create
                if follow is None and not zero_wave:
                    position = self._position_of_hold(left_behind)
                    gated = await self._gate_before_create(typed, observer, left_behind)
                    if gated is not None:
                        return gated
                    settled = await _notify_started(
                        observer, position, attempt, phase=phase
                    )
                    if settled is not None and is_zero_wave(settled.quota_paced):
                        zero_wave = True
                    elif settled is None or (
                        settled.candidate_index <= position.candidate_index
                        and not _reshaped(settled, position)
                    ):
                        return await self._create(
                            typed,
                            position,
                            attempt,
                            hold=left_behind,
                            skip_quota_check=skip_quota_at(position),
                            runner_image=runner_image,
                            observer=observer,
                        )
                    else:
                        follow = self._follow_group(typed, phase, position, settled)
                await self._release_reservation(left_behind.name, zone=left_behind.zone)

        try:
            positions = await self._positions(
                clients,
                typed,
                reserving=reserving,
                also=frozenset(
                    {follow.machine_type} if follow and follow.machine_type else ()
                ),
            )
        except PlacementConfigError as exc:
            return await self._refuse_placement(typed, exc)
        if zero_wave:
            todo = []  # straight to the wait-vs-refuse decision below
        elif follow is not None:
            todo = _from_settled(positions, follow)
        elif target is not None:
            todo = _from(
                positions, target.candidate_index, target.machine_type, target.zone
            )
        else:
            # A fresh phase with no job-chosen machine type starts at the candidate's
            # own first type; only a resumed attempt seeks its exact position.
            seek = (
                requested if _chosen(typed)[0] or record.job_name is not None else None
            )
            todo = _from(positions, record.candidate_index or 0, seek, record.zone)

        queue = list(todo)
        #: Positions probed or passed over this poll: none is inserted twice.
        tried: set[_Position] = set()
        #: The candidate of this pass's latest stock-out, until it is reported.
        left: int | None = None
        waiting = False
        while True:
            if not queue:
                if left is None or typed.phase is not BatchPhase.AGENT:
                    break
                # One pass done: the candidate-left report re-ranks the group.
                answer = await _notify_ended(
                    observer,
                    left,
                    attempt,
                    "stalled",
                    "ZONE_RESOURCE_POOL_EXHAUSTED",
                    phase=phase,
                )
                left = None
                if answer is None:
                    break
                follow = answer
                positions, queue = await self._requeue(
                    clients, typed, positions, answer, tried, reserving=reserving
                )
                continue
            position = queue.pop(0)
            if await _cancel_wanted(observer):
                return await self._terminal(typed, RunStatus.CANCELLED, None)
            if self._budget_expired(typed):
                return await self._expire_placement_or_park(typed, observer)
            tried.add(position)
            settled = await _notify_started(observer, position, attempt, phase=phase)
            if settled is not None and (
                settled.candidate_index != position.candidate_index
                or (
                    _reshaped(settled, position)
                    and not is_zero_wave(settled.quota_paced)
                )
            ):
                follow = self._follow_group(typed, phase, position, settled)
                positions, queue = await self._requeue(
                    clients, typed, positions, follow, tried, reserving=reserving
                )
                continue
            if settled is not None and is_zero_wave(settled.quota_paced):
                # fpFEQ: the sweep just confirmed nothing fits anywhere; never
                # create from this stale position on that answer.
                zero_wave = True
                break
            if (pause_at := await _group_pause_at(typed, observer)) is not None:
                return self._run_handle(
                    await self._park_for_pause(typed, pause_at), RunStatus.RUNNING
                )
            if position.zone is None:
                return await self._create(
                    typed,
                    position,
                    attempt,
                    hold=None,
                    skip_quota_check=skip_quota_at(position),
                    runner_image=runner_image,
                    observer=observer,
                )
            if (
                cancel_at := await _group_grader_cancel_at(typed, observer)
            ) is not None:
                return await self._finish_group_grader_cancel(typed, cancel_at)
            hold, outcome, reason = await self._probe(clients, name, position)
            if outcome in _WAIT_OUTCOMES:
                waiting = True
                break
            if hold is None:
                if outcome == "stockout":
                    left = position.candidate_index
                await _notify_ended(
                    observer,
                    position.candidate_index,
                    attempt,
                    outcome,
                    reason,
                    phase=phase,
                    zone=position.zone,
                    machine_type=position.machine_type,
                )
                continue
            gated = await self._gate_before_create(typed, observer, hold)
            if gated is not None:
                if gated.status is RunStatus.CANCELLED:
                    await _notify_ended(
                        observer,
                        position.candidate_index,
                        attempt,
                        "cancelled",
                        None,
                        phase=phase,
                    )
                return gated
            # The probe awaited; the group may have moved on meanwhile (Macroscope
            # r7). Only the agent phase follows it: the grader never decides.
            settled = (
                await _current_placement(observer)
                if typed.phase is BatchPhase.AGENT
                else None
            )
            if settled is not None and is_zero_wave(settled.quota_paced):
                await self._release_reservation(hold.name, zone=hold.zone)
                zero_wave = True  # frJNU: exhaustion confirmed during the probe
                break
            # A hold in hand is real capacity: never released for a backward move.
            if settled is not None and (
                settled.candidate_index > position.candidate_index
                or _reshaped(settled, position)
            ):
                await self._release_reservation(hold.name, zone=hold.zone)
                await _notify_ended(
                    observer,
                    position.candidate_index,
                    attempt,
                    "superseded",
                    None,
                    phase=phase,
                )
                follow = self._follow_group(typed, phase, position, settled)
                positions, queue = await self._requeue(
                    clients, typed, positions, follow, tried, reserving=reserving
                )
                continue
            await _notify_ended(
                observer,
                position.candidate_index,
                attempt,
                "held",
                None,
                phase=phase,
                zone=position.zone,
                machine_type=position.machine_type,
            )
            return await self._create(
                typed,
                position,
                attempt,
                hold=hold,
                skip_quota_check=skip_quota_at(position),
                runner_image=runner_image,
                observer=observer,
            )

        if waiting:
            return await self._wait_for_next_poll(
                typed, attempt, "a reservation insert failed this pass"
            )
        if await _cancel_wanted(observer):
            return await self._terminal(typed, RunStatus.CANCELLED, None)
        if self._budget_expired(typed):
            return await self._expire_placement_or_park(typed, observer)
        # No eligible position: report at the seeded candidate, then decide wait vs
        # refuse (183); an unbound position never gets a Batch job.
        seeded = (
            follow.candidate_index
            if follow is not None
            else target.candidate_index
            if target is not None
            else record.candidate_index or 0
        )
        index = min(max(seeded, 0), len(s.placements) - 1)
        machine_type = (follow.machine_type if follow else None) or requested
        # The group may move again while we report the start; follow it, bounded
        # by the declared order (Macroscope r6, Greptile r7).
        for _ in range(len(s.placements)):
            position = self._reported_position(index, machine_type)
            settled = await _notify_started(observer, position, attempt, phase=phase)
            if settled is None or settled.candidate_index <= index:
                break
            follow = self._follow_group(typed, phase, position, settled)
            index = min(follow.candidate_index, len(s.placements) - 1)
            machine_type = follow.machine_type or machine_type
        # fo2lt: each candidate is sized on its own try-list type, not this
        # one reported type — pass the job's override only when it named one.
        binding = (
            await binding_metric(
                s,
                clients.capacity,
                requested_machine_type=requested if _chosen(typed)[0] else None,
                provisioning_model=self._provisioning_of(typed),
                boot_disk_gb=self._boot_disk_of(typed),
            )
            if clients.capacity is not None
            else None
        )
        metric = binding.metric if binding is not None else None
        # A zero wave tried no position, so room found now is not a stockout.
        if (
            binding is not None
            and binding.eligible_now
            and (not positions or zero_wave)
        ):
            metric = (
                UNKNOWN_METRIC  # frL_R: capacity returned since the sweep; poll again
            )
        if (
            metric == GLOBAL_CPUS_METRIC
            and _chosen(typed)[0]
            and clients.capacity is not None
            and not await offered_anywhere(s, clients.capacity, requested)
        ):
            # frGTt: a shape no zone offers must not sit in the quota hold.
            return await self._refuse_placement(
                typed,
                PlacementConfigError(
                    f"machine type {requested!r} is not offered in any configured zone"
                ),
            )
        if metric == GLOBAL_CPUS_METRIC:
            key = (typed.job_id, typed.phase.value, attempt)
            if key not in self._waiting_logged:
                self._waiting_logged.add(key)
                logger.warning(
                    "batch %s %s: no capacity anywhere while %s is exhausted; "
                    "waiting for the wave",
                    typed.job_id,
                    typed.phase.value,
                    GLOBAL_CPUS_METRIC,
                )
            # fobS0: no Batch job here, so `_status` never tracks the hold; take
            # it now or the next poll expires on the short ceiling.
            typed = self._apply_quota_hold(typed, True)
            await self._write_handle(typed)
            return self._run_handle(typed, RunStatus.RUNNING)
        if metric == UNKNOWN_METRIC:
            # fobcR/fodP9: a transient read, not confirmed exhaustion — wait
            # for the next poll's re-check instead of refusing on an outage.
            returned = binding is not None and binding.eligible_now
            return await self._wait_for_next_poll(
                typed,
                attempt,
                "capacity returned since the group's sweep"
                if returned
                else "capacity reads failed everywhere this pass",
            )
        if binding is not None and binding.quota_blocked:
            has_released_hold = (
                record.job_name is None and record.reservation_state == "released"
            )
            if has_released_hold or (target is not None and target.release_for_quota):
                if has_released_hold:
                    typed = self._apply_quota_hold(typed, True)
                return await self._wait_for_next_poll(
                    typed, attempt, "quota still blocks placement"
                )
        if (pause_at := await _group_pause_at(typed, observer)) is not None:
            return self._run_handle(
                await self._park_for_pause(typed, pause_at), RunStatus.RUNNING
            )
        hint = f" ({metric})" if metric else ""
        gpus = _gpu_types(typed.gpu_shapes.get(typed.phase.value, []))
        if gpus:
            hint += f" for {gpus} GPUs in the allowed zones"
        logger.warning(
            "no eligible capacity for %s %s%s; refusing promptly",
            typed.job_id,
            typed.phase.value,
            hint,
        )
        return await self._terminal(
            typed,
            RunStatus.FAILED,
            f"placement: no_capacity{hint}",
            failure=(typed.phase.value, PLACEMENT_NO_CAPACITY, True),
        )

    async def _wait_for_next_poll(
        self, typed: GcpBatchHandle, attempt: int, why: str
    ) -> RunHandle:
        """No verdict this pass: stay RUNNING and let the next poll place again."""
        if typed.live().quota_held_at is not None:
            typed = self._clear_idle_preparation_slot(typed)
        key = (typed.job_id, typed.phase.value, attempt)
        if key not in self._waiting_logged:
            self._waiting_logged.add(key)
            logger.warning(
                "batch %s %s: %s; waiting for the next poll instead of refusing",
                typed.job_id,
                typed.phase.value,
                why,
            )
        await self._write_handle(typed)  # frs_8: a released hold must not rehydrate
        return self._run_handle(typed, RunStatus.RUNNING)

    async def _requeue(
        self,
        clients: GcpBatchClients,
        typed: GcpBatchHandle,
        positions: list[_Position],
        settled: SettledPlacement,
        tried: set[_Position],
        *,
        reserving: bool,
    ) -> tuple[list[_Position], list[_Position]]:
        """The settled candidate's untried positions, re-listed when this poll's list
        lacks that candidate and shape: it may have gained room since (fsSK0)."""
        if not any(
            p.candidate_index == settled.candidate_index
            and settled.machine_type in (None, p.machine_type)
            for p in positions
        ):
            positions = await self._positions(
                clients,
                typed,
                reserving=reserving,
                also=frozenset({settled.machine_type} if settled.machine_type else ()),
            )
        return positions, [
            p for p in _from_settled(positions, settled) if p not in tried
        ]

    def _reported_position(self, index: int, machine_type: str) -> _Position:
        """A candidate to report to the observer with no zone chosen — bookkeeping
        only; never passed to `_create` (183 removes the unbound-job fallback)."""
        candidate = self._settings.placements[index]
        return _Position(
            candidate_index=index,
            region=candidate.region,
            subnetwork=candidate.subnetwork,
            machine_type=machine_type,
            zone=None,
        )

    async def _expire_placement_or_park(
        self, typed: GcpBatchHandle, observer: PlacementObserver | None
    ) -> RunHandle:
        """Read Pause once before settling a deadline crossed during placement."""
        if (pause_at := await _group_pause_at(typed, observer)) is not None:
            return self._run_handle(
                await self._park_for_pause(typed, pause_at), RunStatus.RUNNING
            )
        return await self._expire_budget(typed, observer)

    async def _release_unrecorded_holds(self, typed: GcpBatchHandle) -> bool:
        """Release the current and next attempt holds by exact name."""
        clients = await self._c()
        release = (
            self._release_reservation_if_present
            if clients.reservations is not None
            else clients.release_pause_reservation
        )
        if release is None:
            raise ConnectionError("cannot check for an unrecorded Batch reservation")
        record = typed.live()
        released = await release(
            _reservation_name(typed.job_id, typed.phase, record.attempt)
        )
        replacement_attempt = _next_attempt(record)
        if replacement_attempt == record.attempt:
            return released
        # A named job can leave a next-attempt hold without a move record.
        replacement_released = await release(
            _reservation_name(typed.job_id, typed.phase, replacement_attempt)
        )
        return released or replacement_released

    async def _park_for_pause(
        self,
        typed: GcpBatchHandle,
        pause_at: datetime,
        *,
        hold: ReservationHold | None = None,
    ) -> GcpBatchHandle:
        """Release an allocation after Batch stops or before a create has begun."""
        record = typed.live()
        parked_at = min(
            pause_at, record.runner_preparation_held_at or pause_at, self._clock()
        )
        released = record.reservation_state == "released"
        if record.reservation is not None:
            typed = await self._release(typed, typed.phase)
            if typed.live().reservation is not None:
                # Use the worker's failure backoff until Compute confirms deletion.
                raise TimeoutError(
                    f"reservation {record.reservation} deletion unconfirmed"
                )
            released = True
        if hold is not None and hold.name != record.reservation:
            await self._release_reservation(hold.name, zone=hold.zone)
            released = True
        elif hold is None and record.reservation is None:
            released = await self._release_unrecorded_holds(typed) or released
        record = typed.live()
        if record.job_name is not None:
            # The meter closes the old job from its last recorded Batch times.
            await self._write_handle(typed)
        typed = _with_record(
            typed,
            PhaseRecord(
                attempt=_next_attempt(record),
                candidate_index=record.candidate_index,
                region=record.region,
                machine_type=record.machine_type,
                reservation_state="released" if released else None,
                quota_held_at=record.quota_held_at,
            ),
        ).model_copy(
            update={
                "advance_pending": None,
                "pause_cancel_requested_at": None,
                "user_paused_at": parked_at,
            }
        )
        await self._write_handle(typed)
        return typed

    async def _gate_before_create(
        self,
        typed: GcpBatchHandle,
        observer: PlacementObserver | None,
        hold: ReservationHold | None,
    ) -> RunHandle | None:
        """Cancel and budget, re-read after the awaits that precede a paid create;
        a hold taken for that create is released before the terminal answer."""
        if typed.cancel_requested or await _cancel_wanted(observer):
            if hold is not None:
                await self._release_reservation(hold.name, zone=hold.zone)
            return await self._terminal(typed, RunStatus.CANCELLED, None)
        if (cancel_at := await _group_grader_cancel_at(typed, observer)) is not None:
            return await self._finish_group_grader_cancel(typed, cancel_at, hold=hold)
        if (pause_at := await _group_pause_at(typed, observer)) is not None:
            return self._run_handle(
                await self._park_for_pause(typed, pause_at, hold=hold),
                RunStatus.RUNNING,
            )
        if self._budget_expired(typed):
            return await self._expire_budget(typed, observer, hold=hold)
        return None

    @staticmethod
    def _follow_group(
        typed: GcpBatchHandle,
        phase: str,
        position: _Position,
        settled: SettledPlacement,
    ) -> SettledPlacement:
        """The group's decision moved on while this sibling was placing; follow it
        before spending a probe or a create (Macroscope r4, Greptile r5)."""
        logger.info(
            "batch %s %s: group decision is at candidate %s (%s); skipping %s",
            typed.job_id,
            phase,
            settled.candidate_index,
            settled.machine_type or "any shape",
            position.candidate_index,
        )
        return settled

    async def _refuse_placement(
        self, typed: GcpBatchHandle, exc: PlacementConfigError
    ) -> RunHandle:
        """KTD10: an unmapped machine type is a config fault, not a transient poll."""
        logger.error("gcpbatch placement config fault for %s: %s", typed.job_id, exc)
        await self._release_left_behind(typed)
        return await self._terminal(
            typed,
            RunStatus.FAILED,
            f"gcpbatch placement configuration is invalid: {exc}",
            failure=(typed.phase.value, str(exc), False),
        )

    def _subnetwork_of(self, candidate_index: int, region: str) -> str | None:
        placements = self._settings.placements
        if 0 <= candidate_index < len(placements):
            candidate = placements[candidate_index]
            if candidate.region == region:
                return candidate.subnetwork
        return None

    async def _create(
        self,
        typed: GcpBatchHandle,
        position: _Position,
        attempt: int,
        *,
        hold: ReservationHold | None,
        skip_quota_check: bool = False,
        runner_image: str | None = None,
        observer: PlacementObserver | None = None,
    ) -> RunHandle:
        """Create using the placement pass's proven image when supplied."""
        try:
            runner_image = runner_image or await self._runner_image()
            code_env = await self._code_env()
        except (GcpBatchRefused, CodeBundleUnavailable) as exc:
            if hold is not None:
                await self._release_reservation(hold.name, zone=hold.zone)
            reason = (
                "runner_image_stale"
                if isinstance(exc, GcpBatchRefused)
                else "runner_code_unavailable"
            )
            return await self._terminal(
                typed,
                RunStatus.FAILED,
                str(exc),
                failure=(typed.phase.value, reason, False),
            )
        machine_type = hold.machine_type if hold else position.machine_type
        shapes = typed.gpu_shapes.get(typed.phase.value)
        if shapes and machine_type not in shapes:
            # Fail closed: a GPU phase never runs on a shape without its GPUs.
            if hold is not None:
                await self._release_reservation(hold.name, zone=hold.zone)
            return await self._terminal(
                typed,
                RunStatus.FAILED,
                f"gcpbatch refused {machine_type!r} for the {typed.phase.value} "
                f"phase: it needs {_gpu_types(shapes)} GPUs",
                failure=(typed.phase.value, "gpu_shape_mismatch", False),
            )
        request = self._job_request(
            typed.job_id,
            typed.phase,
            runner_image=runner_image,
            code_env=code_env,
            limits_env=_limits_env(typed),
            secret_version=await self._secret_version(typed),
            team_operator=typed.operator_id is not None,
            runner_service_account=typed.runner_service_account,
            machine_type=machine_type,
            boot_image=self._boot_image_of(typed),
            provisioning_model=self._provisioning_of(typed),
            boot_disk_gb=self._boot_disk_of(typed),
            attempt=attempt,
            region=position.region,
            subnetwork=position.subnetwork,
            skip_quota_check=skip_quota_check,
            max_run_seconds=typed.run_seconds.get(typed.phase.value),
            user_id=typed.submitted_by,
            organization_id=typed.organization_id,
        )
        if hold is not None:
            request = replace(request, zone=hold.zone, reservation=hold.name)
        record = typed.live()
        try:
            await admit_before_create()
            # fobSz: a hold this record already tracks keeps its true time. fpFEU:
            # one `find()` just recovered carries Compute's own creation time too.
            acquired_at = (
                record.capacity_acquired_at
                if hold is not None
                and record.reservation == hold.name
                and record.capacity_acquired_at is not None
                else (
                    hold.created_at
                    if hold is not None and hold.created_at is not None
                    else (self._clock() if hold is not None else None)
                )
            )
            # Check the owner and cancellation before recording create intent.
            await checkpoint_runner_preparation(
                typed.model_dump_json(),
                preparing=record.runner_preparation_held_at is not None,
            )
        except (Exception, asyncio.CancelledError):
            # On a hop the record can still name the old job. Terminal cleanup
            # releases recorded holds, so release the new, unrecorded one here.
            if hold is not None and hold.name != record.reservation:
                release = asyncio.create_task(
                    self._release_reservation(hold.name, zone=hold.zone)
                )
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await joined(release)
                if release.cancelled():
                    logger.warning(
                        "replacement reservation %s release cancelled", hold.name
                    )
                elif (error := release.exception()) is not None:
                    logger.warning(
                        "replacement reservation %s release failed",
                        hold.name,
                        exc_info=error,
                    )
            raise
        if self._budget_expired(typed):
            return await self._expire_budget(typed, observer, hold=hold)
        # Durable intent before the external create: a crash in between must
        # adopt this exact job on the next poll, never create a twin elsewhere.
        previous = typed.advance_pending
        intent = AdvanceTarget(
            candidate_index=position.candidate_index,
            region=position.region,
            zone=hold.zone if hold else position.zone,
            machine_type=request.machine_type,
            skip_quota_check=skip_quota_check,
            release_for_quota=previous is not None and previous.release_for_quota,
            capacity_acquired_at=acquired_at,
        )
        typed = typed.model_copy(update={"advance_pending": intent})
        await self._write_handle(typed)
        await checkpoint_runner_preparation(
            typed.model_dump_json(),
            preparing=typed.live().runner_preparation_held_at is not None,
        )
        if (pause_at := await _group_pause_at(typed, observer)) is not None:
            return self._run_handle(
                await self._park_for_pause(typed, pause_at, hold=hold),
                RunStatus.RUNNING,
            )
        if self._meter is not None:
            await self._meter.launched(_launch_record(typed, request, attempt))
        if (cancel_at := await _group_grader_cancel_at(typed, observer)) is not None:
            return await self._finish_group_grader_cancel(typed, cancel_at, hold=hold)
        try:
            view = await self._create_job(request)
        except BatchJobExists as exc:
            view = await self._get_job(exc.name)
        return await self._adopt(
            typed, position, attempt, view, hold=hold, intent=intent
        )

    async def _adopt(
        self,
        typed: GcpBatchHandle,
        position: _Position,
        attempt: int,
        view: BatchJobView,
        *,
        hold: ReservationHold | None,
        intent: AdvanceTarget,
    ) -> RunHandle:
        """Bind the live phase to an existing Batch job (just created or found)."""
        # fo2lr: clear a carried hold through _apply_quota_hold, or its paused
        # interval is never credited back to placement_started_at.
        if typed.live().quota_held_at is not None:
            typed = self._apply_quota_hold(typed, False)
        record = PhaseRecord(
            job_name=view.name,
            uid=view.uid,
            created_at=view.create_time,
            machine_type=intent.machine_type,
            reservation=hold.name if hold else None,
            zone=hold.zone if hold else None,
            reservation_state="held" if hold else None,
            # The hold is the acquisition moment (183); the intent carries it
            # through a crash-recovery adopt instead of this call's clock (fobSz).
            capacity_acquired_at=intent.capacity_acquired_at,
            region=position.region,
            candidate_index=position.candidate_index,
            attempt=attempt,
            skip_quota_check=intent.skip_quota_check,
        )
        typed = _with_record(typed, _merge_view(record, view))
        typed = typed.model_copy(update={"advance_pending": None})
        await self._write_handle(typed)
        return self._run_handle(typed, RunStatus.RUNNING)

    async def _adopt_intended(
        self,
        clients: GcpBatchClients,
        typed: GcpBatchHandle,
        target: AdvanceTarget,
        attempt: int,
        *,
        reserving: bool,
        cancel_observer: PlacementObserver | None = None,
    ) -> RunHandle | None:
        """A job the previous poll may have created under `target` is adopted first."""
        s = self._settings
        name = (
            f"projects/{s.project}/locations/{target.region}/jobs/"
            f"{batch_job_id(typed.job_id, typed.phase, attempt)}"
        )
        try:
            view = await self._get_job(name)
        except BatchJobMissing:
            return None
        hold = None
        if reserving and clients.reservations is not None:
            hold = await self._find_reservation(
                _reservation_name(typed.job_id, typed.phase, attempt)
            )
        record = typed.live()
        if hold is None and target.skip_quota_check and record.reservation:
            # A same-candidate recreate runs under the prior attempt's hold (KTD10);
            # dropping it here would leave that reservation billing forever.
            hold = ReservationHold(
                record.reservation,
                record.zone or target.zone or "",
                record.machine_type or target.machine_type,
            )
        if (
            hold is None
            and cancel_observer is not None
            and clients.reservations is None
            and target.capacity_acquired_at is not None
            and target.zone is not None
        ):
            hold = ReservationHold(
                _reservation_name(typed.job_id, typed.phase, attempt),
                target.zone,
                target.machine_type,
            )
        position = _Position(
            candidate_index=target.candidate_index,
            region=target.region,
            subnetwork=self._subnetwork_of(target.candidate_index, target.region),
            machine_type=target.machine_type,
            zone=target.zone,
        )
        logger.warning("adopting batch job %s created before the last write", name)
        adopted = await self._adopt(
            typed, position, attempt, view, hold=hold, intent=target
        )
        if cancel_observer is None:
            return adopted
        assert adopted.external_ref is not None
        return await self._status(
            _parse_handle(adopted.external_ref, "adopted handle"),
            cancel_observer,
            observed_view=view,
        )

    async def _release(
        self, typed: GcpBatchHandle, *phases: BatchPhase
    ) -> GcpBatchHandle:
        """Retain recorded holds until a reservation client confirms their deletion."""
        clients = await self._c()
        if clients.reservations is None:
            return typed
        for phase in phases:
            record = typed.agent if phase is BatchPhase.AGENT else typed.grader
            if record is None or not record.reservation or not record.zone:
                continue
            try:
                await self._release_reservation(record.reservation, zone=record.zone)
            except TimeoutError as exc:
                # A timed-out delete may complete server-side; terminal cleanup or
                # reconciliation retries it, with NotFound confirming absence.
                logger.warning(
                    "releasing %s timed out; retrying later: %s",
                    record.reservation,
                    exc,
                )
                continue
            typed = _with_record_for(
                typed,
                phase,
                record.model_copy(
                    update={"reservation": None, "reservation_state": "released"}
                ),
            )
        return typed

    async def _release_left_behind(self, typed: GcpBatchHandle) -> bool:
        """Return whether a crashed reserve loop left a hold that was released."""
        clients = await self._c()
        record = typed.live()
        if clients.reservations is None or record.reservation:
            return False
        attempt = _next_attempt(record)
        return await self._release_reservation_if_present(
            _reservation_name(typed.job_id, typed.phase, attempt)
        )

    async def _release_reservation_if_present(self, name: str) -> bool:
        """Release the exact named hold if Compute still has it."""
        hold = await self._find_reservation(name)
        if hold is None:
            return False
        await self._release_reservation(name, zone=hold.zone)
        return True

    async def _note_consumed(self, typed: GcpBatchHandle) -> GcpBatchHandle:
        """Mark the reservation consumed once Compute sees a VM using it."""
        clients = await self._c()
        record = typed.live()
        if (
            clients.reservations is None
            or record.reservation_state != "held"
            or not record.reservation
            or not record.zone
        ):
            return typed
        in_use = await self._in_use_count(record.reservation, zone=record.zone)
        if in_use <= 0:
            return typed
        return _with_record(
            typed, record.model_copy(update={"reservation_state": "consumed"})
        )

    async def submit(
        self, spec: JobSpec, *, observer: PlacementObserver | None = None
    ) -> RunHandle:
        """Record the job's handle and launch its first phase on Batch."""
        kwargs = dict(spec.environment_kwargs)
        raw_index = kwargs.get("placement_candidate_index") or 0
        try:
            candidate_index = int(raw_index)
        except (TypeError, ValueError):
            raise GcpBatchRefused(
                f"placement_candidate_index must be an integer, got {raw_index!r}"
            ) from None
        reasons = preflight_reasons(
            self._settings, task_cas=self._task_cas, environment_kwargs=kwargs
        )
        if reasons:
            raise GcpBatchRefused("; ".join(reasons))
        assert self._task_cas is not None
        s = self._settings
        assert s.project and s.region and s.bucket
        existing = await self.read_typed_handle(spec.job_id)
        if existing is not None:
            return self._run_handle(existing, RunStatus.RUNNING)

        plain_team = spec.plain_team is not None
        hosted = not plain_team and (
            spec.team_execution is not None
            or spec.team_roles is not None
            or spec.team_regrade
        )
        # Review finding (#4465, refuse a team on the shared account) not built: Batch
        # jobs share it today, an accepted scope (TM-27) that ADR-0036 step 3 closes.
        if (hosted and installed_team_operator(s) is None) or (
            plain_team and not await self._code.carries(TEAM_WHEEL)
        ):
            raise GcpBatchRefused("hosted team execution is not enabled")

        # The worker map enrolls new UUIDs. The rollout installs Terraform's
        # output in that map before controlled submission (ADR-0036).
        runner_service_account = s.canary_runner_service_accounts.get(spec.job_id)
        # A stale toolchain is refused before any manifest is written or Batch
        # job created; `_create` repeats the check for every later phase.
        runner_image = await self._runner_image()

        regrade = _foreign_regrade_reference(spec.harbor_job_config)
        if hosted and (
            (regrade is not None) != spec.team_regrade
            or (spec.team_execution is None) != spec.team_regrade
            or (spec.team_roles is None) != spec.team_regrade
        ):
            raise GcpBatchRefused("hosted team roles do not match phase")
        if regrade is not None:
            return await self._submit_grading_only(
                spec,
                regrade,
                runner_image=runner_image,
                kwargs=kwargs,
                candidate_index=candidate_index,
                runner_service_account=runner_service_account,
            )

        digests = self._task_digests(spec.harbor_job_config)
        graded_in_place = _graded_in_place(spec, kwargs)
        agent_config = self._agent_config(
            spec, digests, graded_in_place=graded_in_place
        )
        images = await self._launch_images(kwargs)
        # Refused before anything durable is written, so nothing needs cleaning.
        shape = await self._submit_shape(spec, digests, images, kwargs)
        phases = [(BatchPhase.AGENT, agent_config)]
        if not graded_in_place:
            phases.append((BatchPhase.GRADER, self._grader_config(agent_config)))
        for phase, config in phases:
            manifest = self._phase_manifest(spec, phase, config, digests, images)
            if phase is BatchPhase.AGENT:
                payload = self._operator_payload(spec, manifest, runner_image)
            await self._write_named(
                manifest_object(spec.job_id, phase), manifest.model_dump_json().encode()
            )

        secret_id = secret_id_for(spec.job_id)
        labels = {MANAGED_LABEL: "true", JOB_LABEL: str(spec.job_id)}
        # A launcher holds its machine's Docker socket, so it can read what the runner
        # account can. Any other agent phase keeps the judge for the task's Compose.
        ungraded = payload.model_copy(
            update={"judge_credential": None, "judge_gateway_runtime": None}
        )
        grader_secret_id = None
        grader_secret_version = None
        launcher_names = launcher_gateway_env_names(
            agent_config.get(START_SH_KEY) or {}
        )
        if (
            start_sh_args(agent_config) is not None
            and not graded_in_place
            and (launcher_names or payload != ungraded)
        ):
            grader_secret_id = grader_secret_id_for(spec.job_id)
            grader_payload = (
                payload.model_copy(
                    update={
                        "task_secrets": {
                            k: v
                            for k, v in payload.task_secrets.items()
                            if k not in launcher_names
                        },
                    }
                )
                if launcher_names
                else payload
            )
            held_version = await self._ensure_secret(
                grader_secret_id,
                await asyncio.to_thread(grader_payload.stored),
                runner_service_account=runner_service_account,
                labels=labels,
                held=True,
            )
            if launcher_names:
                resource, _, version = held_version.rpartition("/versions/")
                if (
                    not resource.endswith(f"/secrets/{grader_secret_id}")
                    or not version.isascii()
                    or not version.isdecimal()
                ):
                    raise ValueError("expected a concrete version of the held secret")
                # Secret Manager can return a project number for a project ID request.
                grader_secret_version = (
                    f"projects/{s.project}/secrets/{grader_secret_id}"
                    f"/versions/{version}"
                )
            payload = ungraded
        await self._ensure_secret(
            secret_id,
            await asyncio.to_thread(payload.stored),
            runner_service_account=runner_service_account,
            labels=labels,
        )
        # Deciding (KTD5): no Compute or Batch call yet; `status()` places it.
        typed = GcpBatchHandle(
            schema_version=(
                TEAM_HANDLE_SCHEMA_VERSION
                if spec.team_execution is not None
                else HANDLE_SCHEMA_VERSION
            ),
            team_execution=spec.team_execution,
            job_id=spec.job_id,
            project=s.project,
            region=s.region,
            bucket=s.bucket,
            submitted_by=spec.submitted_by,
            organization_id=spec.organization_id,
            machine_type=shape.machine_type,
            machine_type_requested=shape.machine_type_requested,
            machine_type_derived=shape.machine_type_derived,
            grader_machine_type=shape.grader_machine_type,
            grader_limits=shape.grader_limits,
            boot_image=shape.boot_image,
            boot_disk_gb=shape.boot_disk_gb,
            provisioning_model=shape.provisioning_model,
            trees=self._task_cas,
            gpu_shapes=shape.gpu_shapes,
            run_seconds=shape.run_seconds,
            phase=BatchPhase.AGENT,
            secret_id=secret_id,
            grader_secret_id=grader_secret_id,
            grader_secret_version=grader_secret_version,
            runner_service_account=runner_service_account,
            agent=PhaseRecord(
                machine_type=shape.gpu_shapes.get("agent", [shape.machine_type])[0],
                candidate_index=candidate_index,
            ),
            placement_started_at=self._clock(),
            graded_in_place=graded_in_place,
        )
        await self._write_handle(typed)
        return self._run_handle(typed, RunStatus.RUNNING)

    async def _submit_grading_only(
        self,
        spec: JobSpec,
        regrade: _RegradeReference,
        *,
        runner_image: str,
        kwargs: dict[str, Any],
        candidate_index: int,
        runner_service_account: str | None,
    ) -> RunHandle:
        """182: regrade a foreign job's retained agent output; no agent runs.

        Starts already in the grader phase, so placement needs no changes."""
        assert self._task_cas is not None
        s = self._settings
        assert s.project and s.region and s.bucket
        digests = self._task_digests(spec.harbor_job_config)
        config = copy.deepcopy(spec.harbor_job_config)
        for task, digest in zip(config.get("tasks") or [], digests, strict=True):
            task["path"] = f"{TASK_PATH_SCHEME}{digest}"
        config.pop("agents", None)
        config.pop("n_attempts", None)
        verifier = dict(config.get("verifier") or {})
        verifier.pop("disable", None)
        config["verifier"] = verifier
        config["source_jobs"] = [
            {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
        ]
        config.setdefault("debug", True)
        # 182: a regrade may not replace the egress sidecar or a platform
        # image, same as a normal submit (Macroscope PR 244 review).
        images = await self._launch_images(kwargs)
        # Refused before anything durable is written, so nothing needs cleaning.
        shape = await self._submit_shape(
            spec, digests, images, kwargs, agent_runs=False
        )
        manifest = self._phase_manifest(
            spec, BatchPhase.GRADER, config, digests, images, regrade=regrade
        )
        payload = self._operator_payload(spec, manifest, runner_image)
        secret_id = secret_id_for(spec.job_id)
        typed = GcpBatchHandle(
            schema_version=TEAM_REGRADE_SCHEMA_VERSION
            if manifest.team_regrade
            else HANDLE_SCHEMA_VERSION,
            team_regrade_id=manifest.team_regrade.contract_id
            if manifest.team_regrade
            else None,
            job_id=spec.job_id,
            project=s.project,
            region=s.region,
            bucket=s.bucket,
            submitted_by=spec.submitted_by,
            organization_id=spec.organization_id,
            machine_type=shape.machine_type,
            machine_type_requested=shape.machine_type_requested,
            machine_type_derived=shape.machine_type_derived,
            grader_machine_type=shape.grader_machine_type,
            grader_limits=shape.grader_limits,
            run_seconds=shape.run_seconds,
            boot_image=shape.boot_image,
            boot_disk_gb=shape.boot_disk_gb,
            provisioning_model=shape.provisioning_model,
            trees=self._task_cas,
            gpu_shapes=shape.gpu_shapes,
            phase=BatchPhase.GRADER,
            secret_id=secret_id,
            runner_service_account=runner_service_account,
            # A synthetic completed agent record: this job never runs one,
            # but its retained output is the very digest being regraded.
            agent=PhaseRecord(output_digest=regrade.source_output_digest),
            # 182: the digest's own directory layout is keyed by the
            # original archiving job, not this regrade-only job's id.
            regrade_source_job_id=regrade.source_job_id,
            grader=PhaseRecord(
                machine_type=shape.gpu_shapes.get(
                    "grader", [shape.grader_machine_type or shape.machine_type]
                )[0],
                candidate_index=candidate_index,
            ),
            placement_started_at=self._clock(),
        )
        # Read before writing: a failed read leaves no manifest or secret behind.
        typed = typed.model_copy(
            update={"grader_boot_disk_gb": await self._grader_disk(typed)}
        )
        await self._write_named(
            manifest_object(spec.job_id, BatchPhase.GRADER),
            manifest.model_dump_json().encode(),
        )
        await self._ensure_secret(
            secret_id,
            await asyncio.to_thread(payload.stored),
            runner_service_account=typed.runner_service_account,
            labels={MANAGED_LABEL: "true", JOB_LABEL: str(spec.job_id)},
        )
        await self._write_handle(typed)
        return self._run_handle(typed, RunStatus.RUNNING)

    # -- status ----------------------------------------------------------

    async def _done(self, typed: GcpBatchHandle, phase: BatchPhase) -> PhaseDone | None:
        try:
            raw = await self._read_named(done_object(typed.job_id, phase))
        except NamedObjectMissing:
            return None
        return PhaseDone.model_validate_json(raw)

    async def _usage(
        self, typed: GcpBatchHandle, phase: BatchPhase
    ) -> PhaseUsage | None:
        """What the phase used, when its VM wrote usage.json; never fails the phase."""
        try:
            raw = await self._read_named(usage_object(typed.job_id, phase))
            usage = PhaseUsage.model_validate_json(raw)
        except Exception:  # noqa: BLE001 -- a measurement, missing or unreadable
            return None
        # usage.json is in shared jobs/ scratch, so its peak is held to the phase disk:
        # a physical bound, as no disk reports more than its size, not a rule 12 cap.
        if usage.disk_peak_gib is None:
            return usage
        disk = self._boot_disk_of(typed, phase)
        return usage.model_copy(
            update={"disk_peak_gib": min(usage.disk_peak_gib, disk)}
        )

    async def _error_detail(self, typed: GcpBatchHandle) -> str | None:
        """The runner's own last words, when it managed to write them."""
        try:
            raw = await self._read_named(error_object(typed.job_id, typed.phase))
        except NamedObjectMissing:
            return None
        return raw.decode(errors="replace")[-600:]

    async def _advance_to_grader(self, typed: GcpBatchHandle) -> GcpBatchHandle:
        """The grader's Deciding handle: the agent's final candidate, a fresh clock."""
        manifest = PhaseManifest.model_validate_json(
            await self._read_named(manifest_object(typed.job_id, BatchPhase.GRADER))
        )
        manifest = manifest.model_copy(
            update={"source_output_digest": typed.agent.output_digest}
        )
        await self._write_named(
            manifest_object(typed.job_id, BatchPhase.GRADER),
            manifest.model_dump_json().encode(),
        )
        assert typed.secret_id is not None
        secret_id = typed.secret_id
        promoted_version = typed.grader_secret_version
        if typed.grader_secret_id is not None and promoted_version is not None:
            held_version = promoted_version
            raw_grader = await self._provider_read(
                "secrets.read",
                lambda clients: clients.secrets.read_secret_version(held_version),
            )
            await self._ensure_secret(
                typed.grader_secret_id,
                raw_grader,
                runner_service_account=typed.runner_service_account,
                labels={MANAGED_LABEL: "true", JOB_LABEL: str(typed.job_id)},
                existing_version=held_version,
            )
            # The grader must not be able to read any version of the agent's key.
            await self._delete_secret_id(secret_id)
            secret_id = typed.grader_secret_id
        elif typed.grader_secret_id is not None:
            # Agent job succeeded with done.json; promote held payload onto `secret_id`
            # and delete `-grader` so the runner SA never receives access to `-grader`.
            held_name = self._latest_version(typed, typed.grader_secret_id)
            try:
                raw_grader = await self._provider_read(
                    "secrets.read",
                    lambda clients: clients.secrets.read_secret_version(held_name),
                )
            except SecretVersionMissing:
                # Interrupted after deleting `grader_secret_id` before handle write:
                # continue only if `secret_id` already holds a promoted payload.
                main_name = self._latest_version(typed, typed.secret_id)
                promoted_version, raw_main = await self._provider_read(
                    "secrets.resolve",
                    lambda clients: clients.secrets.resolve_secret_version(main_name),
                )
                current = SecretPayload.from_stored(raw_main)
                if (
                    current.judge_credential is None
                    and current.judge_gateway_runtime is None
                ):
                    raise
            else:
                grader_payload = SecretPayload.from_stored(raw_grader)
                expected_prior = await asyncio.to_thread(
                    grader_payload.model_copy(
                        update={"judge_credential": None, "judge_gateway_runtime": None}
                    ).stored
                )
                promoted_version = await self._promote_secret(
                    typed.secret_id, raw_grader, expected_prior=expected_prior
                )
                await self._delete_secret_id(typed.grader_secret_id)
        grader = PhaseRecord(
            machine_type=self._machine_type_of(typed, BatchPhase.GRADER),
            region=typed.agent.region,
            zone=typed.agent.zone,
            candidate_index=typed.agent.candidate_index,
        )
        return typed.model_copy(
            update={
                "phase": BatchPhase.GRADER,
                "secret_id": secret_id,
                "grader_secret_id": None,
                "grader_secret_version": promoted_version,
                "grader": grader,
                "grader_boot_disk_gb": await self._grader_disk(typed),
                "advance_pending": None,
                "placement_started_at": self._clock(),
            }
        )

    async def _secret_version(self, typed: GcpBatchHandle) -> str:
        """Exact promoted version for GRADER when recorded, else `latest`."""
        if typed.phase is BatchPhase.GRADER and typed.grader_secret_version:
            return typed.grader_secret_version
        return self._latest_version(typed, typed.secret_id)

    @staticmethod
    def _latest_version(typed: GcpBatchHandle, secret_id: str | None) -> str:
        """The resource name of a job secret's latest version."""
        return f"projects/{typed.project}/secrets/{secret_id}/versions/latest"

    async def _launch_images(self, kwargs: Mapping[str, Any]) -> dict[str, str]:
        """The job's sandbox images over the platform's; a map that is not str -> str,
        or that replaces the sidecar or a platform image, is refused."""
        images = kwargs.get("images") or {}
        if not isinstance(images, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in images.items()
        ):
            raise GcpBatchRefused("sandbox kwargs images must map str -> str")
        platform_images = await self._platform_images()
        reserved = {sidecar_local_name(), *platform_images}
        canonical_reserved = {canonical_image_name(r) for r in reserved}
        collisions = sorted(
            k for k in images if canonical_image_name(k) in canonical_reserved
        )
        if collisions:
            raise GcpBatchRefused(
                "sandbox kwargs images may not override platform image(s): "
                + ", ".join(collisions)
            )
        return {**platform_images, **images}

    def at_once(self, trials: int, stated: Any) -> int:
        """How many of a job's *trials* share one VM: the *stated* stamp its row holds,
        else the runner's own concurrency; a group's fit applies it at each pick."""
        return at_once_of(trials, stated, self._n_concurrent_trials)

    async def launch_need(self, spec: JobSpec) -> LaunchNeed | None:
        """The VM need and disk `submit` gives *spec*, for a group's quota check; None
        when its shape is refused or a read fell back to a default, so none is kept."""
        kwargs = dict(spec.environment_kwargs)
        regrade = _foreign_regrade_reference(spec.harbor_job_config)
        try:
            shape = await self._submit_shape(
                spec,
                self._task_digests(spec.harbor_job_config),
                await self._launch_images(kwargs),
                kwargs,
                agent_runs=regrade is None,
            )
        except GcpBatchRefused:
            return None
        # An unread need is not kept, so its sibling counts at the group's disk as on
        # main; a partial lower bound would persist under ON CONFLICT DO NOTHING.
        if not shape.need_read:
            return None
        if regrade is None:
            return shape.need
        # A regrade's only VM is its grader, which stores the source tree it regrades.
        # Review finding shown invalid: a worker with no CAS client returned unread in
        # `_submit_shape` above, and an unread need counts at the group's disk.
        tree = await self._tree_bytes(
            self._task_cas, spec.job_id, regrade.source_output_digest
        )
        if tree is None:
            return None
        disk = grader_boot_disk_gb(
            shape.boot_disk_gb, tree, cap=self._settings.boot_disk_gb_max
        )
        return shape.need if disk is None else replace(shape.need, boot_disk_gb=disk)

    async def handle_boot_disk(self, job_id: UUID) -> int | None:
        """The boot disk *job_id*'s handle launches with: its grader's for a
        regrade-only job, which runs no agent; None before it has a handle."""
        typed = await self.read_typed_handle(job_id)
        if typed is None:
            return None
        # Review finding shown invalid: only a job's agent phase decides its group's
        # placement (placement_observer.py, KTD3), so no grader re-pick reads this.
        phase = BatchPhase.GRADER if typed.regrade_source_job_id else BatchPhase.AGENT
        return self._boot_disk_of(typed, phase)

    async def handle_launch_type(self, job_id: UUID) -> tuple[str, bool] | None:
        """The type *job_id*'s handle launches its agent on, and whether its task sized
        that type; None before it has one."""
        typed = await self.read_typed_handle(job_id)
        if typed is None:
            return None
        agent = self._machine_type_of(typed, BatchPhase.AGENT)
        return agent, typed.machine_type_derived

    async def _submit_shape(
        self,
        spec: JobSpec,
        digests: list[str],
        images: dict[str, str],
        kwargs: dict[str, Any],
        *,
        agent_runs: bool = True,
    ) -> _SubmitShape:
        """The handle's VM type, boot image, disk, provisioning and run limits, one
        rule for a fresh run and a regrade; a task the estate cannot hold is refused."""
        s = self._settings
        if is_team_harness_contract(spec.team_execution) and kwargs.get("gpus"):
            raise GcpBatchRefused("hosted team demand cannot be fitted to a GPU shape")
        machine_type, requested, gpu_shapes = self._shapes(kwargs)
        # The type the agent asks for first, a regrade's grader-only child having none.
        own_type = gpu_shapes.get("agent", [machine_type])[0] if agent_runs else None
        # A GPU job that names its shape keeps it whatever CPU type its group decides.
        named = kwargs.get("machine_type")
        named_gpu = str(named) if named and own_type and "agent" in gpu_shapes else None
        agent_gpu = gpu_requests(kwargs).get("agent") if agent_runs else None
        own_gpu_types = None if agent_gpu is None else ",".join(agent_gpu.types)
        dataset = kwargs.get("dataset")
        provisioning_model = str(
            kwargs.get("provisioning_model") or s.provisioning_model
        ).upper()
        derived = await self._derived_shape(
            spec,
            digests,
            images,
            kwargs,
            provisioning_model,
            frozenset(gpu_shapes),
            agent_runs=agent_runs,
        )
        machine_type, requested, is_derived, grader, boot_disk_gb = _with_derived(
            derived,
            machine_type,
            requested,
            gpu=frozenset(gpu_shapes),
            boot_disk_gb=int(kwargs.get("disk_gb") or s.boot_disk_gb),
        )
        # A group child launches on the disk its kept need counted; any other agent's
        # disk is floored at the most disk its task's agent phases used.
        kept = kwargs.get(KEPT_BOOT_DISK)
        measured = (
            min(kept, s.boot_disk_gb_max)
            if isinstance(kept, int)
            else measured_boot_disk_gb(
                kwargs.get(AGENT_DISK_PEAK), cap=s.boot_disk_gb_max
            )
        )
        if agent_runs and measured is not None:
            boot_disk_gb = max(boot_disk_gb, measured)
        host_kernel_min = _max_kernel_min(
            derived.host_kernel_min, kwargs.get("host_kernel_min")
        )
        if reason := s.host_kernel_reason(host_kernel_min):
            raise GcpBatchRefused(reason)
        return _SubmitShape(
            machine_type=machine_type,
            machine_type_requested=requested,
            machine_type_derived=is_derived,
            grader_machine_type=grader,
            # A GPU grader keeps its shape's own size, so no limit is lowered for it.
            grader_limits=None if "grader" in gpu_shapes else derived.grader_limits,
            boot_image=s.boot_image_for(
                str(dataset) if dataset else None,
                host_kernel_min=host_kernel_min,
            ),
            boot_disk_gb=boot_disk_gb,
            provisioning_model=provisioning_model,
            gpu_shapes=gpu_shapes,
            run_seconds=derived.run_seconds,
            need=replace(
                derived.agent_need,
                boot_disk_gb=boot_disk_gb,
                own_type=derived.agent_need.own_type or own_type,
                own_gpu_types=own_gpu_types,
                floor=named_gpu or derived.agent_need.floor,
            ),
            need_read=derived.read,
        )

    async def _derived_shape(
        self,
        spec: JobSpec,
        digests: list[str],
        images: dict[str, str],
        kwargs: dict[str, Any],
        provisioning_model: str,
        gpu_phases: Collection[str] = (),
        *,
        agent_runs: bool = True,
    ) -> _DerivedShape:
        """The VM type, boot disk and run limits the job's tasks declare.

        A task needing more than Batch or the estate allows is refused here."""
        clients = await self._c()
        team = (
            spec.team_execution
            if is_team_harness_contract(spec.team_execution)
            else None
        )
        if clients.tree_cas is None:
            if team is not None:
                raise GcpBatchRefused("hosted team sizing requires task files")
            return _DerivedShape(read=False)
        if team is not None and (
            not agent_runs
            or digests != [team.task_digest]
            or trial_count(spec.harbor_job_config) != 1
        ):
            raise GcpBatchRefused("hosted team sizing requires one matching trial")
        s = self._settings
        declared = DeclaredTask()
        read = True
        # Review note (PR 1374): max over several tasks could drop an unsized or unread
        # task's declaration, but all 6,591 gcpbatch jobs of the 60 days to 2026-11-01
        # carried one task, as launches create one child job per task; a one-task job
        # never aggregates, so no unsized task meets a sized sibling here.
        host_kernel_min: str | None = None
        for digest in digests:
            try:
                files = await _read_task_files(
                    clients.tree_cas, digest, agent_runs, strict=team is not None
                )
                task = (
                    declared_task(files["task.toml"]) if "task.toml" in files else None
                )
                if task is not None and agent_runs:
                    # Parsing a worst-case admitted Compose takes about a second, so it
                    # runs off the loop the worker dispatches on.
                    task = await asyncio.to_thread(
                        with_compose, task, files, strict=team is not None
                    )
            except InvalidHostKernelMin as exc:
                raise GcpBatchRefused(str(exc)) from exc
            except (FileNotFoundError, ValueError) as exc:
                if team is not None:
                    raise GcpBatchRefused("hosted team task unreadable") from exc
                logger.warning("task %s unreadable; default VM shape kept", digest)
                read = False
                continue
            if team is not None:
                if task is None:
                    raise GcpBatchRefused("hosted team sizing requires task.toml")
                declared = task
                break
            if task is not None:
                host_kernel_min = _max_kernel_min(host_kernel_min, task.host_kernel_min)
                declared = DeclaredTask(
                    cpus=max(declared.cpus, task.cpus),
                    memory_mib=max(declared.memory_mib, task.memory_mib),
                    storage_mib=max(declared.storage_mib, task.storage_mib),
                    build_sec=max(declared.build_sec, task.build_sec),
                    agent_sec=max(declared.agent_sec, task.agent_sec),
                    verifier_sec=max(declared.verifier_sec, task.verifier_sec),
                    verifier_build_sec=max(
                        declared.verifier_build_sec, task.verifier_build_sec
                    ),
                    builds_verifier=declared.builds_verifier or task.builds_verifier,
                    task_cpus=max(declared.task_cpus, task.task_cpus),
                    task_memory_mib=max(declared.task_memory_mib, task.task_memory_mib),
                    grader_cpus=max(declared.grader_cpus, task.grader_cpus),
                    grader_memory_mib=max(
                        declared.grader_memory_mib, task.grader_memory_mib
                    ),
                    compose_cpus=max(declared.compose_cpus, task.compose_cpus),
                    compose_memory_mib=max(
                        declared.compose_memory_mib, task.compose_memory_mib
                    ),
                    compose_unbounded=declared.compose_unbounded
                    or task.compose_unbounded,
                )
        # A run group's shared type, else the configured one, names the family.
        base = _cpu_machine_type(kwargs) or s.machine_type
        # A CPU type the launch names is also the floor: tasks raise it, never lower it.
        floor = _cpu_machine_type(kwargs) if _job_named_machine_type(kwargs) else None
        if team is not None:
            image_bytes, images_read = await _image_sizes(
                clients, images, require_reader=True
            )
            if not images_read:
                raise GcpBatchRefused("hosted team image size unavailable")
            try:
                sized = hosted_team_shape(
                    declared,
                    team,
                    machine_type=floor or s.machine_type,
                    named=floor is not None,
                    gpu=bool(gpu_phases)
                    or (_job_named_machine_type(kwargs) and floor is None),
                    image_bytes=image_bytes,
                    disk_floor=int(kwargs.get("disk_gb") or s.boot_disk_gb),
                    disk_cap=s.boot_disk_gb_max,
                    seconds_floor=s.max_run_seconds,
                    short_ceiling=provisioning_model == "FLEX_START",
                    multipliers=spec.harbor_job_config,
                )
            except ValueError as exc:
                raise GcpBatchRefused(str(exc)) from None
            placement = kwargs.get("placement_machine_type")
            fitted = (
                launched_on(sized.need, placement) if placement else sized.machine_type
            )
            if fitted is None:
                raise GcpBatchRefused(f"hosted team does not fit on {placement}")
            return _DerivedShape(
                machine_type=fitted,
                boot_disk_gb=sized.need.boot_disk_gb,
                run_seconds={BatchPhase.AGENT.value: sized.seconds},
                agent_need=sized.need,
                host_kernel_min=declared.host_kernel_min,
            )
        team_job = is_team_job_config(spec.harbor_job_config)
        in_place = _graded_in_place(spec, kwargs)
        trials = trial_count(spec.harbor_job_config)
        at_once = (
            1
            if team_job
            else self.at_once(trials, spec.harbor_job_config.get(LANE_RESERVATION_KEY))
        )

        sizing: dict[str, Any] = {"at_once": at_once, "trials": trials, "floor": floor}

        def phase_type(need: LaunchNeed) -> str:
            """*base*'s family type for one phase's need; *base* when none declared."""
            # Review finding shown invalid: a named CPU type is a resource floor, never
            # an override; a regrade re-reads the same digest, and a family that cannot
            # hold it could not run the task's declared limits either.
            typed = launch_type(need, base)
            if typed is not None:
                return typed
            asked = f"the task needs {need.cpus} vCPUs, {need.memory_mib} MiB"
            if sizes(base):
                named = f" (the launch named {floor})" if floor else ""
                raise GcpBatchRefused(
                    f"{asked}; no {base.split('-')[0]} machine type holds that{named}"
                )
            known = "is smaller" if machine_shape(base) else "has no known size"
            raise GcpBatchRefused(f"{asked}; the named {floor} {known}")

        # Review finding shown invalid (PR 4594: a plain team is sized here, without its
        # sidecars): `team_job` means the older `team-agent` alone. A plain team's
        # `team-harness` config takes the ordinary sum below, sidecars counted.
        if team_job:
            n_agents, hub_cpus, hub_memory_mb = team_sizing_inputs(
                spec.harbor_job_config
            )
            team_cpus, team_mem = team_vm_resources(
                declared,
                n_agents=n_agents,
                hub_cpus=hub_cpus,
                hub_memory_mib=hub_memory_mb,
            )
            agent_need = (
                LaunchNeed()
                if "agent" in gpu_phases
                else LaunchNeed(
                    cpus=team_cpus,
                    memory_mib=team_mem,
                    at_once=at_once,
                    trials=trials,
                    declared=True,
                    reserve=True,
                    floor=floor,
                )
            )
        else:
            # A GPU phase runs on its GPU shape, never on the family sized here.
            agent_need = (
                LaunchNeed()
                if "agent" in gpu_phases
                else raised_for_unbounded(
                    agent_phase_need(declared, in_place=in_place, **sizing),
                    declared,
                    s.machine_type,
                )
            )
        agent = phase_type(agent_need)
        grader = phase_type(
            LaunchNeed()
            if "grader" in gpu_phases
            else phase_need(declared.grader_cpus, declared.grader_memory_mib, **sizing)
        )
        limits = None
        # Only the grader drops to what it measured: an agent's run is what scores
        # compare, so it keeps its declared size and limits.
        peak = kwargs.get(GRADER_PEAK)
        if isinstance(peak, Mapping) and not (in_place or floor):
            measured = sized_from_peak(
                base,
                declared.grader_cpus,
                declared.grader_memory_mib,
                peak,
                at_once=at_once,
            )
            # A measurement only ever shrinks the grader, and only with a lowered limit:
            # that limit is what marks the run, fails it closed and keeps its peak out.
            if (
                measured is not None
                and _holds_less(measured[0], grader)
                and (measured[1] or measured[2])
            ):
                grader, cpus, memory_mib = measured
                limits = ContainerLimits(cpus=cpus, memory_mib=memory_mib)
        # A named type counts as sized too, so fallbacks and group shapes must hold it.
        machine = agent if agent != base or floor else None
        image_bytes, images_read = await _image_sizes(clients, images)
        read = read and images_read
        # The configured type, not a named GPU one, sets the ceiling: no job names an A3
        # type (0 of 8,168) and the longest task declares 24 h (checked 2026-10-29).
        short = provisioning_model == "FLEX_START" or (
            machine or s.machine_type
        ).startswith("a3")
        waves = (
            trials
            if team_job
            else trial_waves(spec.harbor_job_config, self._n_concurrent_trials)
        )
        try:
            run = {
                phase.value: run_seconds(
                    phase.value,
                    declared,
                    floor=s.max_run_seconds,
                    multipliers=spec.harbor_job_config,
                    short_ceiling=short,
                    graded_in_place=in_place,
                    waves=waves,
                )
                for phase in BatchPhase
            }
            # A disk the launch names replaces the default as the floor, raised to what
            # the task needs; with no images and no declared storage nothing is derived.
            # Finding shown invalid (headless review, 2026-11-14): storage alone, an
            # image size unread, never shrinks the disk, since `boot_disk_gb` returns at
            # least its floor (the default or the named disk), the old answer or more.
            disk = (
                derive_boot_disk_gb(
                    declared,
                    image_bytes,
                    default=int(kwargs.get("disk_gb") or s.boot_disk_gb),
                    cap=s.boot_disk_gb_max,
                )
                if image_bytes or declared.storage_mib
                else None
            )
        except ValueError as exc:
            raise GcpBatchRefused(str(exc)) from None
        return _DerivedShape(
            machine_type=machine,
            grader_machine_type=None if in_place else grader,
            grader_limits=limits,
            boot_disk_gb=disk,
            run_seconds=run,
            agent_need=agent_need,
            read=read,
            host_kernel_min=host_kernel_min,
        )

    def _shapes(self, kwargs: dict[str, Any]) -> tuple[str, bool, dict[str, list[str]]]:
        """A new handle's CPU type, whether the job named it, and each GPU phase's
        shapes; a GPU group's decided shape is never a CPU phase's type."""
        requested = _cpu_machine_type(kwargs)
        try:
            shapes = {
                phase.value: found
                for phase in BatchPhase
                if (found := phase_shapes(self._settings, kwargs, phase.value))
            }
        except PlacementConfigError as exc:
            raise GcpBatchRefused(str(exc)) from None
        return requested or self._settings.machine_type, bool(requested), shapes

    def _placement_settings(self, typed: GcpBatchHandle) -> GcpBatchSettings:
        """The live phase's candidates: a GPU phase tries its GPU shapes only."""
        shapes = typed.gpu_shapes.get(typed.phase.value)
        if not shapes:
            return self._settings
        return _limit_zones(self._settings.for_shapes(shapes), shapes)

    def _machine_type_of(
        self, typed: GcpBatchHandle, phase: BatchPhase | None = None
    ) -> str:
        """The shape `phase` (default: the live one) asks for first."""
        live = phase or typed.phase
        shapes = typed.gpu_shapes.get(live.value)
        if shapes:
            return shapes[0]
        if live is BatchPhase.GRADER and typed.grader_machine_type:
            return typed.grader_machine_type
        return typed.machine_type or self._settings.machine_type

    def _boot_image_of(self, typed: GcpBatchHandle) -> str:
        return typed.boot_image or self._settings.boot_image

    def _boot_disk_of(
        self, typed: GcpBatchHandle, phase: BatchPhase | None = None
    ) -> int:
        """The disk *phase* (default: the live one) launches on: a grader's own when its
        agent tree set one, else the job's."""
        if (phase or typed.phase) is BatchPhase.GRADER and typed.grader_boot_disk_gb:
            return typed.grader_boot_disk_gb
        return typed.boot_disk_gb or self._settings.boot_disk_gb

    async def _grader_disk(self, typed: GcpBatchHandle) -> int | None:
        """The grader's disk, sized from the agent tree it stores; None keeps the job's
        disk, as when there is no tree or its manifest is missing or corrupt."""
        digest = typed.agent.output_digest
        if digest is None:
            return None
        tree = await self._tree_bytes(typed.trees, typed.job_id, digest)
        if tree is None:
            return None
        return grader_boot_disk_gb(
            self._boot_disk_of(typed, BatchPhase.AGENT),
            tree,
            cap=self._settings.boot_disk_gb_max,
        )

    async def _tree_bytes(
        self, trees: CasLocation | None, job_id: UUID, digest: str
    ) -> int | None:
        """The logical bytes of the tree at *digest*; None when its manifest is missing
        or corrupt, while any other fault raises as every other read here does."""
        try:
            raw = await self._provider_read(
                "cas.read",
                lambda clients: read_layer_manifest(
                    self._tree_store(clients, trees, job_id), digest
                ),
            )
            # Review finding shown invalid: an admission gate is a cap, which Code rule
            # 12 bars without an incident. Summing 1,000,000 directories (29 MB) takes
            # ~0.5 s and 28 MiB off the loop, less than ingest's whole decode of it.
            return await asyncio.to_thread(manifest_logical_bytes, raw)
        # Review finding shown invalid: a manifest over 32 MiB (`TooLarge`) also fails
        # ingest, which reads each phase manifest under that bound (batch_evidence.py),
        # so a larger grader disk would not save the job.
        except (FileNotFoundError, ValueError) as exc:
            logger.warning(
                "tree %s of %s unreadable, so its grader keeps the job's disk: %r",
                digest,
                job_id,
                exc,
            )
            return None

    def _provisioning_of(self, typed: GcpBatchHandle) -> str:
        return typed.provisioning_model or self._settings.provisioning_model

    def _stall_reason(
        self, typed: GcpBatchHandle, view: BatchJobView
    ) -> tuple[str, str] | None:
        """(outcome, reason_code) when the waiting attempt should move (KTD10)."""
        if view.state not in (QUEUED, SCHEDULED):
            return None
        record = typed.live()
        texts = [e.description for e in view.events]
        if any(QUOTA_MARK in t.lower() for t in texts):
            if not record.skip_quota_check:
                return "quota_recreate", "QUOTA_CHECK"
            return "stalled", "QUOTA_CHECK"
        if any(RESOURCE_EXHAUSTED_MARK in t for t in texts):
            return "stalled", "RESOURCE_POOL_EXHAUSTED"
        since = record.scheduled_at or record.created_at
        if (
            view.state == SCHEDULED
            and since is not None
            and (self._clock() - since).total_seconds()
            >= self._settings.placement_timeout_seconds
        ):
            return "stalled", "placement_timeout"
        return None

    async def _next_target(self, typed: GcpBatchHandle) -> AdvanceTarget | None:
        """The position after the live attempt's, or None when the order is spent."""
        clients = await self._c()
        record = typed.live()
        reserving = self._reserving(clients, typed)
        if reserving and record.zone is None:
            return None  # the unbound last resort: nothing after it but the budget
        positions = await self._positions(clients, typed, reserving=reserving)
        current = (record.candidate_index, record.machine_type, record.zone)
        # Absent from a refreshed eligibility (its zone dropped): the candidate's
        # other zones still come before the next candidate.
        rest = [
            p for p in positions if p.candidate_index >= (record.candidate_index or 0)
        ]
        for i, position in enumerate(positions):
            if (
                position.candidate_index,
                position.machine_type,
                position.zone,
            ) == current:
                rest = positions[i + 1 :]
                break
        if not rest:
            return None
        nxt = rest[0]
        return AdvanceTarget(
            candidate_index=nxt.candidate_index,
            region=nxt.region,
            zone=nxt.zone,
            machine_type=nxt.machine_type,
        )

    async def _target_from_candidate(
        self, typed: GcpBatchHandle, settled: SettledPlacement
    ) -> AdvanceTarget | None:
        """The first position of the settled candidate in the live order, leading
        with the shape the group was sized on when that candidate offers it."""
        clients = await self._c()
        positions = await self._positions(
            clients, typed, reserving=self._reserving(clients, typed)
        )
        nxt = next(
            iter(
                _from_settled(positions, settled)
                or _from_settled(positions, settled._replace(machine_type=None))
            ),
            None,
        )
        if nxt is None:
            return None
        return AdvanceTarget(
            candidate_index=nxt.candidate_index,
            region=nxt.region,
            zone=nxt.zone,
            machine_type=nxt.machine_type,
        )

    async def _group_ahead(
        self, typed: GcpBatchHandle, observer: PlacementObserver | None
    ) -> SettledPlacement | None:
        """The group's decision when it sits past this agent job's candidate."""
        if typed.phase is not BatchPhase.AGENT:
            return None
        settled = await _current_placement(observer)
        if settled is None:
            return None
        if settled.candidate_index <= (typed.live().candidate_index or 0):
            return None
        return settled

    async def _follow_settled(
        self,
        typed: GcpBatchHandle,
        settled: SettledPlacement,
        observer: PlacementObserver | None,
    ) -> GcpBatchHandle:
        """Durable target at the group's candidate, then cancel the queued job; the
        CANCELLED poll releases the hold and places there (Macroscope r8)."""
        target = await self._target_from_candidate(typed, settled)
        if target is None:
            return typed
        record = typed.live()
        await _notify_ended(
            observer,
            record.candidate_index or 0,
            record.attempt,
            "superseded",
            "GROUP_MOVED",
            phase=typed.phase.value,
        )
        typed = typed.model_copy(update={"advance_pending": target})
        await self._write_handle(typed)
        await self._cancel_job(_live_job_name(typed))
        logger.warning(
            "batch %s %s: group decision moved to candidate %s; cancelling to follow",
            typed.job_id,
            typed.phase.value,
            target.candidate_index,
        )
        return typed

    async def _globally_paced(self, observer: PlacementObserver | None) -> bool:
        """True when the group's shared decision is paced by the global CPU cap
        (180): a zone or region move cannot help, so the caller should wait."""
        settled = await _current_placement(observer)
        return (
            settled is not None
            and settled.quota_paced is not None
            and settled.quota_paced.get("metric") == GLOBAL_CPUS_METRIC
        )

    async def _globally_paced_now(
        self, typed: GcpBatchHandle, observer: PlacementObserver | None
    ) -> bool:
        """The stored marker is a snapshot (frL_O, frRZd): confirm it against the
        live global metric before it suppresses a move or extends the hold."""
        settled = await _current_placement(observer)
        if (
            settled is None
            or settled.quota_paced is None
            or settled.quota_paced.get("metric") != GLOBAL_CPUS_METRIC
        ):
            return False
        clients = await self._c()
        if clients.capacity is None:
            return True
        # frXXq: partial recovery (room for some VMs, not the paced group) holds.
        group_size = settled.quota_paced.get("group_size")
        return await global_pacing_holds(
            self._placement_settings(typed),
            clients.capacity,
            self._machine_type_of(typed) if _chosen(typed)[0] else None,
            int(group_size) if isinstance(group_size, int) else 1,
        )

    async def _request_advance(
        self,
        typed: GcpBatchHandle,
        outcome: str,
        reason: str,
        observer: PlacementObserver | None,
    ) -> GcpBatchHandle:
        """Step 1: durable target first, then ask Batch to cancel the stalled job."""
        record = typed.live()
        release_for_quota = reason == "QUOTA_CHECK" and _idle_reservation(record)
        if reason == "QUOTA_CHECK" and (
            record.running_at is not None or record.reservation_state == "consumed"
        ):
            return typed
        if reason == "QUOTA_CHECK":
            # fpFEK: the persisted decision is a pre-creation snapshot; a
            # routine re-check refreshes it before trusting it to suppress this.
            await _notify_started(
                observer,
                self._reported_position(
                    record.candidate_index or 0,
                    record.machine_type or self._machine_type_of(typed),
                ),
                record.attempt,
                phase=typed.phase.value,
            )
        globally_paced = reason == "QUOTA_CHECK" and await self._globally_paced_now(
            typed, observer
        )
        if outcome == "quota_wait" and not globally_paced:
            return typed
        if globally_paced and not release_for_quota:
            # Moving zones or regions cannot help a global cap; wait for the
            # next wave instead of burning a cancel/re-create cycle (180).
            key = (typed.job_id, typed.phase.value, record.attempt)
            if key not in self._waiting_logged:
                self._waiting_logged.add(key)
                logger.warning(
                    "batch %s %s stalled (QUOTA_CHECK); %s is the pacer, not "
                    "this candidate — waiting for the next wave instead of moving",
                    typed.job_id,
                    typed.phase.value,
                    GLOBAL_CPUS_METRIC,
                )
            return typed
        if release_for_quota:
            typed = await self._note_consumed(typed)
            if typed.live().reservation_state == "consumed":
                return self._apply_quota_hold(typed, False)
        target = None
        if not globally_paced and outcome != "quota_recreate":
            target = await self._next_target(typed)
            if target is None and not release_for_quota:
                key = (typed.job_id, typed.phase.value, record.attempt)
                if key not in self._waiting_logged:
                    self._waiting_logged.add(key)
                    logger.warning(
                        "batch %s %s stalled (%s), nothing left; waiting on budget",
                        typed.job_id,
                        typed.phase.value,
                        reason,
                    )
                return typed
            # Only leaving the candidate spends it; another zone is a zone outcome.
            if target is not None and target.candidate_index <= (
                record.candidate_index or 0
            ):
                outcome = "stalled_zone"
        report_move = target is not None or (
            not globally_paced and outcome == "quota_recreate"
        )
        if target is None:
            target = AdvanceTarget(
                candidate_index=record.candidate_index or 0,
                region=record.region or self._settings.region or "",
                zone=record.zone,
                machine_type=record.machine_type or self._machine_type_of(typed),
                skip_quota_check=outcome == "quota_recreate" or record.skip_quota_check,
            )
        if report_move:
            chosen = await _notify_ended(
                observer,
                record.candidate_index or 0,
                record.attempt,
                outcome,
                reason,
                phase=typed.phase.value,
                # Eligibility can skip candidates: report the actual destination.
                next_candidate_index=target.candidate_index,
            )
            if chosen is not None and (
                chosen.candidate_index != target.candidate_index
                or (chosen.machine_type or target.machine_type) != target.machine_type
            ):
                # The group sized the move for every sibling: this runner follows
                # it too, index and machine type alike (Macroscope r6).
                retargeted = await self._target_from_candidate(typed, chosen)
                if retargeted is not None:
                    target = retargeted
        if release_for_quota:
            # Apply after retargeting so a new destination still waits on quota.
            target = target.model_copy(update={"release_for_quota": True})
        typed = typed.model_copy(update={"advance_pending": target})
        await self._write_handle(typed)
        await self._cancel_job(_live_job_name(typed))
        logger.warning(
            "batch %s %s stalled (%s); cancelling to move to %s/%s on %s",
            typed.job_id,
            typed.phase.value,
            reason,
            target.region,
            target.zone,
            target.machine_type,
        )
        return typed

    async def _complete_advance(
        self, typed: GcpBatchHandle, observer: PlacementObserver | None
    ) -> RunHandle:
        """Step 2: the stalled job is CANCELLED; release, then place the target."""
        target = typed.advance_pending
        assert target is not None
        if not target.skip_quota_check or target.release_for_quota:
            typed = await self._release(typed, typed.phase)
            await self._write_handle(typed)
            if typed.live().reservation:
                return self._run_handle(typed, RunStatus.RUNNING)
            if target.release_for_quota:
                record = typed.live()
                typed = _with_record(
                    typed,
                    PhaseRecord(
                        attempt=_next_attempt(record),
                        quota_held_at=record.quota_held_at,
                    ),
                )
                await self._write_handle(typed)
        return await self._place(typed, observer)

    async def _expire_budget(
        self,
        typed: GcpBatchHandle,
        observer: PlacementObserver | None,
        *,
        hold: ReservationHold | None = None,
    ) -> RunHandle:
        """R21: release holds and settle expiry after any live job stops."""
        record = typed.live()
        if hold is not None and (hold.name, hold.zone) != (
            record.reservation,
            record.zone,
        ):
            await self._release_reservation(hold.name, zone=hold.zone)
        if record.job_name is not None and record.state in LIVE_STATES:
            # A live job is cancelled first and terminalized only once Batch
            # reports it stopped; releasing under a running VM would strand it.
            if record.state != CANCELLATION_IN_PROGRESS:
                with contextlib.suppress(BatchJobMissing):
                    await self._cancel_job(record.job_name)
            if not typed.budget_expired:
                typed = typed.model_copy(update={"budget_expired": True})
                logger.warning(
                    "batch %s %s: placement budget spent; cancelling before failing",
                    typed.job_id,
                    typed.phase.value,
                )
            await self._write_handle(typed)
            return self._run_handle(typed, RunStatus.RUNNING)
        if typed.cancel_requested or await _cancel_wanted(observer):
            # An explicit cancel that arrived while Batch was stopping wins.
            return await self._terminal(typed, RunStatus.CANCELLED, None)
        await _notify_ended(
            observer,
            record.candidate_index or 0,
            record.attempt,
            "budget_expired",
            CAPACITY_UNAVAILABLE,
            phase=typed.phase.value,
        )
        # Globally paced this long is a retry hint, not a hard failure (180
        # addendum 2; the registry carries this reason).
        paced = await self._globally_paced(observer)
        reason = CAPACITY_UNAVAILABLE_QUOTA_PACED if paced else CAPACITY_UNAVAILABLE
        hint = " — retry after the quota raise" if paced else ""
        return await self._terminal(
            typed,
            RunStatus.FAILED,
            f"no capacity for the {typed.phase.value} phase within "
            f"{self._settings.placement_total_seconds}s across the declared "
            f"candidates{hint}",
            failure=(typed.phase.value, reason, True),
        )

    async def _delete_secret(self, typed: GcpBatchHandle) -> GcpBatchHandle:
        if typed.secret_deleted or typed.secret_id is None:
            return typed
        await self._delete_secret_id(typed.secret_id)
        if typed.grader_secret_id is not None:
            await self._delete_secret_id(typed.grader_secret_id)
        return typed.model_copy(update={"secret_deleted": True})

    def _phases_payload(self, typed: GcpBatchHandle) -> dict[str, Any]:
        """Cost basis for 226: per-phase Batch timings and states, off the handle."""
        started = typed.placement_started_at
        payload = {
            "job_id": str(typed.job_id),
            "machine_type": self._machine_type_of(typed),
            "boot_image": self._boot_image_of(typed),
            "provisioning_model": self._provisioning_of(typed),
            "placement_attempts": typed.live().attempt,
            "placement_started_at": started.isoformat() if started else None,
            "advance_pending": (
                typed.advance_pending.model_dump(mode="json")
                if typed.advance_pending
                else None
            ),
            "phases": {
                phase: record.model_dump(mode="json")
                for phase, record in (("agent", typed.agent), ("grader", typed.grader))
                if record is not None
            },
        }
        return payload

    async def _terminal(
        self,
        typed: GcpBatchHandle,
        status: RunStatus,
        error: str | None,
        *,
        failure: tuple[str, str, bool] | None = None,
    ) -> RunHandle:
        """Settle *typed* at *status*, saving the terminal handle row."""
        typed = await self._delete_secret(typed)
        typed = await self._release(typed, BatchPhase.AGENT, BatchPhase.GRADER)
        update: dict[str, Any] = {
            "advance_pending": None,
            "terminal_status": status.value,
        }
        if failure is not None:
            update["terminal_failure"] = TerminalFailure(
                stage=failure[0], reason=failure[1], retryable=failure[2], error=error
            )
        typed = typed.model_copy(update=update)
        await self._write_handle(typed)
        return self._run_handle(
            typed, status, error=error, finished=True, failure=failure
        )

    def _settled(self, typed: GcpBatchHandle) -> RunHandle:
        """A Deciding handle that already terminalized: re-read, never re-placed."""
        assert typed.terminal_status is not None
        status = RunStatus(typed.terminal_status)
        settled = typed.terminal_failure
        if settled is not None:
            return self._run_handle(
                typed,
                status,
                error=settled.error,
                finished=True,
                failure=(settled.stage, settled.reason, settled.retryable),
            )
        # No record means unclassified: the worker classifies, never "capacity".
        return self._run_handle(typed, status, finished=True)

    async def _finish_group_grader_cancel(
        self,
        typed: GcpBatchHandle,
        cancel_at: datetime,
        *,
        hold: ReservationHold | None = None,
    ) -> RunHandle:
        """Release a grader hold once there is no live Batch job to consume it."""
        # Review finding shown invalid: placement looks up a grader whose create
        # reply was lost and rechecks Cancel before create. Status uses the Batch
        # job state. Both paths release the hold here once no live grader can use it.
        clients = await self._c()
        record = typed.live()
        if hold is not None and hold.name != record.reservation:
            await self._release_reservation(hold.name, zone=hold.zone)
        if record.reservation:
            if clients.reservations is None and clients.release_pause_reservation:
                await clients.release_pause_reservation(record.reservation)
                typed = _with_record(
                    typed,
                    record.model_copy(
                        update={"reservation": None, "reservation_state": "released"}
                    ),
                )
            else:
                typed = await self._release(typed, BatchPhase.GRADER)
            if typed.live().reservation:
                raise TimeoutError(
                    f"reservation {record.reservation} deletion unconfirmed"
                )
        if (
            hold is None
            and (record.reservation is None or typed.advance_pending is not None)
            and (clients.reservations or clients.release_pause_reservation)
        ):
            await self._release_unrecorded_holds(typed)
        typed = typed.model_copy(update={"grader_cancel_requested_at": cancel_at})
        return await self._terminal(typed, RunStatus.CANCELLED, None)

    async def _cancel_unstarted_grader(
        self, typed: GcpBatchHandle, job_name: str, cancel_at: datetime
    ) -> tuple[GcpBatchHandle, RunHandle | None]:
        """Send one grader stop and leave acknowledgement to the next Batch event."""
        record = typed.live()
        if typed.grader_cancel_sent or record.state == CANCELLATION_IN_PROGRESS:
            typed = typed.model_copy(
                update={
                    "grader_cancel_job_name": job_name,
                    "grader_cancel_requested_at": cancel_at,
                    "grader_cancel_sent": True,
                }
            )
            await self._write_handle(typed)
            return typed, self._run_handle(typed, RunStatus.RUNNING)
        if record.reservation and not _phase_started(record):
            if (await self._c()).reservations is None:
                raise ConnectionError("cannot confirm the grader reservation is unused")
            typed = await self._note_consumed(typed)
        if _phase_started(typed.live()):
            if typed.grader_cancel_job_name == job_name:
                await self._write_handle(typed)
                return typed, self._run_handle(typed, RunStatus.RUNNING)
            return typed, None
        typed = typed.model_copy(
            update={
                "grader_cancel_job_name": job_name,
                "grader_cancel_requested_at": cancel_at,
            }
        )
        await self._write_handle(typed)
        try:
            await self._cancel_job(job_name)
        except BatchJobMissing:
            return typed, await self._finish_group_grader_cancel(typed, cancel_at)
        typed = typed.model_copy(update={"grader_cancel_sent": True})
        await self._write_handle(typed)
        return typed, self._run_handle(typed, RunStatus.RUNNING)

    async def _finish_pause_cancel(
        self, typed: GcpBatchHandle, observer: PlacementObserver | None
    ) -> RunHandle:
        """Owner cancellation takes priority over parking the trial for Resume."""
        if typed.cancel_requested or await _cancel_wanted(observer):
            return await self._terminal(typed, RunStatus.CANCELLED, None)
        cancel_at = typed.pause_cancel_requested_at or self._clock()
        pause_at = min(typed.observed_group_pause_at or cancel_at, cancel_at)
        parked = await self._park_for_pause(typed, pause_at)
        # Batch reported CANCELLED or missing, and parking confirmed hold release.
        # Resume can place a replacement only after both checks, even if it woke
        # the workflow before Batch finished cancelling.
        return await self._place(parked, observer)

    async def status(
        self, handle: RunHandle, *, observer: PlacementObserver | None = None
    ) -> RunHandle:
        """Advance the job one poll from its stored handle."""
        return await self._status(await self._rehydrate(handle), observer)

    async def _status(
        self,
        typed: GcpBatchHandle,
        observer: PlacementObserver | None,
        *,
        observed_view: BatchJobView | None = None,
    ) -> RunHandle:
        """One poll of *typed*: settle, advance a phase, or report it running."""
        if observer is not None and _chosen(typed)[1]:
            observer = _SizedSiblingObserver(observer, self._machine_type_of(typed))
        if typed.operator_id is not None and typed.terminal_status is not None:
            return self._settled(typed)
        record = typed.live()
        if record.job_name is None:
            if typed.terminal_status is not None:
                return self._settled(typed)
            return await self._place(typed, observer)
        job_name = record.job_name
        grader_cancel_pending = typed.grader_cancel_job_name == job_name
        cancel_at = typed.grader_cancel_requested_at if grader_cancel_pending else None
        if not grader_cancel_pending and not _phase_started(record):
            cancel_at = await _group_grader_cancel_at(typed, observer)
        try:
            view = (
                observed_view
                if observed_view is not None
                else await self._get_job(job_name)
            )
        except BatchJobMissing:
            if cancel_at is not None:
                return await self._finish_group_grader_cancel(typed, cancel_at)
            if typed.pause_cancel_requested_at is not None:
                return await self._finish_pause_cancel(typed, observer)
            return await self._terminal(
                typed, RunStatus.FAILED, f"batch job {job_name} no longer exists"
            )
        record = await self._looked(record, view)
        typed = _with_record(typed, record)

        if cancel_at is not None:
            if view.state == CANCELLED:
                record = await self._with_preemptions(typed, typed.live(), view)
                typed = _with_record(typed, record)
                return await self._finish_group_grader_cancel(typed, cancel_at)
            if view.state in LIVE_STATES:
                typed, waiting = await self._cancel_unstarted_grader(
                    typed, job_name, cancel_at
                )
                if waiting is not None:
                    return waiting
                record = typed.live()
            if grader_cancel_pending:
                typed = typed.model_copy(
                    update={
                        "grader_cancel_job_name": None,
                        "grader_cancel_requested_at": None,
                        "grader_cancel_sent": False,
                    }
                )

        # Review finding shown invalid: Pause uses this phase's Batch view and
        # durable cancel intent. The phase keeps its hold until Batch settles.
        pause_at = (
            await _group_pause_at(typed, observer)
            if view.state in LIVE_STATES
            and view.state != CANCELLATION_IN_PROGRESS
            and not _phase_started(record)
            and typed.pause_cancel_requested_at is None
            and typed.advance_pending is None
            and not typed.budget_expired
            else None
        )
        if pause_at is not None:
            typed = typed.model_copy(update={"observed_group_pause_at": pause_at})
        if pause_at is not None or typed.pause_cancel_requested_at is not None:
            if view.state in LIVE_STATES:
                if (
                    record.reservation
                    and not _phase_started(record)
                    and view.state != CANCELLATION_IN_PROGRESS
                    and (await self._c()).reservations is None
                ):
                    raise ConnectionError(
                        "cannot confirm the Batch reservation is unused"
                    )
                typed = await self._note_consumed(typed)
                record = typed.live()
            if (
                view.state in LIVE_STATES
                and view.state != CANCELLATION_IN_PROGRESS
                and not _phase_started(record)
            ):
                # A worker restart must still recognize a cancellation it sent.
                if typed.pause_cancel_requested_at is None:
                    typed = typed.model_copy(
                        update={"pause_cancel_requested_at": self._clock()}
                    )
                await self._write_handle(typed)
                try:
                    view = await self._get_job(job_name)
                    typed = _with_record(typed, await self._looked(record, view))
                    typed = await self._note_consumed(typed)
                    record = typed.live()
                    if (
                        view.state in LIVE_STATES
                        and view.state != CANCELLATION_IN_PROGRESS
                        and not _phase_started(record)
                    ):
                        await self._cancel_job(job_name)
                        return self._run_handle(typed, RunStatus.RUNNING)
                except BatchJobMissing:
                    return await self._finish_pause_cancel(typed, observer)
                if pause_at is not None and _phase_started(record):
                    # The final check saw the job running before we sent anything.
                    typed = typed.model_copy(update={"pause_cancel_requested_at": None})
            if typed.pause_cancel_requested_at is not None and view.state == CANCELLED:
                record = await self._with_preemptions(typed, typed.live(), view)
                typed = _with_record(typed, record)
                return await self._finish_pause_cancel(typed, observer)
            if (
                typed.pause_cancel_requested_at is not None
                and view.state in LIVE_STATES
            ):
                await self._write_handle(typed)
                return self._run_handle(typed, RunStatus.RUNNING)
            if typed.pause_cancel_requested_at is not None:
                typed = typed.model_copy(update={"pause_cancel_requested_at": None})

        # Tracked before the expiry latch (fo2lp): a job paced on this very
        # poll must get the hold before this poll can also decide it's spent.
        stall = self._stall_reason(typed, view) if view.state in LIVE_STATES else None
        target = typed.advance_pending
        consumed = record.reservation_state == "consumed"
        running = _phase_started(record)
        quota_cancel_ran = False
        if target is not None and target.release_for_quota:
            if (
                running
                and view.state in LIVE_STATES
                and record.quota_held_at is not None
            ):
                target = target.model_copy(
                    update={"quota_held_before_running": record.quota_held_at}
                )
                # Keep the old deadline available if the sent cancel later wins.
                record = record.model_copy(update={"quota_held_at": None})
                typed = _with_record(typed, record).model_copy(
                    update={"advance_pending": target}
                )
            quota_cancel_ran = running or target.quota_held_before_running is not None
            if view.state not in LIVE_STATES and view.state != CANCELLED:
                typed = self._apply_quota_hold(typed, False)
                record = typed.live()
        elif running:
            typed = self._apply_quota_hold(typed, False)  # capacity is in hand
        else:
            typed = await self._track_quota_hold(typed, stall, observer)
        release_idle = (
            _idle_reservation(record)
            and typed.live().quota_held_at is not None
            and stall is not None
        )
        if release_idle and stall is not None and stall[1] != "QUOTA_CHECK":
            # A cap snapshot alone does not distinguish a stalled job from one
            # whose fresh reservation is about to be consumed.
            stall = ("quota_wait", "QUOTA_CHECK")
        if typed.budget_expired or (
            target is not None
            and target.release_for_quota
            and not quota_cancel_ran
            and view.state in LIVE_STATES
            and self._budget_expired(typed)
        ):
            # The persisted intent outranks every later Batch state (Devin r8).
            return await self._expire_budget(typed, observer)
        if view.state in LIVE_STATES:
            if quota_cancel_ran:
                # Keep the sent cancel's intent until Batch reports its outcome.
                if view.state == RUNNING:
                    typed = await self._note_consumed(typed)
            elif target is not None:
                # Retry a cancel that has yet to reach Batch.
                if view.state != CANCELLATION_IN_PROGRESS:
                    await self._cancel_job(job_name)
            elif (
                view.state != RUNNING
                and (not consumed or record.running_at is None)
                and self._budget_expired(typed)
            ):
                # Compute use skips the short stall timeout. The total deadline
                # still applies until Batch reports the phase running.
                return await self._expire_budget(typed, observer)
            elif view.state == RUNNING or consumed:
                typed = await self._note_consumed(typed)
            elif (
                not release_idle
                and (moved := await self._group_ahead(typed, observer)) is not None
            ):
                # Created or adopted behind a decision that moved meanwhile: the
                # queued job is cancelled and follows before it holds a VM.
                typed = await self._follow_settled(typed, moved, observer)
            else:
                if stall is not None:
                    try:
                        typed = await self._request_advance(typed, *stall, observer)
                    except PlacementConfigError as exc:
                        # A stalled SCHEDULED job holds no VM: cancel it, then refuse.
                        with contextlib.suppress(BatchJobMissing):
                            await self._cancel_job(job_name)
                        return await self._refuse_placement(typed, exc)
            await self._write_handle(typed)
            return self._run_handle(typed, RunStatus.RUNNING)
        if view.state in TERMINAL_STATES:
            record = await self._with_preemptions(typed, typed.live(), view)
            typed = _with_record(typed, record)
        if view.state == CANCELLED and target is not None:
            if typed.cancel_requested or await _cancel_wanted(observer):
                return await self._terminal(typed, RunStatus.CANCELLED, None)
            if target.quota_held_before_running is not None:
                typed = _with_record(
                    typed,
                    record.model_copy(
                        update={"quota_held_at": target.quota_held_before_running}
                    ),
                )
            if self._budget_expired(typed):
                return await self._expire_budget(typed, observer)
            return await self._complete_advance(typed, observer)
        if view.state == CANCELLED:
            return await self._terminal(typed, RunStatus.CANCELLED, None)
        if view.state == FAILED:
            detail = await self._error_detail(typed) or view.last_description()
            if typed.cancel_requested:
                return await self._terminal(
                    typed,
                    RunStatus.CANCELLED,
                    f"batch {typed.phase.value} job failed: {detail}",
                )
            group = view.task_group
            if (
                typed.operator_id is not None
                and self._provisioning_of(typed) == "SPOT"
                and group is not None
                and await self._provider_read(
                    "batch.get_task",
                    lambda clients: clients.batch.spot_preempted(group),
                )
            ):
                record = record.model_copy(
                    update={"preempted": True, "preemption_checked": True}
                )
                typed = _with_record(typed, record)
                return await self._terminal(
                    typed,
                    RunStatus.FAILED,
                    "Batch Spot VM preempted",
                    failure=(typed.phase.value, "spot_preempted", True),
                )
            # The failed phase is the stage: a crashed grader regrades retained output.
            return await self._terminal(
                typed,
                RunStatus.FAILED,
                f"batch {typed.phase.value} job failed: {detail}",
                failure=(typed.phase.value, BATCH_JOB_FAILED, False),
            )
        if view.state != SUCCEEDED:
            return await self._terminal(
                typed, RunStatus.FAILED, f"batch job in unexpected state {view.state}"
            )

        if typed.settled_at_agent and typed.terminal_status is not None:
            # A re-poll reads back how the agent phase settled the job: as agent-only,
            # the checks below skip the lost copy and would turn its failure to success.
            return self._settled(typed)
        done = await self._done(typed, typed.phase)
        if done is None:
            return await self._terminal(
                typed,
                RunStatus.FAILED,
                f"batch {typed.phase.value} job succeeded but wrote no done.json",
            )
        record = record.model_copy(
            update={
                "usage": await self._usage(typed, typed.phase),
                "output_digest": done.output_digest,
                "harbor_status": done.status.value,
                "harbor_exit_code": done.harbor_exit_code,
                "error": done.error,
                "image_digests": dict(done.image_digests),
                "harbor_commit": done.harbor_commit,
            }
        )
        typed = _with_record(typed, record)
        if typed.phase is BatchPhase.GRADER and _lowered_limits_may_have_failed(
            record.usage, typed.grader_limits
        ):
            # The lane reports this phase failed, so its attempt closes as the
            # platform's (the job's reason), never as a completed, user-paid one.
            typed = _with_record(typed, record.model_copy(update={"state": FAILED}))
            return await self._terminal(
                typed,
                RunStatus.FAILED,
                "grader under limits lowered to its measured peak was killed out of "
                "memory, timed out or went unwatched; its output regrades",
                failure=(BatchPhase.GRADER.value, GRADER_LOWERED_LIMIT_FAILURE, True),
            )
        if done.status is not RunStatus.SUCCEEDED:
            return await self._terminal(
                typed,
                done.status,
                done.error or f"harbor {typed.phase.value} phase {done.status.value}",
            )
        if typed.phase is BatchPhase.AGENT and not typed.agent_only:
            if _no_agent_output(record.usage):
                # A regrade would refuse every trial, so no grader VM is placed and the
                # agent's own records, with Harbor's exception, are the job's result.
                typed = typed.model_copy(update={"settled_at_agent": True})
                return await self._terminal(typed, RunStatus.SUCCEEDED, None)
            if _collection_lost_every_gradable_trial(record.usage):
                # Harbor's regrade refuses a record whose copy failed, so the agent
                # phase fails and settles the job: ingest stores its trials unscored.
                typed = _with_record(typed, record.model_copy(update={"state": FAILED}))
                # No older worker reads this handle while this one runs: a release stops
                # each worker before starting the next (`ge-release.sh`).
                typed = typed.model_copy(update={"settled_at_agent": True})
                return await self._terminal(
                    typed,
                    RunStatus.FAILED,
                    "artifact collection failed in the agent phase (a full boot disk "
                    "or a copy error; see the trial's artifacts manifest)",
                    failure=(BatchPhase.AGENT.value, ARTIFACT_COLLECTION_FAILED, False),
                )
            typed = await self._release(typed, BatchPhase.AGENT)
            typed = await self._advance_to_grader(typed)
            await self._write_handle(typed)
            return await self._place(typed, observer)
        return await self._terminal(typed, RunStatus.SUCCEEDED, None)

    async def runtime_state(
        self, job_id: UUID, *, external_ref: str | None = None
    ) -> RuntimeState:
        """Whether the job may still be live on Batch, read from its handle row."""
        try:
            typed = await self.read_typed_handle(job_id)
            if typed is None and external_ref:
                typed = await self._adopt_fallback_pending(
                    _parse_handle(external_ref, "external_ref")
                )
        except GcpBatchRefused:
            logger.warning("gcpbatch handle for %s cannot be probed", job_id)
            return RuntimeState.UNKNOWN  # a newer schema than this worker's
        except ValueError:
            # A malformed handle is never "absent": relaunching over a live job
            # would be worse than an unknown probe.
            logger.warning("gcpbatch handle for %s is malformed", job_id)
            return RuntimeState.UNKNOWN
        if typed is None:
            return RuntimeState.INACTIVE
        if typed.advance_pending is not None:
            return RuntimeState.ACTIVE  # KTD6: `cancel()` must win over `status()`
        job_name = typed.live().job_name
        if job_name is None:
            deciding = typed.terminal_status is None
            return RuntimeState.ACTIVE if deciding else RuntimeState.INACTIVE
        try:
            view = await self._get_job(job_name)
        except BatchJobMissing:
            return RuntimeState.INACTIVE
        except Exception:  # noqa: BLE001 -- unprovable is not inactive
            logger.warning("batch status probe failed for %s", job_id)
            return RuntimeState.UNKNOWN
        if view.state in LIVE_STATES:
            return RuntimeState.ACTIVE
        return RuntimeState.INACTIVE

    # -- cancel ----------------------------------------------------------

    async def cancel(
        self, handle: RunHandle, *, observer: PlacementObserver | None = None
    ) -> RunHandle:
        """Mark the handle cancel-requested and delete its live Batch job."""
        typed = await self._rehydrate(handle)
        typed = typed.model_copy(update={"cancel_requested": True})
        await self._write_handle(typed)
        record = typed.live()
        if record.job_name is None:
            if typed.terminal_status is not None:
                return self._settled(typed)
            await self._release_left_behind(typed)
            return await self._terminal(typed, RunStatus.CANCELLED, None)
        job_name = record.job_name
        try:
            view = await self._get_job(job_name)
        except BatchJobMissing:
            return await self._terminal(typed, RunStatus.CANCELLED, None)
        if view.state in TERMINAL_STATES:
            # The intent travels on `typed`: a pending advance ends, never completes.
            return await self._status(typed, observer)
        if view.state != CANCELLATION_IN_PROGRESS:
            await self._cancel_job(job_name)
            view = await self._get_job(job_name)
        typed = _with_record(typed, await self._looked(record, view))
        if view.state == CANCELLED:
            record = await self._with_preemptions(typed, typed.live(), view)
            typed = _with_record(typed, record)
            return await self._terminal(typed, RunStatus.CANCELLED, None)
        await self._write_handle(typed)
        return self._run_handle(
            typed, RunStatus.RUNNING, error="batch cancellation in progress"
        )

    # -- collect / cleanup ----------------------------------------------

    async def phase_tree(self, handle: RunHandle) -> ManifestPath:
        """The grading phase's job output as ingest reads it (the agent's when it
        grades in place), from the shipped phase manifests; none is extracted here."""
        typed = await self._rehydrate(handle)
        records = ((BatchPhase.AGENT, typed.agent), (BatchPhase.GRADER, typed.grader))
        handle_json = typed.model_dump_json(indent=2)

        async def read(clients: GcpBatchClients) -> PhaseTree:
            """Each phase's manifest from the store its handle records (U9)."""
            phases = [
                (
                    phase,
                    self._tree_store(clients, typed.trees, typed.job_id),
                    record.output_digest,
                )
                for phase, record in records
                if record is not None and record.output_digest is not None
            ]
            return await load_phase_tree(typed.job_id, phases, handle_json)

        tree = await self._provider_read("cas.read", read)
        phase = typed.grading_phase()
        return (
            tree.root
            / str(typed.job_id)
            / phase.value
            / LOCAL_JOBS_SUBDIR
            / str(typed.job_id)
        )

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        """Harbor's job result, read from the grading phase's shipped manifest (445)."""
        try:
            result_path = await self.phase_tree(handle) / "result.json"
        except GcpBatchRefused as exc:  # no handle: Harbor has written no result yet
            raise FileNotFoundError(f"no Harbor result for {handle.job_id}") from exc
        if not result_path.is_file():
            raise FileNotFoundError(
                f"no Harbor result at {result_path}; job may still be running"
            )
        return json.loads(await asyncio.to_thread(result_path.read_text))

    async def discard_secrets(self, job_id: UUID) -> EvidenceCleanupResult:
        """The only secrets the lane holds are in Secret Manager; they are deleted
        on every terminal path, and here once more for the never-launched case."""
        typed = await self.read_typed_handle(job_id)
        if typed is None or typed.secret_deleted or typed.secret_id is None:
            return EvidenceCleanupResult(complete=True, progressed=False)
        await self._write_handle(await self._delete_secret(typed))
        return EvidenceCleanupResult(complete=True, progressed=True)

    async def provider_metadata(self, job_id: UUID) -> dict[str, Any] | None:
        """Per-phase timings and states plus the bulk-output location, from the
        job's handle row."""
        typed = await self.read_typed_handle(job_id)
        if typed is None:
            return None
        payload = self._phases_payload(typed)
        payload["provider"] = PROVIDER
        payload["artifact_ref"] = f"gs://{typed.bucket}/jobs/{job_id}/"
        payload["output_digests"] = {
            "agent": typed.agent.output_digest,
            "grader": typed.grader.output_digest if typed.grader else None,
        }
        return payload

    # -- reconcile -------------------------------------------------------

    async def batch_views(
        self, external_refs: Iterable[str]
    ) -> dict[str, BatchJobView]:
        """Each running handle's job, read by name, concurrently. A job Batch no
        longer has is absent, and any other failed read raises."""
        named = []
        for external_ref in external_refs:
            try:
                name = _look_job_name(_parse_handle(external_ref, "external_ref"))
            except GcpBatchRefused:
                continue  # `batch_look` reports this row's handle
            if name is not None:
                named.append(name)
        names = list(dict.fromkeys(named))

        async def read(name: str) -> BatchJobView | None:
            """Job *name*, or None once Batch no longer has it."""
            try:
                return await self._get_job(name)
            except BatchJobMissing:
                return None

        # Review note: a failed read fails the pass, as a failed list did, because a
        # job left out of the views counts as missing in the reconcile. The client
        # retries ServiceUnavailable first. The reads share the default thread pool,
        # with no cap (Code rule 12). Only mark_batch_looks and tests call this.
        views = await asyncio.gather(*(read(name) for name in names))
        return {
            name: view
            for name, view in zip(names, views, strict=True)
            if view is not None
        }

    @staticmethod
    def batch_look(
        external_ref: str, views: Mapping[str, BatchJobView]
    ) -> BatchLook | None:
        """Why a running row's live Batch job needs a look no event brought: status
        events or a state its last evaluation did not see, or no job at all."""
        typed = _parse_handle(external_ref, "external_ref")
        name = _look_job_name(typed)
        if name is None:
            return None
        record = typed.live()
        view = views.get(name)
        if view is None:
            return BatchLook(True, record.created_at)
        if len(view.events) <= record.events_seen and view.state == record.state:
            return None
        return BatchLook(
            False,
            view.events[-1].time if view.events else view.create_time,
            view.state != record.state,
        )

    async def reconcile(
        self,
        active_job_ids: Iterable[UUID],
        known_job_ids: (
            Iterable[UUID] | Callable[[Collection[UUID]], Awaitable[Iterable[UUID]]]
        ),
        *,
        live_only: bool = False,
    ) -> ReconcileReport:
        """Provider sweep over managed Batch jobs, reservations and secrets; `live_only`
        filters jobs to `LIVE_STATES` and a callable `known_job_ids` resolves lazily."""
        clients = await self._c()
        active = {str(job_id) for job_id in active_job_ids}
        now = self._clock()
        retention = timedelta(seconds=self._settings.job_retention_seconds)
        report = ReconcileReport()
        # Batch's list grammar wants values quoted; `live_only` skips retained jobs.
        label_filter = f'labels.{MANAGED_LABEL}="true"'
        if live_only:
            states = " OR ".join(f'status.state="{s}"' for s in sorted(LIVE_STATES))
            label_filter = f"{label_filter} AND ({states})"
        jobs = await self._list_jobs(
            label_filter, regions=candidate_regions(self._settings)
        )
        known: set[str] = (
            set(active)
            if callable(known_job_ids)
            else ({str(job_id) for job_id in known_job_ids} | active)
        )
        checked: set[UUID] = set()

        async def resolve(raw_ids: Iterable[str]) -> None:
            """Lazily resolve any unchecked non-active ids into *known*."""
            if not callable(known_job_ids):
                return
            candidates = _unchecked_uuids(raw_ids, active, checked)
            if not candidates:
                return
            checked.update(candidates)
            known.update(str(job_id) for job_id in await known_job_ids(candidates))

        await resolve(view.labels.get(JOB_LABEL) or "" for view in jobs)
        for view in jobs:
            if live_only and view.state not in LIVE_STATES:
                continue
            job_id = view.labels.get(JOB_LABEL)
            if job_id not in known:
                report.foreign_jobs.append(view.name)
                continue
            if view.state in LIVE_STATES:
                if job_id not in active:
                    # Live on the estate, terminal here: the lease was lost.
                    await self._cancel_job(view.name)
                report.kept_jobs.append(view.name)
                continue
            ended = view.events[-1].time if view.events else view.create_time
            if job_id in active or (ended is not None and now - ended < retention):
                report.kept_jobs.append(view.name)
                continue
            await self._delete_job(view.name)
            report.deleted_jobs.append(view.name)
        if clients.reservations is not None:
            reservations = await self._list_reservations()
            await resolve(name[3:39] for name, _ in reservations)
            for name, zone in reservations:
                owner = name[3:39]  # ge-<uuid>-...
                if owner in active or owner not in known:
                    continue
                await self._release_reservation(name, zone=zone)
                report.released_reservations.append(name)
        secret_ids = await self._list_secret_ids("ge-job-")
        await resolve(
            job_id
            for secret_id in secret_ids
            if (job_id := _secret_job_id(secret_id)) is not None
        )
        for secret_id in secret_ids:
            job_id = _secret_job_id(secret_id)
            if job_id is None or job_id in active or job_id not in known:
                continue
            await self._delete_secret_id(secret_id)
            report.deleted_secrets.append(secret_id)
        return report


def _secret_job_id(secret_id: str) -> str | None:
    """Canonical job UUID for exact managed secret names `ge-job-<uuid>` or
    `ge-job-<uuid>-grader`; None for any other suffix or UUID formatting."""
    if not secret_id.startswith("ge-job-"):
        return None
    raw = secret_id.removeprefix("ge-job-").removesuffix("-grader")
    try:
        parsed = UUID(raw)
    except ValueError:
        return None
    return raw if str(parsed) == raw else None


def _unchecked_uuids(
    raw_ids: Iterable[str], active: set[str], checked: set[UUID]
) -> set[UUID]:
    """Parse valid non-active UUIDs from *raw_ids* not yet present in *checked*."""
    candidates: set[UUID] = set()
    for raw in raw_ids:
        if not raw or raw in active:
            continue
        try:
            parsed = UUID(raw)
        except ValueError:
            continue
        if parsed not in checked:
            candidates.add(parsed)
    return candidates


class BatchLook(NamedTuple):
    """Why a running row needs a look: its job is *missing* or changed at *changed_at*,
    *moved* when its state changed and not only its status events."""

    missing: bool
    changed_at: datetime | None
    moved: bool = False


#: Batch's placement error for a zone with no capacity for the machine type.
RESOURCE_EXHAUSTED_MARK = "RESOURCE_POOL_EXHAUSTED"
#: An event naming quota is Batch's own pre-check stalling, not a stockout (KTD10).
QUOTA_MARK = "quota"
#: Compute's refusal of a machine type the zone does not offer; an advance signal.
_NOT_OFFERED_MARKS = ("machineType", "machine type", "Machine type")
#: Insert failures that end the pass until the next poll: (mark, outcome). Every
#: observed QUOTA_EXCEEDED names CPUS_ALL_REGIONS, so no candidate move can help.
_INSERT_FAILURE_MARKS = (
    ("QUOTA_EXCEEDED", "quota_exceeded"),
    ("INTERNAL_ERROR", "transient"),
)
_WAIT_OUTCOMES = frozenset(outcome for _, outcome in _INSERT_FAILURE_MARKS)


@dataclass(frozen=True, slots=True)
class _Position:
    """One place in the declared order a phase can try; `zone` None is region-level."""

    candidate_index: int
    region: str
    subnetwork: str | None
    machine_type: str
    zone: str | None


def _from(
    positions: list[_Position], index: int, machine_type: str | None, zone: str | None
) -> list[_Position]:
    """Positions from the exact one named, else every position of that index on;
    a fresh phase with a recorded zone (the grader after its agent) leads there."""
    if machine_type is None:
        tail = [p for p in positions if p.candidate_index >= index]
        if zone is None:
            return tail
        lead = [p for p in tail if p.candidate_index == index and p.zone == zone]
        return lead + [p for p in tail if p not in lead]
    for i, position in enumerate(positions):
        if (position.candidate_index, position.machine_type, position.zone) == (
            index,
            machine_type,
            zone,
        ):
            return positions[i:]
    return [p for p in positions if p.candidate_index >= index]


def _reshaped(settled: SettledPlacement | None, position: _Position) -> bool:
    """A same-candidate decision whose shape moved off this position's (frJNI)."""
    return (
        settled is not None
        and settled.candidate_index == position.candidate_index
        and settled.machine_type not in (None, position.machine_type)
    )


def _from_settled(
    positions: list[_Position], settled: SettledPlacement
) -> list[_Position]:
    """The settled candidate's positions only, in its sized shape when one is named;
    anywhere else is reached by following a re-ranked decision (2026-09-28)."""
    return [
        p
        for p in positions
        if p.candidate_index == settled.candidate_index
        and settled.machine_type in (None, p.machine_type)
    ]


class _SizedSiblingObserver:
    """A resized run-group sibling's view of its group's observer: each shape the group
    settles on is fitted to the sibling's own type, as its fallbacks already are."""

    def __init__(self, inner: PlacementObserver, derived: str) -> None:
        """Wrap *inner* for a handle whose derived machine type is *derived*."""
        self._inner = inner
        self._derived = derived

    def _fitted(self, answer: SettledPlacement | None) -> SettledPlacement | None:
        """*answer* with its machine type fitted; an index-only one passes through."""
        settled = answer if isinstance(answer, SettledPlacement) else None
        if settled is None or settled.machine_type is None:
            return answer
        if gpu_of(settled.machine_type) != gpu_of(self._derived):
            # Another kind of shape (GPU and CPU) never fits: follow the candidate only.
            return settled._replace(machine_type=None)
        fitted = fit_to(settled.machine_type, self._derived)
        return settled._replace(machine_type=fitted or settled.machine_type)

    async def cancel_requested(self) -> bool:
        """The group's own answer."""
        return await self._inner.cancel_requested()

    async def group_cancelled_at(self) -> datetime | None:
        """Forward the group's ordinary cancel intent."""
        return await self._inner.group_cancelled_at()

    async def group_paused_at(self) -> datetime | None:
        """Read the group pause time from the wrapped observer."""
        return await self._inner.group_paused_at()

    async def attempt_started(
        self,
        candidate_index: int,
        region: str,
        zone: str | None,
        machine_type: str,
        attempt: int,
        *,
        phase: str,
    ) -> SettledPlacement | None:
        """The group's answer to this start, in this sibling's size."""
        return self._fitted(
            await self._inner.attempt_started(
                candidate_index, region, zone, machine_type, attempt, phase=phase
            )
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
        zone: str | None = None,
        machine_type: str | None = None,
    ) -> SettledPlacement | None:
        """The group's answer to this outcome, in this sibling's size."""
        return self._fitted(
            await self._inner.attempt_ended(
                candidate_index,
                attempt,
                outcome,
                reason_code,
                phase=phase,
                next_candidate_index=next_candidate_index,
                zone=zone,
                machine_type=machine_type,
            )
        )

    async def current_placement(self) -> SettledPlacement | None:
        """Where the group sits, in this sibling's size."""
        return self._fitted(await self._inner.current_placement())


async def _image_sizes(
    clients: GcpBatchClients, images: Mapping[str, str], *, require_reader: bool = False
) -> tuple[int, bool]:
    """Sum distinct compressed images and report whether each size was read."""
    read = True
    image_bytes = 0
    counter = getattr(clients.images, "compressed_bytes_for", None)
    if not counter:
        return 0, not images or not require_reader
    # Aliases share one remote image. Different images count shared layers separately.
    for reference in sorted(set(images.values())):
        try:
            size = await counter(reference)
        except Exception:  # noqa: BLE001 -- an unreadable size keeps the default disk
            logger.warning("image size of %s unreadable", reference)
            read = False
            continue
        # A registry that cannot say (a timeout, a non-200) leaves the disk a guess.
        read = read and size is not None
        image_bytes += size or 0
    return image_bytes, read


async def _read_task_files(
    storage: Any, digest: str, compose: bool, *, strict: bool
) -> dict[str, bytes]:
    """Read task.toml and optional Compose, propagating errors in strict mode."""
    if not compose:
        return await read_bundle_files(storage, digest, ["task.toml"])
    try:
        return await read_bundle_files(
            storage, digest, ["task.toml", ENVIRONMENT_COMPOSE]
        )
    except (FileNotFoundError, ValueError):
        if strict:
            raise
        logger.warning("task %s Compose unreadable; task.toml only", digest)
        return await read_bundle_files(storage, digest, ["task.toml"])


def _holds_less(machine_type: str, than: str) -> bool:
    """Whether *machine_type* has no more vCPUs or memory than *than*, less of one."""
    mine = (machine_vcpus(machine_type), type_memory_mib(machine_type))
    theirs = (machine_vcpus(than), type_memory_mib(than))
    return mine != theirs and mine[0] <= theirs[0] and mine[1] <= theirs[1]


def _lowered_limits_may_have_failed(
    usage: PhaseUsage | None, lowered: ContainerLimits | None
) -> bool:
    """Whether limits below the declaration may have changed a grade: a seen kill or
    verifier timeout, or no usage.json or OOM watch to rule one out."""
    if lowered is None or not (lowered.cpus or lowered.memory_mib):
        return False
    if usage is None or not usage.oom_watched:
        return True
    return usage.oom_kills > 0 or usage.verifier_timeouts > 0


def _no_agent_output(usage: PhaseUsage | None) -> bool:
    """Whether every trial the agent phase ran recorded no agent output; no usage.json,
    a VM without the count, or no trials keeps today's grader hand-off."""
    # Review finding shown invalid: no trial drops out for lack of a result.json,
    # since this runs only after Harbor's phase SUCCEEDED and Harbor's Trial.run
    # writes result.json in a finally; ingest finds trials by result.json either way.
    if usage is None or not usage.trials:
        return False
    return usage.trials_without_agent_output == usage.trials


def _collection_lost_every_gradable_trial(usage: PhaseUsage | None) -> bool:
    """Whether a trial lost its artifact copy and every other one recorded no agent
    output, so a grader could score none; a packed job's partial loss is graded."""
    if usage is None or not usage.trials_with_failed_collection:
        return False
    lost = usage.trials_with_failed_collection + usage.trials_without_agent_output
    return lost == usage.trials


def _limits_env(typed: GcpBatchHandle) -> dict[str, str]:
    """The grader's lowered limits as the env its VM runner reads; none otherwise."""
    lowered = typed.grader_limits if typed.phase is BatchPhase.GRADER else None
    if lowered is None:
        return {}
    pairs = (
        (CONTAINER_CPUS_ENV, lowered.cpus),
        (CONTAINER_MEMORY_ENV, lowered.memory_mib),
    )
    return {name: str(value) for name, value in pairs if value}


def _chosen(typed: GcpBatchHandle) -> tuple[bool, bool]:
    """Whether the live phase's type was chosen for it, and whether it was derived;
    a grader with its own type is both."""
    own = typed.phase is BatchPhase.GRADER and typed.grader_machine_type is not None
    return typed.machine_type_requested or own, typed.machine_type_derived or own


def _cpu_machine_type(kwargs: dict[str, Any]) -> str | None:
    """The CPU machine type *kwargs* carry; a GPU shape is never a CPU phase's type."""
    raw = kwargs.get("machine_type")
    return str(raw) if raw and gpu_of(str(raw)) is None else None


def _job_named_machine_type(kwargs: dict[str, Any]) -> bool:
    """Whether the job itself named its machine type, not its run group's placement."""
    named = kwargs.get("machine_type")
    return bool(named) and named != kwargs.get("placement_machine_type")


def _with_derived(
    derived: _DerivedShape,
    machine_type: str,
    requested: bool,
    *,
    gpu: frozenset[str],
    boot_disk_gb: int,
) -> tuple[str, bool, bool, str | None, int]:
    """The handle's machine type, requested and derived flags, the grader's own type
    and the boot disk; a phase's GPU shape wins, a named type or disk is a floor."""
    is_derived, grader = False, None
    # A GPU shape keeps its own vCPUs: the run group's one GPU task (T4 or L4)
    # declares 2 CPUs, under every GPU shape's count (checked 2026-10-29).
    # Each CPU phase is sized as in a CPU job; all 21 GPU jobs to 2026-11-01
    # put the GPU on the agent alone, leaving a CPU grader.
    if derived.machine_type and "agent" not in gpu:
        machine_type, requested, is_derived = derived.machine_type, True, True
    if "grader" not in gpu and derived.grader_machine_type not in (
        None,
        machine_type,
    ):
        grader = derived.grader_machine_type
    return (
        machine_type,
        requested,
        is_derived,
        grader,
        derived.boot_disk_gb or boot_disk_gb,
    )


@dataclass(frozen=True)
class _SubmitShape:
    """What a new handle records about its VM, settled before any write."""

    machine_type: str
    machine_type_requested: bool
    machine_type_derived: bool
    grader_machine_type: str | None
    grader_limits: ContainerLimits | None
    boot_image: str
    boot_disk_gb: int
    provisioning_model: str
    gpu_shapes: dict[str, list[str]]
    run_seconds: dict[str, int]
    #: The agent's need and this disk, which a run group's quota check prices.
    need: LaunchNeed
    #: Whether `need` read every task file and image size, so it can be kept.
    need_read: bool = True


def _max_kernel_min(first: str | None, second: object) -> str | None:
    """Return the higher valid `MAJOR.MINOR` floor between *first* and *second*."""
    try:
        parsed = parse_host_kernel_min(second)
    except InvalidHostKernelMin as exc:
        raise GcpBatchRefused(str(exc)) from exc
    if parsed is None:
        return first
    if first is None or parse_kernel_version(parsed) > parse_kernel_version(first):
        return parsed
    return first


@dataclass(frozen=True)
class _DerivedShape:
    """What a job's tasks declare for the VM: type, disk and run limits."""

    machine_type: str | None = None
    #: The grader's type for its own need; None graded in place.
    grader_machine_type: str | None = None
    #: Container limits the grader's measured type sets below the declaration.
    grader_limits: ContainerLimits | None = None
    boot_disk_gb: int | None = None
    run_seconds: dict[str, int] = field(default_factory=dict)
    agent_need: LaunchNeed = LaunchNeed()
    #: False when a task file or image size went unread and its default was kept.
    read: bool = True
    host_kernel_min: str | None = None


def _gpu_types(shapes: list[str]) -> str:
    """`T4/L4` for a GPU phase's shapes; empty for a CPU phase."""
    found = (gpu_of(shape) for shape in shapes)
    return "/".join(dict.fromkeys(g.gpu_type for g in found if g is not None))


def _launch_record(
    typed: GcpBatchHandle, request: BatchJobRequest, attempt: int
) -> LaunchRecord:
    """The usage record for the Batch job *request* is about to create."""
    try:
        gpu = gpu_of(request.machine_type)
    except GpuUnavailable:
        gpu = None
    return LaunchRecord(
        job_id=typed.job_id,
        attempt_key=request.job_id,
        phase=typed.phase.value,
        attempt=attempt,
        machine_type=request.machine_type,
        region=request.region,
        provisioning_model=request.provisioning_model,
        boot_disk_gib=request.boot_disk_gb,
        gpu_type=gpu.gpu_type if gpu else None,
        gpu_count=gpu.gpus if gpu else 0,
        external_ip=request.external_ip,
    )


def _phase_starts(current: GcpBatchHandle) -> list[tuple[str, datetime]]:
    """Active running phases on *current*; idempotent repeats recover failed writes."""
    starts: list[tuple[str, datetime]] = []
    for record in (current.agent, current.grader):
        if (
            record is not None
            and record.job_name
            and record.running_at is not None
            and record.ended_at is None
            and record.state not in TERMINAL_STATES
        ):
            started = record.machine_started_at or record.running_at
            starts.append((record.job_name.rsplit("/", 1)[-1], started))
    return starts


def _phase_endings(
    prior: GcpBatchHandle | None, current: GcpBatchHandle, now: datetime
) -> list[PhaseEnding]:
    """Attempts this handle write finishes: a phase that just succeeded, or one replaced
    by a new Batch job; failures and cancels are closed at job terminal instead."""
    endings: list[PhaseEnding] = []
    for old, new in (
        (prior.agent if prior else None, current.agent),
        (prior.grader if prior else None, current.grader),
    ):
        if (
            old is not None
            and old.job_name
            and (new is None or new.job_name != old.job_name)
        ):
            endings.append(_ending(old, now, completed=False))
        if (
            new is not None
            and new.job_name
            and new.state == SUCCEEDED
            and not (
                old is not None
                and old.job_name == new.job_name
                and old.state == SUCCEEDED
            )
        ):
            endings.append(_ending(new, now, completed=True))
    return endings


def _ending(record: PhaseRecord, now: datetime, *, completed: bool) -> PhaseEnding:
    """A record's attempt key, times, and any prior exit-50001 Spot slices."""
    assert record.job_name is not None
    slices = [item.model_dump(mode="json") for item in record.preempted_slices]
    if (
        slices
        and record.machine_started_at is not None
        and record.preempted_slices[0].running_at is not None
    ):
        slices[0]["running_at"] = record.machine_started_at.isoformat()
    if slices:
        running_at = record.final_running_at
        if running_at is None and completed:
            running_at = record.preempted_slices[-1].ended_at or record.running_at
    else:
        running_at = record.machine_started_at or record.running_at
    return PhaseEnding(
        attempt_key=record.job_name.rsplit("/", 1)[-1],
        running_at=running_at,
        ended_at=record.ended_at or now,
        completed=completed,
        machine_type=record.machine_type,
        usage=record.usage.model_dump(mode="json") if record.usage else None,
        preempted_slices=slices,
    )


def _reservation_name(job_id: UUID, phase: BatchPhase, attempt: int) -> str:
    return f"{batch_job_id(job_id, phase, attempt)}-res"


async def _cancel_wanted(observer: PlacementObserver | None) -> bool:
    return observer is not None and await observer.cancel_requested()


def _phase_started(record: PhaseRecord) -> bool:
    """Treat a consumed reservation or a RUNNING observation as a start."""
    return (
        record.state == RUNNING
        or record.running_at is not None
        or record.reservation_state == "consumed"
    )


def _resume_placement_clock(
    started_at: datetime, parked_at: datetime, resumed_at: datetime
) -> datetime:
    """Credit only the part of a park during which this clock existed."""
    return started_at + max(timedelta(), resumed_at - max(started_at, parked_at))


async def _group_grader_cancel_at(
    typed: GcpBatchHandle, observer: PlacementObserver | None
) -> datetime | None:
    """Read ordinary group cancellation for a separate grader."""
    if typed.phase is BatchPhase.GRADER and observer is not None:
        return await observer.group_cancelled_at()
    return None


async def _group_pause_at(
    typed: GcpBatchHandle, observer: PlacementObserver | None
) -> datetime | None:
    """Read group pause intent through the agent phase's observer."""
    if typed.phase is BatchPhase.AGENT and observer is not None:
        return await observer.group_paused_at()
    return None


#: Outcome vocabulary: held, not_offered, stockout, cancelled, quota_recreate,
#: stalled (the next candidate), stalled_zone (same candidate), budget_expired.
async def _notify_started(
    observer: PlacementObserver | None,
    position: _Position,
    attempt: int,
    *,
    phase: str,
) -> SettledPlacement | None:
    if observer is None:
        return None
    answer = await observer.attempt_started(
        position.candidate_index,
        position.region,
        position.zone,
        position.machine_type,
        attempt,
        phase=phase,
    )
    return _settled_or_none(answer)


async def _current_placement(
    observer: PlacementObserver | None,
) -> SettledPlacement | None:
    if observer is None:
        return None
    return _settled_or_none(await observer.current_placement())


def _settled_or_none(answer: object) -> SettledPlacement | None:
    """A bare index is accepted; anything else than a placement is no answer."""
    if isinstance(answer, SettledPlacement):
        return answer
    if isinstance(answer, int) and not isinstance(answer, bool):
        return SettledPlacement(answer)
    return None


async def _notify_ended(
    observer: PlacementObserver | None,
    candidate_index: int,
    attempt: int,
    outcome: str,
    reason_code: str | None,
    *,
    phase: str,
    next_candidate_index: int | None = None,
    zone: str | None = None,
    machine_type: str | None = None,
) -> SettledPlacement | None:
    """The observer's answer: where a shared decision settled, if anywhere."""
    if observer is None:
        return None
    chosen = await observer.attempt_ended(
        candidate_index,
        attempt,
        outcome,
        reason_code,
        phase=phase,
        next_candidate_index=next_candidate_index,
        zone=zone,
        machine_type=machine_type,
    )
    return _settled_or_none(chosen)


def _network_path(name: str | None) -> str | None:
    """Inline instance policies need `global/networks/<name>`, not a bare name."""
    if not name or "/" in name:
        return name
    return f"global/networks/{name}"


_RECOVERABLE_ERRNOS = frozenset(
    {
        errno.EADDRNOTAVAIL,
        errno.ECONNABORTED,
        errno.ECONNRESET,
        errno.ENETDOWN,
        errno.ENETRESET,
        errno.ENETUNREACH,
    }
)
_RECOVERABLE_MESSAGES = (
    "can't assign requested address",
    "cannot assign requested address",
    "connection reset by peer",
    "connection closed",
    "socket closed",
    "channel closed",
)


def _network_transport_class(exc: BaseException) -> str | None:
    """The exception class name when `exc` (or a cause) is a dead-transport fault."""
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno in _RECOVERABLE_ERRNOS:
            return type(current).__name__
        message = str(current).lower()
        if any(mark in message for mark in _RECOVERABLE_MESSAGES):
            return type(current).__name__
        code = getattr(current, "code", None)
        if callable(code):
            try:
                status = code()
            except Exception:  # noqa: BLE001 -- classifier must not mask the fault
                status = None
            if getattr(status, "name", None) == "UNAVAILABLE":
                return type(current).__name__
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
        reason = getattr(current, "reason", None)
        if isinstance(reason, BaseException):
            pending.append(reason)
        nested = getattr(current, "exceptions", ())
        pending.extend(item for item in nested if isinstance(item, BaseException))
    return None


def _subnetwork_path(name: str | None, region: str) -> str | None:
    if not name or "/" in name:
        return name
    return f"regions/{region}/subnetworks/{name}"


def _parse_handle(raw: str, source: str) -> GcpBatchHandle:
    """Refuse a newer schema before validation; a malformed handle is never 'absent'."""
    try:
        data = json.loads(raw)
        version = data.get("schema_version", 1)
    except (ValueError, AttributeError):
        raise GcpBatchRefused(f"{source} is not a gcpbatch handle") from None
    reader = (
        TEAM_REGRADE_SCHEMA_VERSION
        if data.get("team_regrade_id") is not None
        else TEAM_HANDLE_SCHEMA_VERSION
        if data.get("team_execution") is not None
        else HANDLE_SCHEMA_VERSION
    )
    if isinstance(version, int) and version > reader:
        raise GcpBatchRefused(
            f"gcpbatch handle schema_version {version} is newer than this "
            f"worker's {reader}; upgrade the worker"
        )
    try:
        return GcpBatchHandle.model_validate_json(raw)
    except ValueError:
        raise GcpBatchRefused(f"{source} is not a readable gcpbatch handle") from None


def _look_job_name(typed: GcpBatchHandle) -> str | None:
    """The job a look reads: the live record's, or None before the phase has a job
    or once the handle has ended."""
    return None if typed.terminal_status is not None else typed.live().job_name


def _live_job_name(typed: GcpBatchHandle) -> str:
    name = typed.live().job_name
    if name is None:
        raise GcpBatchRefused(
            f"gcpbatch {typed.phase.value} phase of {typed.job_id} has no Batch job yet"
        )
    return name


def _idle_reservation(record: PhaseRecord) -> bool:
    """Return whether the phase holds a reservation and has yet to report running."""
    return (
        record.reservation is not None
        and record.reservation_state == "held"
        and record.running_at is None
    )


def _merge_view(record: PhaseRecord, view: BatchJobView) -> PhaseRecord:
    update: dict[str, Any] = {
        "state": view.state,
        "uid": view.uid or record.uid,
        "events_seen": len(view.events),
    }
    if record.created_at is None and view.create_time is not None:
        update["created_at"] = view.create_time
    for event in view.events:
        if "to SCHEDULED" in event.description and record.scheduled_at is None:
            update.setdefault("scheduled_at", event.time)
    running_at, ended_at = event_times(view)
    if running_at is not None and record.running_at is None:
        update["running_at"] = running_at
        # A reservation hold already marked capacity acquired earlier;
        # RUNNING is the only signal on-demand placement ever gets (183).
        if record.capacity_acquired_at is None:
            update["capacity_acquired_at"] = running_at
    if ended_at is not None and record.ended_at is None:
        update["ended_at"] = ended_at
    return record.model_copy(update=update)


def _with_record_for(
    typed: GcpBatchHandle, phase: BatchPhase, record: PhaseRecord
) -> GcpBatchHandle:
    if phase is BatchPhase.GRADER:
        return typed.model_copy(update={"grader": record})
    return typed.model_copy(update={"agent": record})


def _with_record(typed: GcpBatchHandle, record: PhaseRecord) -> GcpBatchHandle:
    if typed.phase is BatchPhase.GRADER:
        return typed.model_copy(update={"grader": record})
    return typed.model_copy(update={"agent": record})


__all__ = [
    "CAPACITY_UNAVAILABLE",
    "CAPACITY_UNAVAILABLE_QUOTA_PACED",
    "PLACEMENT_NO_CAPACITY",
    "JOB_LABEL",
    "MANAGED_LABEL",
    "BatchLook",
    "PHASE_LABEL",
    "SKIP_QUOTA_LABEL",
    "QUEUED",
    "RUNNING",
    "SCHEDULED",
    "GcpBatchClients",
    "GcpBatchRefused",
    "GcpBatchRunner",
    "ReconcileReport",
    "candidate_regions",
    "preflight_reasons",
]
