"""Durable local creator and credential-free validator processes."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict

from ge_core.config import Settings, StorageBackend
from ge_core.harbor.evidence import EvidenceCleanupResult
from ge_core.harbor_runtime import (
    abandon_launch_intent,
    runtime_state,
    signal_runtime,
    write_launch_intent,
    write_recovery_handle,
)
from ge_core.plugins.skill2env.contracts import (
    MAX_AUTH_BYTES,
    GenerationInput,
    GenerationResult,
)
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus, RuntimeState

# Retain fallback tasks until they reap their child, across runner reconstruction.
_REAPERS: set[asyncio.Task[None]] = set()


async def _reap_process(process: subprocess.Popen[bytes]) -> None:
    """Reap the child without allocating another waiter thread."""
    while process.poll() is None:
        await asyncio.sleep(0.2)


async def _probe(path: Path) -> RuntimeState:
    """Probe one runtime identity on a worker thread: on Linux it walks `/proc`."""
    return await asyncio.to_thread(runtime_state, path)


class LocalConversionState(BaseModel):
    """Record local phase progress without retaining credential values."""

    model_config = ConfigDict(extra="forbid")
    job_id: UUID
    run_id: UUID
    phase: Literal["generation", "validation"] = "generation"
    status: RunStatus = RunStatus.RUNNING
    created_at: datetime
    error: str | None = None
    cleanup_status: RunStatus | None = None


@contextmanager
def job_lock(root: Path) -> Iterator[None]:
    """Serialize local cancellation and journal transitions with admission."""
    lock = os.open(root / ".submit.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock)


def write_private(path: Path, payload: str) -> None:
    """Atomically publish owner-only control files outside every untrusted mount."""
    staged = path.with_name(f".{path.name}.{uuid4()}.tmp")
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, path)
        directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        staged.unlink(missing_ok=True)


def save_state(root: Path, state: LocalConversionState) -> RunHandle:
    """Persist a job-bound phase snapshot using the existing recovery channel."""
    terminal = state.status in (
        RunStatus.SUCCEEDED,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
    )
    handle = RunHandle(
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
    write_recovery_handle(root / "handle.json", handle)
    return handle


class Skill2EnvLocalRunner:
    """Detach a nonce-fenced local supervisor from API and worker lifetimes."""

    def __init__(self, settings: Settings) -> None:
        """Keep the selected local configuration and all durable files in GE data."""
        self.settings = settings
        self.root = (settings.runner_work_dir / "skill2env").absolute()

    async def ensure_ready(self) -> None:
        """Require local storage and configured isolation before using a login."""
        reasons = self.settings.skill2env.missing(
            egress_sidecar_image=self.settings.gcpbatch.egress_sidecar_image
        )
        if self.settings.skill2env.backend != "docker":
            reasons.append("explicit Docker conversion backend")
        if self.settings.environment_name != "local":
            reasons.append("local development environment")
        if self.settings.storage.backend is not StorageBackend.LOCAL:
            reasons.append("local task storage")
        if reasons:
            raise ValueError("Skill2Env unavailable: " + ", ".join(reasons))

    def _directory(self, job_id: UUID) -> Path:
        """Resolve only canonical job IDs beneath this runner's private directory."""
        return self.root / str(job_id)

    def read_handle(self, job_id: UUID) -> RunHandle | None:
        """Recover the exact persisted job after a worker restart."""
        path = self._directory(job_id) / "handle.json"
        if not path.exists():
            return None
        handle = RunHandle.model_validate_json(path.read_text())
        state = LocalConversionState.model_validate_json(handle.external_ref or "")
        if handle.job_id != job_id or state.job_id != job_id:
            raise ValueError("local conversion identity mismatch")
        return handle

    async def submit(self, spec: JobSpec) -> RunHandle:
        """Journal admission before spawning and adopt an existing launch."""
        await self.ensure_ready()
        request = GenerationInput.model_validate(spec.harbor_job_config["skill2env"])
        if (
            spec.environment != "docker"
            or request.job_id != spec.job_id
            or request.owner_id != spec.submitted_by
        ):
            raise ValueError("local conversion ownership or backend mismatch")
        root = self._directory(spec.job_id)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = os.open(root / ".submit.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            previous = self.read_handle(spec.job_id)
            if previous is not None:
                fcntl.flock(lock, fcntl.LOCK_UN)
                return await self.status(previous)
            if (
                spec.judge_credential
                or spec.gateway_runtime
                or spec.litellm_key
                or spec.extra_env
            ):
                raise ValueError(
                    "conversion accepts only its owner's native Codex login"
                )
            auth = (
                spec.credential.env.get("CODEX_AUTH_JSON") if spec.credential else None
            )
            if request.revalidate_task_id is None and not auth:
                raise ValueError("local conversion credential missing")
            credentials = root / "credential"
            shutil.rmtree(credentials, ignore_errors=True)
            try:
                if request.revalidate_task_id is None and auth:
                    if len(auth.encode()) > MAX_AUTH_BYTES:
                        raise ValueError("local conversion credential is too large")
                    json.loads(auth)
                    credentials.mkdir(mode=0o700)
                    write_private(credentials / "original.json", auth)
                    write_private(credentials / "auth.json", auth)
                write_private(root / "request.json", request.model_dump_json())
                write_private(
                    root / "policy.json",
                    json.dumps(
                        {
                            "storage_root": str(self.settings.storage_root.absolute()),
                            "settings": self.settings.skill2env.model_dump(mode="json"),
                            "egress_sidecar_image": (
                                self.settings.gcpbatch.egress_sidecar_image
                            ),
                        }
                    ),
                )
                state = LocalConversionState(
                    job_id=spec.job_id,
                    run_id=uuid4(),
                    phase="validation" if request.revalidate_task_id else "generation",
                    created_at=datetime.now(UTC),
                )
                handle = save_state(root, state)
                write_launch_intent(root / "runtime.json", str(state.run_id))
            except BaseException:
                (root / "handle.json").unlink(missing_ok=True)
                (root / "runtime.json").unlink(missing_ok=True)
                shutil.rmtree(credentials, ignore_errors=True)
                raise
            try:
                with (root / "runtime.log").open("ab") as log:
                    os.chmod(root / "runtime.log", 0o600)
                    process = subprocess.Popen(
                        [
                            sys.executable,
                            "-m",
                            "ge_core.harbor_runtime",
                            "--runtime-state",
                            str(root / "runtime.json"),
                            "--run-id",
                            str(state.run_id),
                            "--harbor-bin",
                            sys.executable,
                            "--",
                            "-m",
                            "ge_core.plugins.skill2env.local_runtime",
                            "--root",
                            str(root),
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=log,
                        start_new_session=True,
                        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                    )
            except BaseException:
                abandon_launch_intent(root / "runtime.json", str(state.run_id))
                shutil.rmtree(root / "credential", ignore_errors=True)
                state.status, state.error = RunStatus.FAILED, "local launch failed"
                save_state(root, state)
                raise
            try:
                threading.Thread(target=process.wait, daemon=True).start()
            except RuntimeError:
                task = asyncio.create_task(_reap_process(process))
                _REAPERS.add(task)
                task.add_done_callback(_REAPERS.discard)
            return handle
        finally:
            os.close(lock)

    async def runtime_state(
        self, job_id: UUID, external_ref: str | None = None
    ) -> RuntimeState:
        """Probe both supervisor and phase identities before permitting cleanup."""
        root = self._directory(job_id)
        states = [
            await _probe(root / name) for name in ("runtime.json", "phase-runtime.json")
        ]
        if RuntimeState.ACTIVE in states:
            return RuntimeState.ACTIVE
        return (
            RuntimeState.UNKNOWN
            if RuntimeState.UNKNOWN in states
            else RuntimeState.INACTIVE
        )

    async def status(self, handle: RunHandle) -> RunHandle:
        """Read terminal receipts or refuse to relaunch a possibly active phase."""
        current = self.read_handle(handle.job_id) or handle
        if current.status not in (RunStatus.PENDING, RunStatus.RUNNING):
            return current
        root = self._directory(handle.job_id)
        if (
            await _probe(root / "runtime.json") is RuntimeState.INACTIVE
            and await _probe(root / "phase-runtime.json") is RuntimeState.ACTIVE
        ):
            signal_runtime(root / "phase-runtime.json", signal.SIGTERM)
            for _ in range(25):
                if await _probe(root / "phase-runtime.json") is RuntimeState.INACTIVE:
                    break
                await asyncio.sleep(0.2)
            if await _probe(root / "phase-runtime.json") is RuntimeState.ACTIVE:
                signal_runtime(root / "phase-runtime.json", signal.SIGKILL)
        if await self.runtime_state(handle.job_id) is RuntimeState.INACTIVE:
            latest = self.read_handle(handle.job_id)
            if latest is not None and latest.status not in (
                RunStatus.PENDING,
                RunStatus.RUNNING,
            ):
                return latest
            from ge_core.plugins.skill2env.local_runtime import finalize_cleanup

            root = self._directory(handle.job_id)
            state = LocalConversionState.model_validate_json(
                (latest or current).external_ref or ""
            )
            if state.cleanup_status is None:
                state.status = (
                    RunStatus.CANCELLED
                    if (root / "cancel_requested").exists()
                    else RunStatus.FAILED
                )
                state.error = (
                    None
                    if state.status is RunStatus.CANCELLED
                    else "local runtime stopped without a completion receipt"
                )
            return await finalize_cleanup(root, state)
        return current

    async def cancel(self, handle: RunHandle) -> RunHandle:
        """Persist cancellation before signaling only the recorded phase identity."""
        current = await self.status(handle)
        if current.status not in (RunStatus.PENDING, RunStatus.RUNNING):
            return current
        root = self._directory(handle.job_id)
        with job_lock(root):
            current = self.read_handle(handle.job_id) or current
            if current.status not in (RunStatus.PENDING, RunStatus.RUNNING):
                return current
            write_private(root / "cancel_requested", "true")
        signal_runtime(root / "phase-runtime.json", signal.SIGTERM)
        return await self.status(current)

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        """Expose only a successful, exact-job validation result."""
        current = await self.status(handle)
        if current.status is not RunStatus.SUCCEEDED:
            return {}
        result = GenerationResult.model_validate_json(
            (self._directory(handle.job_id) / "result.json").read_text()
        )
        if result.job_id != handle.job_id:
            raise ValueError("local result identity mismatch")
        return result.model_dump(mode="json")

    async def read_auth_rotation(self, job_id: UUID) -> tuple[str, str] | None:
        """Return a changed login only after both local processes have stopped."""
        current = self.read_handle(job_id)
        if current is None or current.status in (RunStatus.RUNNING, RunStatus.PENDING):
            return None
        for _ in range(25):
            if await self.runtime_state(job_id) is RuntimeState.INACTIVE:
                break
            await asyncio.sleep(0.2)
        else:
            return None
        root = self._directory(job_id) / "credential"
        if (
            not (root / "original.json").exists()
            or not (root / "rotated.json").exists()
        ):
            return None
        return (root / "original.json").read_text(), (root / "rotated.json").read_text()

    async def release_auth_rotation(self, job_id: UUID) -> None:
        """Remove stopped-creator login channels after reconciliation or refusal."""
        if await self.runtime_state(job_id) is RuntimeState.INACTIVE:
            shutil.rmtree(self._directory(job_id) / "credential", ignore_errors=True)

    async def discard_secrets(self, job_id: UUID) -> EvidenceCleanupResult:
        """Remove private login state only after proving this job has stopped."""
        if await self.runtime_state(job_id) is not RuntimeState.INACTIVE:
            raise RuntimeError("Skill2Env runtime still active")
        path = self._directory(job_id) / "credential"
        existed = path.exists()
        if existed:
            await asyncio.to_thread(shutil.rmtree, path)
        return EvidenceCleanupResult(complete=True, progressed=existed)
