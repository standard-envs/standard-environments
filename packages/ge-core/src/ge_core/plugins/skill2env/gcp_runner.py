"""Durable, isolated two-VM Skill2Env conversion on the existing Batch estate."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from ge_core.adapters.gcp_batch_runner import (
    GcpBatchClients,
    ReconcileReport,
    _network_path,
    _subnetwork_path,
)
from ge_core.config import Settings, StorageBackend
from ge_core.gcp_batch.client import (
    TERMINAL_STATES,
    BatchJobExists,
    BatchJobMissing,
    BatchJobRequest,
)
from ge_core.gcp_batch.objects import NamedObjectMissing
from ge_core.plugins.skill2env.contracts import (
    MAX_VARIANTS,
    PROGRESS_STATUSES,
    GenerationInput,
    GenerationResult,
)
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus, RuntimeState
from ge_core.runner_code import RunnerCode
from ge_core.runner_contract import image_contract_digest, worker_runner_contract_digest

SECRET_ENV = "GE_SKILL2ENV_AUTH_JSON"
MAX_GCP_AUTH_BYTES = 64 * 1024
MAX_GCP_RESULT_BYTES = 64 * 1024


def object_name(job_id: UUID, phase: str, file: str) -> str:
    """Return the phase-scoped object path used by VM IAM restrictions."""
    # Conversion objects use the plugin prefix by the operator's storage contract.
    # Harbor run purge selects only harbor_run jobs; moving these paths would
    # not make conversion data eligible for deletion.
    return f"skill2env/{phase}/{job_id}/{file}"


@dataclass(slots=True)
class ConversionReconcileReport(ReconcileReport):
    """Report cross-database conversion secrets alongside foreign Batch jobs."""

    foreign_secrets: list[str] = field(default_factory=list)


class ConversionHandle(BaseModel):
    """Recoverable control state; credential material never enters this model."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    job_id: UUID
    phase: Literal["generation", "validation"] = "generation"
    status: RunStatus = RunStatus.PENDING
    created_at: datetime
    batch_name: str
    secret_id: str
    secret_version: str | None = None
    error: str | None = None
    cancel_requested: bool = False
    auth_reconciled: bool = False
    candidate_progress: list[dict[str, int | str]] = Field(
        default_factory=list, max_length=MAX_VARIANTS
    )


class Skill2EnvGcpRunner:
    """Use distinct Batch VMs, identities, and completion receipts for each phase."""

    def __init__(
        self,
        settings: Settings,
        clients: Callable[[], Awaitable[GcpBatchClients]],
        code: RunnerCode | None = None,
        *,
        admit_phase: Callable[[BatchJobRequest], Awaitable[None]] | None = None,
    ) -> None:
        """Reuse the estate's authenticated clients without exposing them to agents."""
        self.settings = settings
        self._clients = clients
        self._code = code or RunnerCode()
        self._admit_phase = admit_phase
        self._egress_sidecar_image: str | None = None

    async def ensure_ready(self) -> None:
        """Refuse unconfigured images or isolation before consuming capacity."""
        if self._admit_phase is None:
            raise ValueError("Skill2Env unavailable: shared Batch phase admission")
        reasons = self.settings.skill2env.missing() + self.settings.gcpbatch.missing()
        if self.settings.storage.backend is not StorageBackend.GCS:
            reasons.append("GCS task storage")
        if not self.settings.gcpbatch.egress_sidecar_image:
            reasons.append("trusted egress sidecar image")
        if not self.settings.gcpbatch.network or not self.settings.gcpbatch.subnetwork:
            reasons.append("private Batch network/subnetwork")
        if reasons:
            raise ValueError("Skill2Env unavailable: " + ", ".join(reasons))
        c = await self._clients()
        if c.images is None:
            raise ValueError("Skill2Env image inspection unavailable")
        # The production resolver refuses non-Artifact Registry hosts before writes;
        # public-image tests inject a resolver that supports those hosts.
        sidecar = self.settings.gcpbatch.egress_sidecar_image
        assert sidecar is not None
        if "@sha256:" in sidecar:
            await c.images.confirm(sidecar)
        else:
            sidecar = await c.images.digest_for(sidecar)
        if re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", sidecar) is None:
            raise ValueError("Skill2Env egress sidecar requires an immutable digest")
        sidecar_host = sidecar.split("/", 1)[0]
        if sidecar_host.endswith("-docker.pkg.dev") and (
            self.settings.gcpbatch.registry_host != sidecar_host
        ):
            raise ValueError("Skill2Env sidecar requires a matching registry host")
        codex = self.settings.skill2env.codex_image
        assert codex is not None
        codex_host = codex.split("/", 1)[0]
        if codex_host.endswith("-docker.pkg.dev") and (
            self.settings.gcpbatch.registry_host != codex_host
        ):
            raise ValueError("Skill2Env Codex image requires a matching registry host")
        self._egress_sidecar_image = sidecar
        # Trusted operator images may intentionally use another Codex release;
        # the upstream version pin applies to the default generated child image.
        for image in {
            self.settings.skill2env.generator_image,
            self.settings.skill2env.validation_image,
        }:
            assert image is not None
            entrypoint = await c.images.entrypoint_for(image)
            if entrypoint != [
                "python",
                "/opt/ge/runner_bootstrap.py",
                "ge_core.plugins.skill2env.runtime",
            ]:
                raise ValueError("Skill2Env image has the wrong runner entrypoint")
            expected = worker_runner_contract_digest()
            if (
                expected is None
                or image_contract_digest(await c.images.labels_for(image)) != expected
            ):
                raise ValueError("Skill2Env image toolchain differs from this worker")

    def _batch_name(self, job_id: UUID, phase: str) -> str:
        """Use deterministic names to adopt an uncertain create after worker failure."""
        s = self.settings.gcpbatch
        return (
            f"projects/{s.project}/locations/{s.region}/jobs/"
            f"ge-s2e-{job_id.hex}-{phase}"
        )

    def _phase_name(self, state: ConversionHandle, phase: str) -> str:
        """Keep phase probes at the persisted provider location."""
        return (
            state.batch_name.rsplit("/jobs/", 1)[0]
            + "/jobs/ge-s2e-"
            + state.job_id.hex
            + "-"
            + phase
        )

    async def _save(self, state: ConversionHandle) -> RunHandle:
        """Journal every phase transition remotely before its external side effect."""
        c = await self._clients()
        if state.cancel_requested:
            await c.named.write(
                object_name(state.job_id, "control", "cancel-requested.json"), b"{}"
            )
        await self._apply_auth_completion(state)
        await c.named.write(
            object_name(state.job_id, "control", "handle.json"),
            state.model_dump_json().encode(),
        )
        return self._handle(state)

    async def _apply_auth_completion(self, state: ConversionHandle) -> None:
        """Preserve cancellation and login deletion across stale writes."""
        c = await self._clients()
        if await c.named.exists(
            object_name(state.job_id, "control", "cancel-requested.json")
        ):
            state.cancel_requested = True
            try:
                raw = await c.named.read(
                    object_name(state.job_id, "control", "handle.json")
                )
            except NamedObjectMissing:
                pass
            else:
                current = ConversionHandle.model_validate_json(raw)
                if current.cancel_requested and current.status in (
                    RunStatus.CANCELLED,
                    RunStatus.FAILED,
                ):
                    state.status, state.error = current.status, current.error
        if await c.named.exists(
            object_name(state.job_id, "control", "auth-deleted.json")
        ):
            state.auth_reconciled = True
            state.secret_version = None

    def _handle(self, state: ConversionHandle) -> RunHandle:
        """Translate control state into the worker's existing runner port."""
        terminal = state.status in (
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        )
        return RunHandle(
            job_id=state.job_id,
            external_ref=state.model_dump_json(),
            status=state.status,
            started_at=state.created_at,
            finished_at=datetime.now(UTC) if terminal else None,
            error=state.error,
            failure_stage=state.phase if state.status is RunStatus.FAILED else None,
            failure_reason="skill2env_runtime_failure"
            if state.status is RunStatus.FAILED
            else None,
            failure_retryable=False if state.status is RunStatus.FAILED else None,
        )

    async def read_handle(self, job_id: UUID) -> RunHandle | None:
        """Recover a phase whose create or worker acknowledgment was interrupted."""
        c = await self._clients()
        name = object_name(job_id, "control", "handle.json")
        try:
            raw = await c.named.read(name)
        except NamedObjectMissing:
            return None
        state = ConversionHandle.model_validate_json(raw)
        await self._apply_auth_completion(state)
        return self._handle(state)

    async def _state(self, handle: RunHandle) -> ConversionHandle:
        """Prefer the durable journal over a workflow's older phase snapshot."""
        recovered = await self.read_handle(handle.job_id)
        raw = recovered.external_ref if recovered else handle.external_ref
        if not raw:
            raise ValueError("Skill2Env handle missing")
        state = ConversionHandle.model_validate_json(raw)
        if state.job_id != handle.job_id:
            raise ValueError("Skill2Env handle identity mismatch")
        return state

    async def submit(self, spec: JobSpec) -> RunHandle:
        """Stage a frozen request and its owner credential before generation."""
        request = GenerationInput.model_validate(spec.harbor_job_config["skill2env"])
        if request.job_id != spec.job_id or request.owner_id != spec.submitted_by:
            raise ValueError("Skill2Env request ownership mismatch")
        auth = spec.credential.env.get("CODEX_AUTH_JSON") if spec.credential else None
        if request.revalidate_task_id is None:
            if not auth or spec.judge_credential or spec.gateway_runtime:
                raise ValueError(
                    "Skill2Env requires only its owner's saved Codex credential"
                )
            if len(auth.encode()) > MAX_GCP_AUTH_BYTES:
                raise ValueError(
                    "Skill2Env credential exceeds the 64 KiB provider limit"
                )
            json.loads(auth)
        await self.ensure_ready()
        previous = await self.read_handle(spec.job_id)
        if previous:
            state = ConversionHandle.model_validate_json(previous.external_ref or "")
            if (
                state.phase == "generation"
                and state.secret_version is None
                and not state.auth_reconciled
            ):
                assert auth is not None
                await self._ensure_auth(state, auth)
                previous = await self._save(state)
            return await self.status(previous)
        if request.revalidate_task_id is not None:
            c = await self._clients()
            await c.named.write(
                object_name(spec.job_id, "control", "request.json"),
                request.model_dump_json().encode(),
            )
            state = ConversionHandle(
                job_id=spec.job_id,
                phase="validation",
                created_at=datetime.now(UTC),
                batch_name=self._batch_name(spec.job_id, "validation"),
                secret_id=f"ge-skill2env-{spec.job_id}",
            )
            await self._save(state)
            await self._launch(state)
            state.status = RunStatus.RUNNING
            return await self._save(state)
        c = await self._clients()
        await c.named.write(
            object_name(spec.job_id, "control", "request.json"),
            request.model_dump_json().encode(),
        )
        state = ConversionHandle(
            job_id=spec.job_id,
            created_at=datetime.now(UTC),
            batch_name=self._batch_name(spec.job_id, "generation"),
            secret_id=f"ge-skill2env-{spec.job_id}",
        )
        await self._save(state)
        assert auth is not None
        await self._ensure_auth(state, auth)
        await self._save(state)
        await self._launch(state)
        state.status = RunStatus.RUNNING
        return await self._save(state)

    async def _ensure_auth(self, state: ConversionHandle, auth: str) -> None:
        """Create or adopt the login secret recorded in the durable intent."""
        current = await self._state(self._handle(state))
        if (
            current.auth_reconciled
            or current.cancel_requested
            or current.error
            or current.status in (RunStatus.FAILED, RunStatus.CANCELLED)
        ):
            raise ValueError("Skill2Env credential creation stopped")
        c = await self._clients()
        account = self.settings.skill2env.generation_service_account
        assert account is not None
        version = await c.secrets.ensure_secret(
            state.secret_id,
            auth.encode(),
            accessor=account,
            labels={"ge-skill2env-managed": "true", "ge-job-id": str(state.job_id)},
            allow_version_add=True,
        )
        current = await self._state(self._handle(state))
        if (
            current.auth_reconciled
            or current.error
            or current.status in (RunStatus.FAILED, RunStatus.CANCELLED)
        ):
            await c.secrets.delete_secret(state.secret_id)
            raise ValueError("Skill2Env credential creation stopped")
        state.secret_version = version

    async def _launch(self, state: ConversionHandle) -> None:
        """Create or adopt one fresh phase VM, with no credential in validation."""
        await self._apply_auth_completion(state)
        if state.cancel_requested:
            return
        remaining = self.settings.skill2env.max_run_seconds - int(
            (datetime.now(UTC) - state.created_at).total_seconds()
        )
        if remaining <= 0:
            raise ValueError("Skill2Env conversion deadline exceeded")
        if state.phase == "generation" and state.secret_version is None:
            raise ValueError("Skill2Env credential creation is incomplete")
        # Batch clients fix their project; current networks may name another region.
        # Rewriting the journal could hide a VM created by an earlier worker.
        if self._batch_name(state.job_id, state.phase) != state.batch_name:
            raise ValueError("Skill2Env launch location differs from persisted intent")
        await self.ensure_ready()
        c = await self._clients()
        s, g = self.settings.skill2env, self.settings.gcpbatch
        generation = state.phase == "generation"
        image = s.generator_image if generation else s.validation_image
        account = (
            s.generation_service_account if generation else s.validation_service_account
        )
        assert image and account and g.region and g.bucket
        assert c.tree_cas is not None, "no client for the shared CAS"
        environment = await self._code.env(
            c.tree_cas, f"gs://{self.settings.storage.bucket}"
        )
        environment.update(
            {
                "GE_SKILL2ENV_BUCKET": g.bucket,
                "GE_SKILL2ENV_PROJECT": str(g.project),
                "GE_SKILL2ENV_CAS_BUCKET": str(self.settings.storage.bucket),
                "GE_SKILL2ENV_CAS_PROJECT": str(self.settings.storage.project),
                "GE_SKILL2ENV_AUTH_VERSION": state.secret_version or "",
                "GE_SKILL2ENV_POLICY": json.dumps(
                    {
                        "allowed_hosts": s.generation_allowed_hosts,
                        "max_parallel_workers": s.max_parallel_workers,
                        "cpus": s.cpus,
                        "memory_mb": s.memory_mb,
                        "codex_image": s.codex_image,
                        "build_allowed_hosts": s.build_allowed_hosts,
                        "egress_sidecar_image": self._egress_sidecar_image,
                        "registry_host": g.registry_host,
                    }
                ),
            }
        )
        request = BatchJobRequest(
            job_id=state.batch_name.rsplit("/", 1)[-1],
            image=image,
            args=[
                "--job-id",
                str(state.job_id),
                "--phase",
                state.phase,
            ],
            secret_env={SECRET_ENV: state.secret_version}
            if generation and state.secret_version
            else {},
            plain_env=environment,
            boot_image=g.boot_image,
            boot_disk_gb=g.boot_disk_gb,
            provisioning_model="STANDARD",
            # The current exploratory deployment is single-owner; only the
            # trusted phase host receives this identity, not skill containers.
            service_account=account,
            machine_type=s.machine_type,
            max_run_seconds=remaining,
            labels={
                "ge-skill2env-managed": "true",
                "ge-job-id": str(state.job_id),
                "ge-phase": state.phase,
            },
            region=g.region,
            network=_network_path(g.network),
            subnetwork=_subnetwork_path(g.subnetwork, g.region),
        )
        assert self._admit_phase is not None
        await self._admit_phase(request)
        await self._apply_auth_completion(state)
        if state.cancel_requested:
            return
        if generation:
            current = await self._state(self._handle(state))
            if current.cancel_requested:
                return
            if current.auth_reconciled or current.secret_version is None:
                raise ValueError(
                    "Skill2Env generation credential was reconciled before launch"
                )
        if self._batch_name(state.job_id, state.phase) != state.batch_name:
            raise ValueError("Skill2Env launch location differs from persisted intent")
        created_name = state.batch_name
        try:
            created_name = (await c.batch.create_job(request)).name
        except BatchJobExists as exc:
            created_name = exc.name
            await c.batch.get_job(created_name)
        finally:
            await self._apply_auth_completion(state)
            if state.cancel_requested:
                with contextlib.suppress(BatchJobMissing):
                    await c.batch.cancel_job(created_name)

    async def read_auth_rotation(self, job_id: UUID) -> tuple[str, str] | None:
        """Read login versions only after the authoring VM stopped."""
        c = await self._clients()
        handle = await self.read_handle(job_id)
        if handle is None:
            return None
        state = ConversionHandle.model_validate_json(handle.external_ref or "")
        # Release journals reconciliation before deletion; retrying release
        # never requires reading an already deleted login.
        if state.secret_version is None or state.auth_reconciled:
            return None
        if not await self._generation_stopped(state):
            return None
        read = getattr(c.secrets, "read_secret_version", None)
        if read is None:
            raise RuntimeError("conversion credential reconciliation is unavailable")
        original = (await read(state.secret_version)).decode()
        latest_name = (
            state.secret_version.rsplit("/versions/", 1)[0] + "/versions/latest"
        )
        rotated = (await read(latest_name)).decode()
        return original, rotated

    async def release_auth_rotation(self, job_id: UUID) -> None:
        """Delete the login channel after stopped-creator reconciliation."""
        c = await self._clients()
        handle = await self.read_handle(job_id)
        if handle is None:
            return
        state = ConversionHandle.model_validate_json(handle.external_ref or "")
        if state.secret_version is None and await c.named.exists(
            object_name(job_id, "control", "auth-deleted.json")
        ):
            return
        if state.secret_version is None and not state.auth_reconciled:
            # A creator or receipt may have used a login whose version was lost.
            try:
                await c.batch.get_job(self._phase_name(state, "generation"))
            except BatchJobMissing:
                if await self._phase_done(job_id, "generation"):
                    return
            else:
                return
        if not await self._generation_stopped(state):
            return
        state.auth_reconciled = True
        await self._save(state)
        await c.secrets.delete_secret(state.secret_id)
        await c.named.write(object_name(job_id, "control", "auth-deleted.json"), b"{}")
        state.secret_version = None
        await self._save(state)

    async def _generation_stopped(self, state: ConversionHandle) -> bool:
        """Require terminal provider state or durable proof for an absent creator."""
        c = await self._clients()
        try:
            view = await c.batch.get_job(self._phase_name(state, "generation"))
        except BatchJobMissing:
            if (
                state.auth_reconciled
                or state.cancel_requested
                or state.error
                or state.status in (RunStatus.FAILED, RunStatus.CANCELLED)
            ):
                return True
            return await self._phase_done(state.job_id, "generation")
        return view.state in TERMINAL_STATES

    async def _phase_done(self, job_id: UUID, phase: str) -> bool:
        """Read completion only when its durable receipt binds this job and phase."""
        c = await self._clients()
        try:
            raw = await c.named.read_prefix(
                object_name(job_id, phase, "done.json"), 4097
            )
        except NamedObjectMissing:
            return False
        if len(raw) > 4096:
            raise ValueError("Skill2Env completion receipt is too large")
        done = json.loads(raw)
        if (
            not isinstance(done, dict)
            or done.get("job_id") != str(job_id)
            or done.get("phase") != phase
        ):
            raise ValueError("Skill2Env completion receipt identity mismatch")
        return True

    async def status(self, handle: RunHandle) -> RunHandle:
        """Advance only after successful VM termination and a phase-bound receipt."""
        state = await self._state(handle)
        if state.status in (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED):
            return self._handle(state)
        c = await self._clients()
        progress = []
        async for name in c.named.names(
            object_name(state.job_id, "generation", "progress/"), limit=MAX_VARIANTS
        ):
            event = json.loads(await c.named.read_prefix(name, 4096))
            if event.get("job_id") != str(state.job_id):
                raise ValueError("conversion progress identity mismatch")
            if (
                type(event.get("variant")) is int
                and event.get("status") in PROGRESS_STATUSES
            ):
                progress.append(
                    {"variant": event["variant"], "status": event["status"]}
                )
        state.candidate_progress = progress
        try:
            view = await c.batch.get_job(state.batch_name)
        except BatchJobMissing:
            view = None
        receipt = (
            await self._phase_done(state.job_id, state.phase)
            if not state.cancel_requested
            and (view is None or view.state == "SUCCEEDED")
            else False
        )
        if (
            not state.cancel_requested
            and (
                view is None
                or view.state not in TERMINAL_STATES
                or (state.phase == "generation" and view.state == "SUCCEEDED")
            )
            and (datetime.now(UTC) - state.created_at).total_seconds()
            >= self.settings.skill2env.max_run_seconds
        ):
            state.error = "Skill2Env conversion deadline exceeded"
            await self._save(state)
            return await self.cancel(handle)
        if state.phase == "generation" and (
            (view is None and (receipt or state.cancel_requested or state.error))
            or (view is not None and view.state in TERMINAL_STATES)
        ):
            if view is not None and view.state == "FAILED":
                state.error = "Skill2Env phase VM failed"
            if view is not None and view.state == "CANCELLED":
                state.cancel_requested = True
            if state.secret_version is None or state.auth_reconciled:
                await self._save(state)
                await self.release_auth_rotation(state.job_id)
                state = await self._state(self._handle(state))
            if not state.auth_reconciled or state.secret_version is not None:
                # Observations return progress; only transitions write the journal.
                state.status = RunStatus.RUNNING
                return self._handle(state)
        if view is None and (state.cancel_requested or state.error):
            state.status = RunStatus.FAILED if state.error else RunStatus.CANCELLED
            return await self._save(state)
        if view is None and not receipt:
            await self._launch(state)
            return self._handle(state)
        view_state = view.state if view else "SUCCEEDED"
        if view_state not in TERMINAL_STATES:
            if state.cancel_requested:
                await c.batch.cancel_job(state.batch_name)
            state.status = RunStatus.RUNNING
            return self._handle(state)
        if state.cancel_requested or view_state == "CANCELLED":
            state.status = RunStatus.FAILED if state.error else RunStatus.CANCELLED
        elif view_state != "SUCCEEDED":
            state.status, state.error = RunStatus.FAILED, "Skill2Env phase VM failed"
        else:
            if not receipt:
                state.status, state.error = (
                    RunStatus.FAILED,
                    "Skill2Env phase succeeded without its completion receipt",
                )
            else:
                if state.phase == "generation":
                    if not state.auth_reconciled or state.secret_version is not None:
                        return await self._save(state)
                    state.phase, state.batch_name = (
                        "validation",
                        self._batch_name(state.job_id, "validation"),
                    )
                    await self._save(state)
                    await self._launch(state)
                    return self._handle(state)
                state.status = RunStatus.SUCCEEDED
        return await self._save(state)

    async def cancel(self, handle: RunHandle) -> RunHandle:
        """Journal cancellation before sending it, and wait for proof the VM stopped."""
        state = await self._state(handle)
        state.cancel_requested = True
        await self._save(state)
        c = await self._clients()
        with contextlib.suppress(BatchJobMissing):
            await c.batch.cancel_job(state.batch_name)
        return await self.status(self._handle(state))

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        """Collect only the trusted credential-free validation result."""
        state = await self._state(handle)
        if state.status is not RunStatus.SUCCEEDED:
            return {}
        c = await self._clients()
        raw = await c.named.read_prefix(
            object_name(state.job_id, "validation", "result.json"),
            MAX_GCP_RESULT_BYTES + 1,
        )
        if len(raw) > MAX_GCP_RESULT_BYTES:
            raise ValueError("Skill2Env validation result is too large")
        result = GenerationResult.model_validate_json(raw)
        if result.job_id != handle.job_id:
            raise ValueError("Skill2Env result identity mismatch")
        return result.model_dump(mode="json")

    async def runtime_state(
        self, job_id: UUID, external_ref: str | None = None
    ) -> RuntimeState:
        """Probe every conversion VM before the worker retries or releases capacity."""
        c = await self._clients()
        handle = await self.read_handle(job_id)
        raw = handle.external_ref if handle else external_ref
        state = ConversionHandle.model_validate_json(raw) if raw else None
        if state is not None and state.job_id != job_id:
            raise ValueError("Skill2Env handle identity mismatch")
        for phase in ("generation", "validation"):
            name = (
                self._phase_name(state, phase)
                if state
                else self._batch_name(job_id, phase)
            )
            try:
                view = await c.batch.get_job(name)
            except BatchJobMissing:
                continue
            if view.state not in TERMINAL_STATES:
                return RuntimeState.ACTIVE
        return RuntimeState.INACTIVE

    async def reconcile(
        self, active_jobs: list[UUID], known_jobs: list[UUID]
    ) -> ConversionReconcileReport:
        """Clean orphan VMs and secrets while protecting live conversions."""
        c = await self._clients()
        active, known = set(active_jobs), set(known_jobs) | set(active_jobs)
        report = ConversionReconcileReport()
        region = self.settings.gcpbatch.region
        if region is None:
            return report
        views = await c.batch.list_jobs(
            'labels.ge-skill2env-managed="true"', regions=[region]
        )
        seen = {view.name for view in views}
        for job_id in sorted(known - active):
            handle = await self.read_handle(job_id)
            if handle is None:
                continue
            state = ConversionHandle.model_validate_json(handle.external_ref or "")
            if state.job_id != job_id:
                raise ValueError("Skill2Env handle identity mismatch")
            for phase in ("generation", "validation"):
                name = self._phase_name(state, phase)
                if name in seen:
                    continue
                try:
                    view = await c.batch.get_job(name)
                except BatchJobMissing:
                    continue
                seen.add(name)
                if (
                    view.labels.get("ge-job-id") != str(job_id)
                    or view.labels.get("ge-skill2env-managed") != "true"
                ):
                    report.foreign_jobs.append(view.name)
                    continue
                views.append(view)
        for view in views:
            raw_id = view.labels.get("ge-job-id")
            try:
                job_id = UUID(raw_id or "")
            except ValueError:
                report.foreign_jobs.append(view.name)
                continue
            if job_id not in known:
                report.foreign_jobs.append(view.name)
                continue
            if job_id in active:
                continue
            if view.state not in TERMINAL_STATES:
                await c.batch.cancel_job(view.name)
                continue
            ended = view.events[-1].time if view.events else view.create_time
            age = (datetime.now(UTC) - ended).total_seconds() if ended else 0
            if job_id in known and age < self.settings.gcpbatch.job_retention_seconds:
                continue
            handle = await self.read_handle(job_id)
            if handle:
                state = ConversionHandle.model_validate_json(handle.external_ref or "")
                if state.secret_version is not None and not state.auth_reconciled:
                    continue
            await c.batch.delete_job(view.name)
            report.deleted_jobs.append(view.name)
        for secret_id in await c.secrets.list_secret_ids("ge-skill2env-"):
            try:
                job_id = UUID(secret_id.removeprefix("ge-skill2env-"))
            except ValueError:
                report.foreign_secrets.append(secret_id)
                continue
            if job_id not in known:
                report.foreign_secrets.append(secret_id)
                continue
            if (
                job_id in active
                or await self.runtime_state(job_id) is not RuntimeState.INACTIVE
            ):
                continue
            handle = await self.read_handle(job_id)
            if handle:
                state = ConversionHandle.model_validate_json(handle.external_ref or "")
                if state.secret_version is not None and not state.auth_reconciled:
                    continue
            await c.secrets.delete_secret(secret_id)
            report.deleted_secrets.append(secret_id)
        return report

    async def discard_secrets(self, job_id: UUID) -> None:
        """Remove the conversion-only secret after liveness proves cleanup is safe."""
        if await self.runtime_state(job_id) is not RuntimeState.INACTIVE:
            raise RuntimeError("Skill2Env runtime still active")
        handle = await self.read_handle(job_id)
        if handle:
            state = ConversionHandle.model_validate_json(handle.external_ref or "")
            if state.secret_version is not None and not state.auth_reconciled:
                raise RuntimeError("Skill2Env login reconciliation is incomplete")
        c = await self._clients()
        await c.secrets.delete_secret(f"ge-skill2env-{job_id}")
