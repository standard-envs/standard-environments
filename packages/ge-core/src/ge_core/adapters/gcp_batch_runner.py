"""`JobRunner` for the GCP Batch lane (ticket 121).

State machine per GE job, all of it recoverable from `GcpBatchHandle`:

    submit  -> agent Batch job created (manifest staged, one secret minted)
    status  -> agent SUCCEEDED + done.json -> grader Batch job created
            -> grader SUCCEEDED + done.json -> both trees materialised -> terminal
    cancel  -> Batch cancel of the live phase; CANCELLED only when Batch says so

Batch job ids are deterministic (`ge-<job>-<phase>`), so a retried submit or
an adopted job can only ever find the job it already made. Secrets are
deleted at every terminal path; Batch jobs are kept for evidence until the
reconciler's retention window passes.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import shutil
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter

from ge_core.bundle import digest_from_bundle_path
from ge_core.config import GcpBatchSettings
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
)
from ge_core.gcp_batch.handle import (
    GcpBatchHandle,
    PhaseRecord,
    batch_job_id,
    secret_id_for,
)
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
    error_object,
    manifest_object,
)
from ge_core.gcp_batch.objects import NamedObjectMissing, NamedObjectStore
from ge_core.harbor.evidence import LOCAL_JOBS_SUBDIR, EvidenceCleanupResult
from ge_core.ports.model_gateway import ModelRoute
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus, RuntimeState
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

_MODEL_ROUTE = TypeAdapter(ModelRoute)
_HANDLE_FILE = "handle.json"
_PHASES_FILE = "batch-phases.json"
MANAGED_LABEL = "ge-managed"
JOB_LABEL = "ge-job-id"
PHASE_LABEL = "ge-phase"


class GcpBatchRefused(ValueError):
    """The job cannot be submitted to Batch; the message is the reason."""


@dataclass(frozen=True, slots=True)
class GcpBatchClients:
    batch: BatchClient
    secrets: SecretClient
    named: NamedObjectStore
    batch_cas: ObjectStorage
    reservations: ReservationClient | None = None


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
    elif settings.region and region != settings.region:
        reasons.append(
            f"region {region!r} is not the declared estate {settings.region!r}"
        )
    return reasons


#: Surfaced by the worker when a Batch job sits in QUEUED past its patience.
QUOTA_HINT = (
    "a fresh GCP project ships with 8-24 vCPUs of Compute quota and a free "
    "trial cannot raise it; a Batch job that stays QUEUED is waiting on quota"
)


class GcpBatchRunner:
    def __init__(
        self,
        work_dir: Path,
        *,
        settings: GcpBatchSettings,
        task_cas: CasLocation | None,
        clients: Callable[[], Awaitable[GcpBatchClients]],
        n_concurrent_trials: int | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._work_dir = Path(work_dir).resolve()
        self._work_dir.mkdir(parents=True, exist_ok=True)
        self._settings = settings
        self._task_cas = task_cas
        self._clients_factory = clients
        self._clients: GcpBatchClients | None = None
        self._clients_lock = asyncio.Lock()
        self._n_concurrent_trials = n_concurrent_trials
        self._clock = clock

    # -- plumbing --------------------------------------------------------

    async def _c(self) -> GcpBatchClients:
        if self._clients is None:
            async with self._clients_lock:
                if self._clients is None:
                    self._clients = await self._clients_factory()
        return self._clients

    async def ensure_ready(self) -> None:
        if self._settings.missing():
            return  # refused per job at submit, with the names spelled out
        await self._c()

    def job_dir(self, job_id: UUID) -> Path:
        return self._work_dir / str(job_id)

    def _handle_path(self, job_id: UUID) -> Path:
        return self.job_dir(job_id) / _HANDLE_FILE

    def _output_dir(self, job_id: UUID) -> Path:
        return self.job_dir(job_id) / "grader" / LOCAL_JOBS_SUBDIR / str(job_id)

    def _write_handle(self, handle: GcpBatchHandle) -> None:
        path = self._handle_path(handle.job_id)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(handle.model_dump_json(indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(path)

    def read_typed_handle(self, job_id: UUID) -> GcpBatchHandle | None:
        path = self._handle_path(job_id)
        if not path.is_file():
            return None
        try:
            return GcpBatchHandle.model_validate_json(path.read_text())
        except ValueError:
            logger.warning("unreadable gcpbatch handle for %s", job_id)
            return None

    def read_handle(self, job_id: UUID) -> RunHandle | None:
        typed = self.read_typed_handle(job_id)
        return None if typed is None else self._run_handle(typed, RunStatus.RUNNING)

    def _rehydrate(self, handle: RunHandle) -> GcpBatchHandle:
        typed = self.read_typed_handle(handle.job_id)
        if typed is not None:
            return typed
        if handle.external_ref:
            try:
                return GcpBatchHandle.model_validate_json(handle.external_ref)
            except ValueError as exc:
                raise GcpBatchRefused("external_ref is not a gcpbatch handle") from exc
        raise GcpBatchRefused(f"no gcpbatch handle for job {handle.job_id}")

    def _run_handle(
        self,
        typed: GcpBatchHandle,
        status: RunStatus,
        *,
        error: str | None = None,
        finished: bool = False,
    ) -> RunHandle:
        return RunHandle(
            job_id=typed.job_id,
            status=status,
            external_ref=typed.model_dump_json(),
            output_dir=self._output_dir(typed.job_id),
            started_at=typed.agent.created_at,
            finished_at=self._clock() if finished else None,
            error=error,
        )

    # -- submit ----------------------------------------------------------

    def _task_digests(self, config: dict[str, Any]) -> list[str]:
        digests: list[str] = []
        for task in config.get("tasks") or []:
            digest = digest_from_bundle_path(str(task.get("path", "")))
            if digest is None:
                raise GcpBatchRefused(
                    "every task must be a digest-materialised bundle; "
                    f"{task.get('path')!r} is not"
                )
            digests.append(digest)
        if not digests:
            raise GcpBatchRefused("job names no tasks")
        return digests

    def _agent_config(self, spec: JobSpec, digests: list[str]) -> dict[str, Any]:
        config = copy.deepcopy(spec.harbor_job_config)
        for task, digest in zip(config.get("tasks") or [], digests, strict=True):
            task["path"] = f"{TASK_PATH_SCHEME}{digest}"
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
        return config

    def _job_request(
        self,
        job_id: UUID,
        phase: BatchPhase,
        *,
        secret_version: str,
        machine_type: str,
        boot_image: str,
        provisioning_model: str,
        attempt: int = 0,
    ) -> BatchJobRequest:
        s = self._settings
        assert s.project and s.region and s.bucket and s.runner_image
        assert s.runner_service_account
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
        return BatchJobRequest(
            job_id=batch_job_id(job_id, phase, attempt),
            image=s.runner_image,
            args=args,
            secret_env={SECRET_ENV_NAME: secret_version},
            plain_env={"GE_RUNNER_IMAGE": s.runner_image},
            boot_image=boot_image,
            boot_disk_gb=s.boot_disk_gb,
            provisioning_model=provisioning_model,
            service_account=s.runner_service_account,
            machine_type=machine_type,
            max_run_seconds=s.max_run_seconds,
            labels={
                MANAGED_LABEL: "true",
                JOB_LABEL: str(job_id),
                PHASE_LABEL: phase.value,
            },
            network=_network_path(s.network),
            subnetwork=_subnetwork_path(s.subnetwork, s.region),
        )

    async def _create_phase(
        self,
        job_id: UUID,
        phase: BatchPhase,
        *,
        secret_version: str,
        machine_type: str,
        boot_image: str,
        provisioning_model: str,
        attempt: int = 0,
    ) -> PhaseRecord:
        clients = await self._c()
        reserved = await self._reserve(
            clients, job_id, phase, machine_type, provisioning_model, attempt
        )
        if reserved is not None:
            machine_type = reserved.machine_type
        request = self._job_request(
            job_id,
            phase,
            secret_version=secret_version,
            machine_type=machine_type,
            boot_image=boot_image,
            provisioning_model=provisioning_model,
            attempt=attempt,
        )
        if reserved is not None:
            request = replace(request, zone=reserved.zone)
        try:
            view = await clients.batch.create_job(request)
        except BatchJobExists as exc:
            view = await clients.batch.get_job(exc.name)
        record = PhaseRecord(
            job_name=view.name,
            uid=view.uid,
            created_at=view.create_time,
            machine_type=machine_type,
            reservation=reserved.name if reserved else None,
            zone=reserved.zone if reserved else None,
        )
        return _merge_view(record, view)

    async def _reserve(
        self,
        clients: GcpBatchClients,
        job_id: UUID,
        phase: BatchPhase,
        machine_type: str,
        provisioning_model: str,
        attempt: int,
    ) -> ReservationHold | None:
        """Capacity held for this phase, else None (queue unpinned)."""
        s = self._settings
        if not (s.reserve_first and clients.reservations and s.zones):
            return None
        if provisioning_model != "STANDARD":
            return None  # Spot VMs cannot consume on-demand reservations
        name = f"{batch_job_id(job_id, phase, attempt)}-res"
        existing = await clients.reservations.find(name)
        if existing is not None:
            return existing  # a crash between reserve and create left it for us
        for candidate in s.machine_type_candidates(machine_type):
            for zone in s.zones:
                hold = await clients.reservations.reserve(
                    name, zone=zone, machine_type=candidate
                )
                if hold is not None:
                    return hold
        logger.warning(
            "no capacity to reserve for %s %s in %s; queueing on Batch unpinned",
            job_id,
            phase.value,
            s.zones,
        )
        return None

    async def _release(
        self, typed: GcpBatchHandle, *phases: BatchPhase
    ) -> GcpBatchHandle:
        clients = await self._c()
        for phase in phases:
            record = typed.agent if phase is BatchPhase.AGENT else typed.grader
            if record is None or not record.reservation or not record.zone:
                continue
            if clients.reservations is not None:
                await clients.reservations.release(record.reservation, zone=record.zone)
            typed = _with_record_for(
                typed, phase, record.model_copy(update={"reservation": None})
            )
        return typed

    async def submit(self, spec: JobSpec) -> RunHandle:
        kwargs = dict(spec.environment_kwargs)
        reasons = preflight_reasons(
            self._settings, task_cas=self._task_cas, environment_kwargs=kwargs
        )
        if reasons:
            raise GcpBatchRefused("; ".join(reasons))
        assert self._task_cas is not None
        s = self._settings
        assert s.project and s.region and s.bucket
        existing = self.read_typed_handle(spec.job_id)
        if existing is not None:
            return self._run_handle(existing, RunStatus.RUNNING)

        digests = self._task_digests(spec.harbor_job_config)
        agent_config = self._agent_config(spec, digests)
        images = kwargs.get("images") or {}
        if not isinstance(images, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in images.items()
        ):
            raise GcpBatchRefused("sandbox kwargs images must map str -> str")
        route = (
            _MODEL_ROUTE.dump_python(spec.model_route, mode="json")
            if spec.model_route is not None
            else None
        )
        clients = await self._c()
        for phase, config in (
            (BatchPhase.AGENT, agent_config),
            (BatchPhase.GRADER, self._grader_config(agent_config)),
        ):
            manifest = PhaseManifest(
                job_id=spec.job_id,
                phase=phase,
                harbor_job_config=config,
                task_archive_digests=digests,
                task_cas=self._task_cas,
                extra_env=dict(spec.extra_env),
                images=dict(images),
                # The regrade runs Harbor's NopAgent; the admitted route is the
                # agent phase's to enforce and would refuse a config without it.
                model_route=route if phase is BatchPhase.AGENT else None,
                submitted_by=spec.submitted_by,
                n_concurrent_trials=self._n_concurrent_trials,
            )
            await clients.named.write(
                manifest_object(spec.job_id, phase), manifest.model_dump_json().encode()
            )

        payload = SecretPayload(
            credential=spec.credential,
            judge_credential=spec.judge_credential,
            litellm_key=spec.litellm_key,
            gateway_runtime=spec.gateway_runtime,
        )
        secret_id = secret_id_for(spec.job_id)
        assert s.runner_service_account
        version = await clients.secrets.create_secret(
            secret_id,
            payload.model_dump_json().encode(),
            accessor=s.runner_service_account,
            labels={MANAGED_LABEL: "true", JOB_LABEL: str(spec.job_id)},
        )
        machine_type = str(kwargs.get("machine_type") or s.machine_type)
        dataset = kwargs.get("dataset")
        boot_image = s.boot_image_for(str(dataset) if dataset else None)
        provisioning_model = str(
            kwargs.get("provisioning_model") or s.provisioning_model
        ).upper()
        agent = await self._create_phase(
            spec.job_id,
            BatchPhase.AGENT,
            secret_version=version,
            machine_type=machine_type,
            boot_image=boot_image,
            provisioning_model=provisioning_model,
        )
        typed = GcpBatchHandle(
            job_id=spec.job_id,
            project=s.project,
            region=s.region,
            bucket=s.bucket,
            machine_type=machine_type,
            boot_image=boot_image,
            provisioning_model=provisioning_model,
            phase=BatchPhase.AGENT,
            secret_id=secret_id,
            agent=agent,
        )
        self._write_handle(typed)
        self._write_phases(typed)
        # The live-preview watcher opens the output dir every poll; an empty
        # directory reads as "no trials yet" where a missing one raises.
        self._output_dir(spec.job_id).mkdir(parents=True, exist_ok=True)
        return self._run_handle(typed, RunStatus.RUNNING)

    # -- status ----------------------------------------------------------

    async def _done(self, typed: GcpBatchHandle, phase: BatchPhase) -> PhaseDone | None:
        clients = await self._c()
        try:
            raw = await clients.named.read(done_object(typed.job_id, phase))
        except NamedObjectMissing:
            return None
        return PhaseDone.model_validate_json(raw)

    async def _error_detail(self, typed: GcpBatchHandle) -> str | None:
        """The runner's own last words, when it managed to write them."""
        clients = await self._c()
        try:
            raw = await clients.named.read(error_object(typed.job_id, typed.phase))
        except NamedObjectMissing:
            return None
        return raw.decode(errors="replace")[-600:]

    async def _advance_to_grader(self, typed: GcpBatchHandle) -> GcpBatchHandle:
        clients = await self._c()
        manifest = PhaseManifest.model_validate_json(
            await clients.named.read(manifest_object(typed.job_id, BatchPhase.GRADER))
        )
        manifest = manifest.model_copy(
            update={"source_output_digest": typed.agent.output_digest}
        )
        await clients.named.write(
            manifest_object(typed.job_id, BatchPhase.GRADER),
            manifest.model_dump_json().encode(),
        )
        assert typed.secret_id is not None
        # The version name is stable for the secret's lifetime: re-resolve by
        # re-adding is unnecessary; the agent request carried it already.
        secret_version = await self._secret_version(typed)
        grader = await self._create_phase(
            typed.job_id,
            BatchPhase.GRADER,
            secret_version=secret_version,
            machine_type=self._machine_type_of(typed),
            boot_image=self._boot_image_of(typed),
            provisioning_model=self._provisioning_of(typed),
        )
        # Fallback state is per phase: the grader gets its own attempt.
        return typed.model_copy(
            update={
                "phase": BatchPhase.GRADER,
                "grader": grader,
                "placement_attempts": 0,
                "fallback_pending": False,
            }
        )

    async def _secret_version(self, typed: GcpBatchHandle) -> str:
        # Re-adding the same payload is refused by design: the payload is gone
        # from worker memory. Batch resolves `latest`, which is the version we
        # created at submit.
        return f"projects/{typed.project}/secrets/{typed.secret_id}/versions/latest"

    def _machine_type_of(self, typed: GcpBatchHandle) -> str:
        return typed.machine_type or self._settings.machine_type

    def _boot_image_of(self, typed: GcpBatchHandle) -> str:
        return typed.boot_image or self._settings.boot_image

    def _provisioning_of(self, typed: GcpBatchHandle) -> str:
        return typed.provisioning_model or self._settings.provisioning_model

    def _placement_stalled(self, typed: GcpBatchHandle, view: BatchJobView) -> bool:
        """Zone capacity exhausted (Batch says so) or SCHEDULED past the timeout."""
        s = self._settings
        record = typed.live()
        since = record.scheduled_at or record.created_at
        if not (
            s.fallback_machine_type
            and typed.placement_attempts == 0
            and not typed.fallback_pending
            and record.state == SCHEDULED
            and self._machine_type_of(typed) != s.fallback_machine_type
        ):
            return False
        if any(RESOURCE_EXHAUSTED_MARK in e.description for e in view.events):
            return True
        return (
            since is not None
            and (self._clock() - since).total_seconds() >= s.placement_timeout_seconds
        )

    async def _request_fallback(self, typed: GcpBatchHandle) -> GcpBatchHandle:
        """Step 1: ask Batch to cancel the stalled phase; durable intent first."""
        typed = typed.model_copy(update={"fallback_pending": True})
        self._write_handle(typed)
        clients = await self._c()
        await clients.batch.cancel_job(typed.live().job_name)
        logger.warning(
            "batch %s %s stalled on %s; cancelling for fallback %s",
            typed.job_id,
            typed.phase.value,
            self._machine_type_of(typed),
            self._settings.fallback_machine_type,
        )
        return typed

    async def _complete_fallback(self, typed: GcpBatchHandle) -> GcpBatchHandle:
        """Step 2: the stalled phase is CANCELLED; recreate on the fallback type."""
        fallback = self._settings.fallback_machine_type
        assert fallback
        typed = await self._release(typed, typed.phase)
        attempt = typed.placement_attempts + 1
        replacement = await self._create_phase(
            typed.job_id,
            typed.phase,
            secret_version=await self._secret_version(typed),
            machine_type=fallback,
            boot_image=self._boot_image_of(typed),
            provisioning_model=self._provisioning_of(typed),
            attempt=attempt,
        )
        typed = _with_record(typed, replacement)
        return typed.model_copy(
            update={
                "placement_attempts": attempt,
                "fallback_pending": False,
            }
        )

    async def _materialise(self, typed: GcpBatchHandle) -> GcpBatchHandle:
        clients = await self._c()
        phases = ((BatchPhase.AGENT, typed.agent), (BatchPhase.GRADER, typed.grader))
        for phase, record in phases:
            if record is None or record.output_digest is None:
                continue
            target = self.job_dir(typed.job_id) / phase.value
            marker = target / LOCAL_JOBS_SUBDIR / str(typed.job_id) / "result.json"
            if marker.is_file():
                continue
            if target.is_dir():
                if any(p.is_file() for p in target.rglob("*")):
                    raise RuntimeError(f"unexpected files under {target}")
                shutil.rmtree(target)  # the placeholder the watcher needed
            await clients.batch_cas.materialise_dir(record.output_digest, target)
        return typed.model_copy(update={"materialised": True})

    async def _delete_secret(self, typed: GcpBatchHandle) -> GcpBatchHandle:
        if typed.secret_deleted or typed.secret_id is None:
            return typed
        clients = await self._c()
        await clients.secrets.delete_secret(typed.secret_id)
        return typed.model_copy(update={"secret_deleted": True})

    def _write_phases(self, typed: GcpBatchHandle) -> None:
        """Cost-basis sidecar for 226: per-phase Batch timings and states."""
        payload = {
            "job_id": str(typed.job_id),
            "machine_type": typed.machine_type or self._settings.machine_type,
            "boot_image": self._boot_image_of(typed),
            "provisioning_model": self._provisioning_of(typed),
            "placement_attempts": typed.placement_attempts,
            "phases": {
                phase: record.model_dump(mode="json")
                for phase, record in (("agent", typed.agent), ("grader", typed.grader))
                if record is not None
            },
        }
        path = self.job_dir(typed.job_id) / _PHASES_FILE
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(json.dumps(payload, indent=2, sort_keys=True))

    async def _terminal(
        self, typed: GcpBatchHandle, status: RunStatus, error: str | None
    ) -> RunHandle:
        typed = await self._delete_secret(typed)
        typed = await self._release(typed, BatchPhase.AGENT, BatchPhase.GRADER)
        try:
            typed = await self._materialise(typed)
        except Exception as exc:  # noqa: BLE001 -- report, keep the terminal state
            logger.exception("materialising batch output for %s failed", typed.job_id)
            error = f"{error + '; ' if error else ''}output not materialised: {exc}"
        self._write_handle(typed)
        self._write_phases(typed)
        return self._run_handle(typed, status, error=error, finished=True)

    async def status(self, handle: RunHandle) -> RunHandle:
        typed = self._rehydrate(handle)
        clients = await self._c()
        record = typed.live()
        try:
            view = await clients.batch.get_job(record.job_name)
        except BatchJobMissing:
            return await self._terminal(
                typed, RunStatus.FAILED, f"batch job {record.job_name} no longer exists"
            )
        record = _merge_view(record, view)
        typed = _with_record(typed, record)

        if view.state in LIVE_STATES:
            if self._placement_stalled(typed, view):
                typed = await self._request_fallback(typed)
            elif typed.fallback_pending and view.state != CANCELLATION_IN_PROGRESS:
                # Intent is durable; a cancel that never reached Batch is retried.
                await clients.batch.cancel_job(record.job_name)
            self._write_handle(typed)
            return self._run_handle(typed, RunStatus.RUNNING)
        if (
            view.state == CANCELLED
            and typed.fallback_pending
            and not typed.cancel_requested
        ):
            typed = await self._complete_fallback(typed)
            self._write_handle(typed)
            self._write_phases(typed)
            return self._run_handle(typed, RunStatus.RUNNING)
        if view.state == CANCELLED:
            return await self._terminal(typed, RunStatus.CANCELLED, None)
        if view.state == FAILED:
            detail = await self._error_detail(typed) or view.last_description()
            return await self._terminal(
                typed,
                RunStatus.CANCELLED if typed.cancel_requested else RunStatus.FAILED,
                f"batch {typed.phase.value} job failed: {detail}",
            )
        if view.state != SUCCEEDED:
            return await self._terminal(
                typed, RunStatus.FAILED, f"batch job in unexpected state {view.state}"
            )

        done = await self._done(typed, typed.phase)
        if done is None:
            return await self._terminal(
                typed,
                RunStatus.FAILED,
                f"batch {typed.phase.value} job succeeded but wrote no done.json",
            )
        record = record.model_copy(
            update={
                "output_digest": done.output_digest,
                "harbor_status": done.status.value,
                "harbor_exit_code": done.harbor_exit_code,
                "error": done.error,
                "image_digests": dict(done.image_digests),
            }
        )
        typed = _with_record(typed, record)
        if done.status is not RunStatus.SUCCEEDED:
            return await self._terminal(
                typed,
                done.status,
                done.error or f"harbor {typed.phase.value} phase {done.status.value}",
            )
        if typed.phase is BatchPhase.AGENT:
            typed = await self._release(typed, BatchPhase.AGENT)
            typed = await self._advance_to_grader(typed)
            self._write_handle(typed)
            self._write_phases(typed)
            return self._run_handle(typed, RunStatus.RUNNING)
        return await self._terminal(typed, RunStatus.SUCCEEDED, None)

    async def runtime_state(self, job_id: UUID) -> RuntimeState:
        typed = self.read_typed_handle(job_id)
        if typed is None:
            return RuntimeState.INACTIVE
        clients = await self._c()
        try:
            view = await clients.batch.get_job(typed.live().job_name)
        except BatchJobMissing:
            return RuntimeState.INACTIVE
        except Exception:  # noqa: BLE001 -- unprovable is not inactive
            logger.warning("batch status probe failed for %s", job_id)
            return RuntimeState.UNKNOWN
        if view.state in LIVE_STATES:
            return RuntimeState.ACTIVE
        return RuntimeState.INACTIVE

    # -- cancel ----------------------------------------------------------

    async def cancel(self, handle: RunHandle) -> RunHandle:
        typed = self._rehydrate(handle)
        typed = typed.model_copy(update={"cancel_requested": True})
        self._write_handle(typed)
        clients = await self._c()
        record = typed.live()
        try:
            view = await clients.batch.get_job(record.job_name)
        except BatchJobMissing:
            return await self._terminal(typed, RunStatus.CANCELLED, None)
        if view.state in TERMINAL_STATES:
            return await self.status(handle)
        if view.state != CANCELLATION_IN_PROGRESS:
            await clients.batch.cancel_job(record.job_name)
            view = await clients.batch.get_job(record.job_name)
        typed = _with_record(typed, _merge_view(record, view))
        if view.state == CANCELLED:
            return await self._terminal(typed, RunStatus.CANCELLED, None)
        self._write_handle(typed)
        return self._run_handle(
            typed, RunStatus.RUNNING, error="batch cancellation in progress"
        )

    # -- collect / cleanup ----------------------------------------------

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        output_dir = handle.output_dir or self._output_dir(handle.job_id)
        result_path = Path(output_dir) / "result.json"
        if not result_path.exists():
            raise FileNotFoundError(
                f"no Harbor result at {result_path}; job may still be running"
            )
        return json.loads(result_path.read_text())

    def discard_secrets(self, job_id: UUID) -> EvidenceCleanupResult:
        """The only secret the lane holds is in Secret Manager; it is deleted
        on every terminal path, and here once more for the never-launched case."""
        typed = self.read_typed_handle(job_id)
        if typed is None or typed.secret_deleted or typed.secret_id is None:
            return EvidenceCleanupResult(complete=True, progressed=False)
        try:
            asyncio.run(self._delete_secret(typed))
        except RuntimeError:
            # Called from inside a running loop: defer to the async path.
            return EvidenceCleanupResult(complete=False, progressed=False)
        self._write_handle(typed.model_copy(update={"secret_deleted": True}))
        return EvidenceCleanupResult(complete=True, progressed=True)

    def provider_metadata(self, job_id: UUID) -> dict[str, Any] | None:
        """The `batch-phases.json` sidecar plus the bulk-output location."""
        typed = self.read_typed_handle(job_id)
        path = self.job_dir(job_id) / _PHASES_FILE
        if typed is None or not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        payload["provider"] = "gcpbatch"
        payload["artifact_ref"] = f"gs://{typed.bucket}/jobs/{job_id}/"
        payload["output_digests"] = {
            "agent": typed.agent.output_digest,
            "grader": typed.grader.output_digest if typed.grader else None,
        }
        return payload

    # -- reconcile -------------------------------------------------------

    async def reconcile(
        self, active_job_ids: Iterable[UUID], known_job_ids: Iterable[UUID]
    ) -> ReconcileReport:
        """Provider-first sweep over the jobs this database knows.

        A managed job with no row here belongs to another deployment sharing
        the project; it is reported, never cancelled (two workers on two
        databases cancelled each other's runs on 2026-08-28).
        """
        clients = await self._c()
        active = {str(job_id) for job_id in active_job_ids}
        known = {str(job_id) for job_id in known_job_ids} | active
        now = self._clock()
        retention = timedelta(seconds=self._settings.job_retention_seconds)
        report = ReconcileReport()
        # Batch's list grammar wants the value quoted; `=true` is rejected.
        jobs = await clients.batch.list_jobs(f'labels.{MANAGED_LABEL}="true"')
        for view in jobs:
            job_id = view.labels.get(JOB_LABEL)
            if job_id not in known:
                report.foreign_jobs.append(view.name)
                continue
            if view.state in LIVE_STATES:
                if job_id not in active:
                    # Live on the estate, terminal here: the lease was lost.
                    await clients.batch.cancel_job(view.name)
                report.kept_jobs.append(view.name)
                continue
            ended = view.events[-1].time if view.events else view.create_time
            if job_id in active or (ended is not None and now - ended < retention):
                report.kept_jobs.append(view.name)
                continue
            await clients.batch.delete_job(view.name)
            report.deleted_jobs.append(view.name)
        if clients.reservations is not None:
            for name, zone in await clients.reservations.list_reservations("ge-"):
                owner = name[3:39]  # ge-<uuid>-...
                if owner in active or owner not in known:
                    continue
                await clients.reservations.release(name, zone=zone)
                report.released_reservations.append(name)
        for secret_id in await clients.secrets.list_secret_ids("ge-job-"):
            job_id = secret_id.removeprefix("ge-job-")
            if job_id in active or job_id not in known:
                continue
            await clients.secrets.delete_secret(secret_id)
            report.deleted_secrets.append(secret_id)
        return report


#: Batch's placement error for a zone with no capacity for the machine type.
RESOURCE_EXHAUSTED_MARK = "RESOURCE_POOL_EXHAUSTED"


def _network_path(name: str | None) -> str | None:
    """Inline instance policies need `global/networks/<name>`, not a bare name."""
    if not name or "/" in name:
        return name
    return f"global/networks/{name}"


def _subnetwork_path(name: str | None, region: str) -> str | None:
    if not name or "/" in name:
        return name
    return f"regions/{region}/subnetworks/{name}"


def _merge_view(record: PhaseRecord, view: BatchJobView) -> PhaseRecord:
    update: dict[str, Any] = {"state": view.state, "uid": view.uid or record.uid}
    if record.created_at is None and view.create_time is not None:
        update["created_at"] = view.create_time
    for event in view.events:
        text = event.description
        if "to SCHEDULED" in text and record.scheduled_at is None:
            update.setdefault("scheduled_at", event.time)
        elif "to RUNNING" in text and record.running_at is None:
            update.setdefault("running_at", event.time)
        elif record.ended_at is None and any(
            f"to {s}" in text for s in TERMINAL_STATES
        ):
            update.setdefault("ended_at", event.time)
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
    "JOB_LABEL",
    "MANAGED_LABEL",
    "PHASE_LABEL",
    "QUEUED",
    "RUNNING",
    "SCHEDULED",
    "GcpBatchClients",
    "GcpBatchRefused",
    "GcpBatchRunner",
    "ReconcileReport",
    "preflight_reasons",
]
