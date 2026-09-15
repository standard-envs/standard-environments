"""R11: provider absence, not swallowed stop or process exit, gates evidence."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import stat
import sys
import threading
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor.environments.docker.docker import (
    _sanitize_docker_compose_project_name as harbor_project_name,
)
from harbor.job import Job
from harbor.models.job.config import RetryConfig
from harbor.models.job.lock import TrialLock
from harbor.models.task.verifier_mode import VerifierEnvironmentMode
from harbor.models.trial.config import TrialConfig
from harbor.models.trial.result import TrialResult
from harbor.trial import single_step as harbor_single_step
from harbor.trial.hooks import TrialEvent, TrialHookEvent
from harbor.trial.queue import TrialQueue
from harbor.trial.trial import Trial as HarborTrial
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from sqlalchemy.ext.asyncio import async_sessionmaker

import ge_core.harbor_plugin_shim as shim
from ge_api.db.tables import Trial, TrialCriterionResult, TrialReward
from ge_api.services.results import ingest_job_result
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import Settings
from ge_core.harbor import evidence as harbor_evidence
from ge_core.harbor.provider_liveness import docker_client_environment
from ge_core.ports.runner import JobSpec, RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1/recovery"
FIXTURE_TRIAL = FIXTURE / "task-recovery__Lp7bgke"
AGENT_SESSION = "task-recovery__lp7bgke__env"
VERIFIER_SESSION = "task-recovery__lp7bgke__verifier__trial"
AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"
DOCKER_CLIENT_ENV = {
    "PATH": "/usr/bin:/bin",
    "DOCKER_HOST": "tcp://docker.example.test:2376",
    "DOCKER_CONTEXT": "review-context",
    "DOCKER_TLS": "1",
    "DOCKER_TLS_VERIFY": "1",
    "DOCKER_CERT_PATH": "/private/docker-certs",
    "DOCKER_CONFIG": "/private/docker-config",
    "DOCKER_DEFAULT_PLATFORM": "linux/amd64",
}
ProviderState = Literal["absent", "live", "unknown"]


class _HookJob:
    """Harbor's real registration methods around a minimal queue."""

    add_hook = Job.add_hook
    on_verification_started = Job.on_verification_started
    on_trial_cancelled = Job.on_trial_cancelled

    def __init__(self) -> None:
        retry = RetryConfig(max_retries=1)
        self.config = SimpleNamespace(retry=retry)
        self._trial_queue = TrialQueue(n_concurrent=1, retry_config=retry)

    @property
    def verification_callbacks(self) -> list[Any]:
        return self._trial_queue._hooks[TrialEvent.VERIFICATION_START]


class _ProviderOps(harbor_evidence._RealOps):  # noqa: SLF001 - private test seam
    """Private once-observed provider seam with real filesystem operations."""

    def __init__(self, states: dict[str, ProviderState]) -> None:
        super().__init__()
        self._states = states
        self.provider_probes: Counter[str] = Counter()
        self.artifact_reads = 0

    def provider_session_state(self, session_id: str) -> ProviderState:
        self.provider_probes[session_id] += 1
        return self._states.get(session_id, "unknown")

    def mkdir(self, path: str) -> None:
        os.mkdir(path, 0o700)
        os.chmod(path, 0o700)

    def rename(self, source: str, destination: str) -> None:
        os.rename(source, destination)

    def rmdir(self, path: str) -> None:
        os.rmdir(path)

    def stat(self, path: str):
        return os.stat(path, follow_symlinks=False)

    def write_status(self, directory: int, name: str, payload: bytes) -> None:
        descriptor = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        try:
            os.write(descriptor, payload)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def exists(self, path: Path) -> bool:
        return path.exists() or path.is_symlink()

    def read_bytes(self, path: Path) -> bytes:
        if path.name in {
            "reward.json",
            "reward-details.json",
            "reward-errors.json",
        }:
            self.artifact_reads += 1
        return path.read_bytes()

    def lstat(self, path: Path) -> os.stat_result:
        return path.lstat()


class _BlockingProviderOps(_ProviderOps):
    """Hold the first provider probe while recording independent loop progress."""

    def __init__(self, heartbeat_ticks: list[int]) -> None:
        super().__init__({AGENT_SESSION: "absent", VERIFIER_SESSION: "absent"})
        self._heartbeat_ticks = heartbeat_ticks
        self.entered = threading.Event()
        self.release = threading.Event()
        self.probe_thread_id: int | None = None
        self.heartbeat_ticks_during_probe: int | None = None
        self._blocked = False

    def provider_session_state(self, session_id: str) -> ProviderState:
        if not self._blocked:
            self._blocked = True
            self.probe_thread_id = threading.get_ident()
            before = self._heartbeat_ticks[0]
            self.entered.set()
            if not self.release.wait(timeout=2):
                raise AssertionError("blocking provider probe was never released")
            self.heartbeat_ticks_during_probe = self._heartbeat_ticks[0] - before
        return super().provider_session_state(session_id)


@contextmanager
def _live_writer(path: Path):
    """Hold a real writable descriptor until the protected operation finishes."""

    ready = threading.Event()
    release = threading.Event()

    def hold_open() -> None:
        with path.open("ab"):
            ready.set()
            release.wait(timeout=10)

    thread = threading.Thread(target=hold_open, daemon=True)
    thread.start()
    assert ready.wait(timeout=2), "live writer did not acquire the verifier file"
    try:
        yield
    finally:
        release.set()
        thread.join(timeout=2)
        assert not thread.is_alive()


def _private_plugin_state(path: Path) -> None:
    path.mkdir(mode=0o700)
    path.chmod(0o700)
    private_state = path / "hmac.key"
    private_state.write_bytes(bytes(range(32)))
    private_state.chmod(0o600)
    assert stat.S_IMODE(path.stat().st_mode) == 0o700


def _verification_event(harbor_output: Path) -> tuple[TrialHookEvent, Path]:
    config = TrialConfig.model_validate_json(
        (FIXTURE_TRIAL / "config.json").read_text()
    )
    config = config.model_copy(update={"trials_dir": harbor_output})
    lock = TrialLock.model_validate_json((FIXTURE_TRIAL / "lock.json").read_text())
    result = TrialResult.model_validate_json(
        (FIXTURE_TRIAL / "result.json").read_text()
    ).model_copy(update={"verifier": None, "verifier_result": None})
    verifier_dir = harbor_output / config.trial_name / "verifier"
    verifier_dir.mkdir(parents=True)
    (verifier_dir / "live-writer.json").write_bytes(b"{}\n")
    return (
        TrialHookEvent(
            event=TrialEvent.VERIFICATION_START,
            task_name=result.task_name,
            config=config,
            result=result,
            lock=lock,
        ),
        verifier_dir,
    )


def test_r11_docker_client_environment_is_minimal_and_shared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harbor and both liveness probes target one explicitly allowed Docker client."""

    for name, value in DOCKER_CLIENT_ENV.items():
        monkeypatch.setenv(name, value)
    for name in (
        "AWS_SECRET_ACCESS_KEY",
        "GITHUB_TOKEN",
        "HOME",
        "HTTPS_PROXY",
        "SSL_CERT_FILE",
        "DOCKER_API_VERSION",
        "DOCKER_BUILDKIT",
    ):
        monkeypatch.setenv(name, f"unrelated-{name.lower()}")

    runner_env = LocalHarborRunner(
        tmp_path / "runner", harbor_bin=sys.executable
    )._child_env(_spec_for_environment_test())
    calls: list[dict[str, object]] = []

    def docker_ps(_command: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append(kwargs)
        return SimpleNamespace(returncode=0, stdout=b"")

    monkeypatch.setattr(harbor_evidence.subprocess, "run", docker_ps)
    monkeypatch.setattr(shim.subprocess, "run", docker_ps)
    assert harbor_evidence._RealOps().provider_session_state(AGENT_SESSION) == "absent"  # noqa: SLF001
    assert shim._FilesystemOps().provider_session_state(AGENT_SESSION) == "absent"  # noqa: SLF001

    assert runner_env == DOCKER_CLIENT_ENV
    assert [call["env"] for call in calls] == [
        DOCKER_CLIENT_ENV,
        DOCKER_CLIENT_ENV,
    ]


def test_r11_docker_context_is_process_frozen_before_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Later environment drift must not move probes or newer runners."""

    initial = dict(DOCKER_CLIENT_ENV)
    for name, value in initial.items():
        monkeypatch.setenv(name, value)
    first_runner_env = LocalHarborRunner(
        tmp_path / "first-runner", harbor_bin=sys.executable
    )._child_env(_spec_for_environment_test())
    caller_copy = docker_client_environment()
    caller_copy["DOCKER_HOST"] = "caller-mutated-copy"

    for name in DOCKER_CLIENT_ENV:
        monkeypatch.setenv(name, f"mutated-{name.lower()}")
    calls: list[dict[str, object]] = []

    def docker_ps(_command: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append(kwargs)
        return SimpleNamespace(returncode=0, stdout=b"")

    monkeypatch.setattr(harbor_evidence.subprocess, "run", docker_ps)
    assert harbor_evidence._RealOps().provider_session_state(AGENT_SESSION) == "absent"  # noqa: SLF001
    second_runner_env = LocalHarborRunner(
        tmp_path / "second-runner", harbor_bin=sys.executable
    )._child_env(_spec_for_environment_test())

    assert {
        "first_runner": first_runner_env,
        "provider_probe": calls[0]["env"],
        "second_runner": second_runner_env,
    } == {
        "first_runner": initial,
        "provider_probe": initial,
        "second_runner": initial,
    }


def _spec_for_environment_test() -> JobSpec:
    return JobSpec(job_id=uuid4(), harbor_job_config={"agents": [{"name": "nop"}]})


async def _trace_harbor_single_step_verifier_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    observed: list[str] = []

    class RuntimeTrace:
        config = SimpleNamespace(verifier=SimpleNamespace(disable=False))
        task = SimpleNamespace(
            config=SimpleNamespace(verifier=SimpleNamespace(user="root"))
        )
        result = SimpleNamespace(verifier=None, verifier_result=None)
        paths = SimpleNamespace(artifacts_dir=Path("/runtime-trace/artifacts"))
        _verifier_timeout_sec = 30.0

        @staticmethod
        def _now() -> datetime:
            return datetime.now(UTC)

        @staticmethod
        async def _emit(_event: TrialEvent) -> None:
            return None

        @staticmethod
        async def _run_separate_verifier(**kwargs: object) -> object:
            observed.append(str(kwargs["key"]))
            return object()

        @staticmethod
        async def _run_shared_verifier(**_kwargs: object) -> object:
            raise AssertionError(
                "pinned single-step separate caller used shared verifier"
            )

    monkeypatch.setattr(
        harbor_single_step,
        "resolve_task_verifier_mode",
        lambda _config: VerifierEnvironmentMode.SEPARATE,
    )
    await harbor_single_step.SingleStepTrial._run_verifier(RuntimeTrace())  # type: ignore[arg-type]
    [session_kind] = observed
    return session_kind


@pytest.mark.parametrize(
    "trial_name",
    [
        "task-recovery__Lp7bgke",
        ".leading-dot",
        "_leading-underscore",
        "-leading-dash",
        " leading-space",
        ".long-" + "component_" * 12,
    ],
)
async def test_r11_provider_session_names_match_pinned_harbor_runtime(
    trial_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trace Harbor's caller and sanitizer so naming drift cannot forge absence."""

    session_kind = await _trace_harbor_single_step_verifier_kind(monkeypatch)
    trial = SimpleNamespace(config=SimpleNamespace(trial_name=trial_name))
    verifier_session = HarborTrial._separate_verifier_session_id(trial, session_kind)
    expected = (
        harbor_project_name(f"{trial_name}__env"),
        harbor_project_name(verifier_session),
    )
    event = SimpleNamespace(config=SimpleNamespace(trial_name=trial_name))

    assert harbor_evidence._provider_sessions(trial_name) == expected  # noqa: SLF001
    assert shim._agent_provider_session(event) == expected[0]  # noqa: SLF001


async def test_r11_async_result_ingest_keeps_event_loop_heartbeat_live(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Completed-run classification must not stall the worker event loop."""

    harbor_result = json.loads((FIXTURE / "result.json").read_text())
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((FIXTURE / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    destination = tmp_path / "blocking-reference-stage"
    output = destination / "output"
    output.mkdir(parents=True)
    output_identity = output.stat()
    staged = stage_reference_run(
        capture=FIXTURE,
        destination=destination,
        binding=ReferenceRunBinding(
            platform_job_id=job.job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=output_identity.st_dev,
            output_inode=output_identity.st_ino,
            launch_nonce=uuid4(),
        ),
        hmac_key=bytes(range(32)),
    )

    heartbeat_ticks = [0]
    heartbeat_running = [True]
    heartbeat_advanced = threading.Event()
    ops = _BlockingProviderOps(heartbeat_ticks)
    monkeypatch.setattr(harbor_evidence, "_RealOps", lambda: ops)

    async def event_loop_heartbeat() -> None:
        while heartbeat_running[0]:
            heartbeat_ticks[0] += 1
            if ops.entered.is_set():
                heartbeat_advanced.set()
            await asyncio.sleep(0)

    released = [False]

    def release_probe() -> None:
        if ops.entered.wait(timeout=2) and heartbeat_advanced.wait(timeout=2):
            released[0] = True
            ops.release.set()

    heartbeat = asyncio.create_task(event_loop_heartbeat())
    await asyncio.sleep(0)
    event_loop_thread = threading.get_ident()
    releaser = threading.Thread(target=release_probe, daemon=True)
    releaser.start()
    try:
        summary = await ingest_job_result(
            session,
            job.job_id,
            harbor_result,
            output_dir=staged.output_dir,
        )
    finally:
        ops.release.set()
        heartbeat_running[0] = False
        await heartbeat
        releaser.join(timeout=1)

    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    assert summary.n_trials == 1
    assert {
        "release_reached_probe": released[0],
        "releaser_finished": not releaser.is_alive(),
        "probe_left_event_loop": ops.probe_thread_id != event_loop_thread,
        "provider_probes": ops.provider_probes,
        "artifact_reads": ops.artifact_reads,
        "heartbeat_advanced_during_probe": (
            ops.heartbeat_ticks_during_probe is not None
            and ops.heartbeat_ticks_during_probe >= 1
        ),
        "authority": trial.harbor_payload.get(AUTHORITY_KEY),
        "reason": trial.harbor_payload.get(AUTHORITY_REASON_KEY),
    } == {
        "release_reached_probe": True,
        "releaser_finished": True,
        "probe_left_event_loop": True,
        "provider_probes": Counter({AGENT_SESSION: 1, VERIFIER_SESSION: 1}),
        "artifact_reads": 3,
        "heartbeat_advanced_during_probe": True,
        # R4b activated this control. The heartbeat claim is about the probe
        # leaving the event loop, and it has to be proved on the path that
        # actually publishes rather than on one that refused first.
        "authority": "host_attested",
        "reason": None,
    }


def test_r11_reconciler_snapshots_provider_sessions_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One provider snapshot serves every trial in the completed batch."""

    calls: list[tuple[list[str], dict[str, object]]] = []

    def docker_ps(command: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout=f"{VERIFIER_SESSION}\n".encode())

    monkeypatch.setattr(harbor_evidence.subprocess, "run", docker_ps)
    ops = harbor_evidence._RealOps()  # noqa: SLF001 - private R11 operation seam

    assert ops.provider_session_state(AGENT_SESSION) == "absent"
    assert ops.provider_session_state(VERIFIER_SESSION) == "live"
    assert ops.provider_session_state("another-session") == "absent"
    assert [command for command, _ in calls] == [
        ["docker", "ps", "--format", '{{.Label "com.docker.compose.project"}}']
    ]
    assert calls[0][1]["env"] == docker_client_environment()


@pytest.mark.parametrize("provider_state", ["live", "unknown"])
async def test_r11_agent_absence_is_required_before_rotation(
    tmp_path: Path, provider_state: ProviderState
) -> None:
    """Harbor may swallow agent stop failure; the old mount must not move."""

    harbor_output = tmp_path / "harbor-output"
    harbor_output.mkdir()
    event, verifier_dir = _verification_event(harbor_output)
    state_path = tmp_path / "host-state"
    _private_plugin_state(state_path)
    plugin = shim.PlatformEvidencePlugin(state_path=str(state_path.resolve()))
    job = _HookJob()
    await plugin.on_job_start(job)
    [callback] = job.verification_callbacks
    ops = _ProviderOps({AGENT_SESSION: provider_state})
    plugin._rotation._ops = ops  # noqa: SLF001 - the proof packet's private seam

    writer = (
        _live_writer(verifier_dir / "live-writer.json")
        if provider_state == "live"
        else contextlib.nullcontext()
    )
    with writer:
        await callback(event)

    status_path = state_path / f"isolation-status-{event.trial_id}.json"
    status = json.loads(status_path.read_bytes()) if status_path.is_file() else None
    await plugin.on_job_end(None)

    assert {
        "provider_probes": ops.provider_probes,
        "status": status,
        "original_retained": (verifier_dir / "live-writer.json").is_file(),
        "quarantine_created": (
            state_path / f"verifier-quarantine-{event.trial_id}"
        ).exists(),
        "replacement_created": (
            state_path / f"verifier-replacement-{event.trial_id}"
        ).exists(),
    } == {
        "provider_probes": Counter({AGENT_SESSION: 1}),
        "status": {
            "authority": "invalid",
            "reason": "agent_session_absence_unproven",
        },
        "original_retained": True,
        "quarantine_created": False,
        "replacement_created": False,
    }


def test_r11_terminal_credential_cleanup_does_not_gc_quarantine(
    tmp_path: Path,
) -> None:
    """Credential cleanup must not stand in for provider-aware quarantine GC."""

    runner = LocalHarborRunner(tmp_path / "runner-work")
    job_id = uuid4()
    job_dir = runner.job_dir(job_id)
    job_dir.mkdir(parents=True)
    _, state_path = runner._prepare_harbor_plugin(job_dir)  # noqa: SLF001
    quarantine = state_path / f"verifier-quarantine-{uuid4()}"
    quarantine.mkdir()
    marker = quarantine / "live-writer-marker"
    marker.write_bytes(b"retained\n")

    runner.discard_secrets(job_id)

    assert {
        "credential_directory_removed": not (job_dir / "secrets").exists(),
        "quarantine_retained": marker.is_file(),
        "state_is_outside_credentials": not state_path.is_relative_to(
            job_dir / "secrets"
        ),
    } == {
        "credential_directory_removed": True,
        "quarantine_retained": True,
        "state_is_outside_credentials": True,
    }


@pytest.mark.parametrize(
    ("blocked_role", "provider_state", "expected_reason", "expected_probes"),
    [
        pytest.param(
            "agent",
            "live",
            "agent_session_absence_unproven",
            Counter({AGENT_SESSION: 1}),
            id="agent-live-writer",
        ),
        pytest.param(
            "agent",
            "unknown",
            "agent_session_absence_unproven",
            Counter({AGENT_SESSION: 1}),
            id="agent-provider-unknown",
        ),
        pytest.param(
            "verifier",
            "live",
            "verifier_session_absence_unproven",
            Counter({AGENT_SESSION: 1, VERIFIER_SESSION: 1}),
            id="verifier-live-writer",
        ),
        pytest.param(
            "verifier",
            "unknown",
            "verifier_session_absence_unproven",
            Counter({AGENT_SESSION: 1, VERIFIER_SESSION: 1}),
            id="verifier-provider-unknown",
        ),
    ],
)
async def test_r11_worker_blocks_admission_while_quarantine_is_retained(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blocked_role: str,
    provider_state: ProviderState,
    expected_reason: str,
    expected_probes: Counter[str],
) -> None:
    """The worker preserves aggregates but admits no sidecar while GC is deferred."""

    harbor_result = json.loads((FIXTURE / "result.json").read_text())
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((FIXTURE / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    destination = tmp_path / "reference-stage"
    output = destination / "output"
    output.mkdir(parents=True)
    output_identity = output.stat()
    staged = stage_reference_run(
        capture=FIXTURE,
        destination=destination,
        binding=ReferenceRunBinding(
            platform_job_id=job.job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=output_identity.st_dev,
            output_inode=output_identity.st_ino,
            launch_nonce=uuid4(),
        ),
        hmac_key=bytes(range(32)),
    )
    [trial_result_path] = staged.output_dir.glob("*/result.json")
    trial_id = UUID(json.loads(trial_result_path.read_text())["id"])
    artifact = trial_result_path.parent / "verifier/reward-details.json"
    quarantine = (
        staged.output_dir.parent
        / "platform-state"
        / (f"verifier-quarantine-{trial_id}")
    )
    quarantine.mkdir()
    (quarantine / "agent-marker").write_bytes(b"retained\n")

    states: dict[str, ProviderState] = {
        AGENT_SESSION: "absent",
        VERIFIER_SESSION: "absent",
    }
    states[AGENT_SESSION if blocked_role == "agent" else VERIFIER_SESSION] = (
        provider_state
    )
    ops = _ProviderOps(states)
    monkeypatch.setattr(harbor_evidence, "_RealOps", lambda: ops)

    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = "reference-staged-terminal"
    job.output_dir = str(staged.output_dir)
    job.lease_token = uuid4()
    job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    await session.flush()
    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        replace(
            build_services(Settings()),
            runner=LocalHarborRunner(tmp_path / "runner-work"),
        ),
        WorkerSettings(lease_seconds=60),
    )

    writer = (
        _live_writer(artifact) if provider_state == "live" else contextlib.nullcontext()
    )
    with writer:
        outcome = await service.poll(session, job)

    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    criteria = list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    )
    rewards = list(
        await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
        )
    )

    assert outcome.status is RunStatus.SUCCEEDED
    assert outcome.ingested is not None
    assert outcome.ingested.n_trials == 1
    assert {
        "provider_probes": ops.provider_probes,
        "artifact_reads": ops.artifact_reads,
        "authority": {
            key: value
            for key, value in trial.harbor_payload.items()
            if key.startswith("_ge_")
        },
        "criteria": [row.criterion_id for row in criteria],
        "rewards": {(row.dimension, row.value) for row in rewards},
        "quarantine_retained": (quarantine / "agent-marker").is_file(),
    } == {
        "provider_probes": expected_probes,
        "artifact_reads": 0,
        "authority": {
            AUTHORITY_KEY: "invalid",
            AUTHORITY_REASON_KEY: expected_reason,
        },
        "criteria": [],
        "rewards": {("quality", 0.25), ("real_zero", 0.0)},
        "quarantine_retained": True,
    }


RESOURCE_REASON = "verifier_resource_bounds_exceeded"


def _tree_entry_count(path: Path) -> int:
    if not path.exists():
        return 0
    return 1 + sum(1 for _ in path.rglob("*"))


@pytest.mark.parametrize("provider_state", ["live", "unknown"])
def test_r12_gc_retains_inert_private_state_without_provider_absence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider_state: ProviderState,
) -> None:
    """Even inert HMAC/private state is retained while a session may exist."""

    runner = LocalHarborRunner(tmp_path / "runner-work")
    job_id = uuid4()
    job_dir = runner.job_dir(job_id)
    job_dir.mkdir(parents=True)
    _, state_path = runner._prepare_harbor_plugin(job_dir)  # noqa: SLF001
    trial_dir = runner._harbor_output_dir(job_id) / "task-recovery__Lp7bgke"  # noqa: SLF001
    trial_dir.mkdir(parents=True)
    private_state = state_path / "hmac.key"
    original = private_state.read_bytes()
    ops = _ProviderOps(
        {AGENT_SESSION: provider_state, VERIFIER_SESSION: provider_state}
    )
    monkeypatch.setattr(harbor_evidence, "_RealOps", lambda: ops)

    runner.discard_secrets(job_id)

    assert {
        "provider_probes": ops.provider_probes,
        "private_state_retained": private_state.read_bytes() == original,
        "state_root_retained": state_path.is_dir(),
    } == {
        "provider_probes": Counter({AGENT_SESSION: 1}),
        "private_state_retained": True,
        "state_root_retained": True,
    }


def test_r12_gc_is_bounded_resumable_and_no_follow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated provider-absent passes reclaim quarantine then private roots."""

    runner = LocalHarborRunner(tmp_path / "runner-work")
    job_id = uuid4()
    job_dir = runner.job_dir(job_id)
    job_dir.mkdir(parents=True)
    _, state_path = runner._prepare_harbor_plugin(job_dir)  # noqa: SLF001
    trial_dir = runner._harbor_output_dir(job_id) / "task-recovery__Lp7bgke"  # noqa: SLF001
    trial_dir.mkdir(parents=True)
    quarantine = state_path / f"verifier-quarantine-{uuid4()}"
    nested = quarantine / "nested"
    nested.mkdir(parents=True)
    for index in range(130):
        (nested / f"attacker-{index:03d}").write_bytes(b"x")
    outside = tmp_path / "outside-must-survive"
    outside.write_bytes(b"safe\n")
    (nested / "attacker-symlink").symlink_to(outside)
    private_state = state_path / "hmac.key"
    ops = _ProviderOps({AGENT_SESSION: "absent", VERIFIER_SESSION: "absent"})
    monkeypatch.setattr(harbor_evidence, "_RealOps", lambda: ops)

    before = _tree_entry_count(quarantine)
    runner.discard_secrets(job_id)
    after_first = _tree_entry_count(quarantine)

    assert 0 < before - after_first <= 64
    assert quarantine.is_dir()
    assert private_state.is_file()
    assert outside.read_bytes() == b"safe\n"

    for _ in range(10):
        if not state_path.exists():
            break
        runner.discard_secrets(job_id)

    assert not state_path.exists()
    assert not (job_dir / "evidence").exists()
    assert outside.read_bytes() == b"safe\n"
    assert ops.provider_probes[AGENT_SESSION] >= 2
    assert ops.provider_probes[VERIFIER_SESSION] >= 2


async def test_r12_resource_refusal_is_aggregate_only_at_relational_boundary(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Forged details/errors are never read, persisted, or logged after refusal."""

    harbor_result = json.loads((FIXTURE / "result.json").read_text())
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((FIXTURE / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    destination = tmp_path / "resource-refused-reference-stage"
    output = destination / "output"
    output.mkdir(parents=True)
    identity = output.stat()
    staged = stage_reference_run(
        capture=FIXTURE,
        destination=destination,
        binding=ReferenceRunBinding(
            platform_job_id=job.job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=identity.st_dev,
            output_inode=identity.st_ino,
            launch_nonce=uuid4(),
        ),
        hmac_key=bytes(range(32)),
    )
    [trial_result_path] = staged.output_dir.glob("*/result.json")
    trial_id = UUID(json.loads(trial_result_path.read_text())["id"])
    verifier_dir = trial_result_path.parent / "verifier"
    (verifier_dir / "reward-details.json").write_text(
        '[{"criterion_id":"forged-r12-row","score":1.0}]\n'
    )
    (verifier_dir / "reward-errors.json").write_text(
        '{"forged-r12-log":{"exception_type":"forged-r12-error"}}\n'
    )
    status = (
        staged.output_dir.parent
        / "platform-state"
        / (f"isolation-status-{trial_id}.json")
    )
    status.write_bytes(
        b'{"authority":"invalid","reason":"verifier_resource_bounds_exceeded"}\n'
    )
    status.chmod(0o600)
    ops = _ProviderOps({AGENT_SESSION: "absent", VERIFIER_SESSION: "absent"})
    monkeypatch.setattr(harbor_evidence, "_RealOps", lambda: ops)

    await ingest_job_result(
        session,
        job.job_id,
        harbor_result,
        output_dir=staged.output_dir,
    )

    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    criteria = list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    )
    rewards = list(
        await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
        )
    )
    assert {
        "authority": trial.harbor_payload.get(AUTHORITY_KEY),
        "reason": trial.harbor_payload.get(AUTHORITY_REASON_KEY),
        "artifact_reads": ops.artifact_reads,
        "criteria": [row.criterion_id for row in criteria],
        "aggregate_rewards": {(row.dimension, row.value) for row in rewards},
        "forged_log_survived": "forged-r12" in caplog.text,
    } == {
        "authority": "invalid",
        "reason": RESOURCE_REASON,
        "artifact_reads": 0,
        "criteria": [],
        "aggregate_rewards": {("quality", 0.25), ("real_zero", 0.0)},
        "forged_log_survived": False,
    }


def test_r12_gc_final_rmdir_race_is_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late state entry makes the bounded pass incomplete, not destructive."""

    state_parent = tmp_path / "evidence"
    state_parent.mkdir(mode=0o700)
    state_dir = state_parent / ".harbor-state-race"
    state_dir.mkdir(mode=0o700)
    (state_dir / "hmac.key").write_bytes(bytes(range(32)))
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_marker = outside / "must-survive"
    outside_marker.write_bytes(b"safe\n")
    ops = _ProviderOps({AGENT_SESSION: "absent", VERIFIER_SESSION: "absent"})
    monkeypatch.setattr(harbor_evidence, "_RealOps", lambda: ops)
    real_rmdir = harbor_evidence.os.rmdir
    injected = False

    def race_rmdir(path: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal injected
        if not injected and path == state_dir.name and kwargs.get("dir_fd") is not None:
            injected = True
            (state_dir / "late-state").write_bytes(b"retry-me\n")
        real_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(harbor_evidence.os, "rmdir", race_rmdir)

    result = harbor_evidence.gc_plugin_state_pass(
        state_dir, ("task-recovery__Lp7bgke",)
    )

    assert not result.complete
    assert result.progressed
    assert not result.provider_blocked
    assert injected
    assert (state_dir / "late-state").read_bytes() == b"retry-me\n"
    assert outside_marker.read_bytes() == b"safe\n"

    resumed = harbor_evidence.gc_plugin_state_pass(
        state_dir, ("task-recovery__Lp7bgke",)
    )
    assert resumed.complete
    assert resumed.progressed
    assert not resumed.provider_blocked
    assert not state_dir.exists()
    assert outside_marker.read_bytes() == b"safe\n"


async def test_r12_terminal_worker_resumes_bounded_quarantine_gc_before_ack(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Terminal cleanup heartbeats across bounded passes without another launch."""

    harbor_result = json.loads((FIXTURE / "result.json").read_text())
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((FIXTURE / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    destination = tmp_path / "resumable-terminal-stage"
    output = destination / "output"
    output.mkdir(parents=True)
    identity = output.stat()
    staged = stage_reference_run(
        capture=FIXTURE,
        destination=destination,
        binding=ReferenceRunBinding(
            platform_job_id=job.job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=identity.st_dev,
            output_inode=identity.st_ino,
            launch_nonce=uuid4(),
        ),
        hmac_key=bytes(range(32)),
    )
    runner = LocalHarborRunner(tmp_path / "runner-work")
    job_dir = runner.job_dir(job.job_id)
    job_dir.mkdir(parents=True)
    _, state_path = runner._prepare_harbor_plugin(job_dir)  # noqa: SLF001
    runtime_trial = runner._harbor_output_dir(job.job_id) / "task-recovery__Lp7bgke"  # noqa: SLF001
    runtime_trial.mkdir(parents=True)
    quarantine = state_path / f"verifier-quarantine-{uuid4()}"
    quarantine.mkdir()
    for index in range(130):
        (quarantine / f"retained-{index:03d}").write_bytes(b"x")
    ops = _ProviderOps({AGENT_SESSION: "absent", VERIFIER_SESSION: "absent"})
    monkeypatch.setattr(harbor_evidence, "_RealOps", lambda: ops)

    ack_calls: list[UUID] = []
    heartbeat_calls: list[UUID] = []
    submit_calls: list[JobSpec] = []
    real_ack = store.ack
    real_heartbeat = store.heartbeat

    async def counted_ack(*args: Any, **kwargs: Any) -> None:
        ack_calls.append(args[1].job_id)
        await real_ack(*args, **kwargs)

    async def counted_heartbeat(*args: Any, **kwargs: Any) -> None:
        heartbeat_calls.append(args[1].job_id)
        await real_heartbeat(*args, **kwargs)

    async def counted_submit(spec: JobSpec):
        submit_calls.append(spec)
        raise AssertionError("terminal GC must not relaunch Harbor")

    monkeypatch.setattr(store, "ack", counted_ack)
    monkeypatch.setattr(store, "heartbeat", counted_heartbeat)
    monkeypatch.setattr(runner, "submit", counted_submit)

    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = "reference-staged-terminal"
    job.output_dir = str(staged.output_dir)
    job.lease_token = uuid4()
    job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    attempts_before = job.attempts
    terminalization_attempts_before = job.terminalization_attempts
    await session.flush()
    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        replace(build_services(Settings()), runner=runner),
        WorkerSettings(lease_seconds=60),
    )

    before = _tree_entry_count(quarantine)
    first = await service.poll(session, job)
    await session.refresh(job)
    after_first = _tree_entry_count(quarantine)

    assert first.status is RunStatus.RUNNING
    assert first.error == "runtime cleanup incomplete; terminalization will resume"
    assert job.status is RunStatus.RUNNING
    assert 0 < before - after_first <= 64
    assert quarantine.is_dir()
    assert ack_calls == []
    assert heartbeat_calls == [job.job_id]

    outcomes = [first]
    for _ in range(10):
        if job.status is not RunStatus.RUNNING:
            break
        outcomes.append(await service.poll(session, job))
        await session.refresh(job)

    assert job.status is RunStatus.SUCCEEDED
    assert outcomes[-1].status is RunStatus.SUCCEEDED
    assert not state_path.exists()
    assert ack_calls == [job.job_id]
    assert len(heartbeat_calls) >= 2
    assert submit_calls == []
    assert job.attempts == attempts_before
    assert job.terminalization_attempts == terminalization_attempts_before


async def _terminal_gc_case(
    session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider_state: ProviderState,
) -> SimpleNamespace:
    harbor_result = json.loads((FIXTURE / "result.json").read_text())
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((FIXTURE / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    destination = tmp_path / f"terminal-gc-{uuid4()}"
    output = destination / "output"
    output.mkdir(parents=True)
    identity = output.stat()
    staged = stage_reference_run(
        capture=FIXTURE,
        destination=destination,
        binding=ReferenceRunBinding(
            platform_job_id=job.job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=identity.st_dev,
            output_inode=identity.st_ino,
            launch_nonce=uuid4(),
        ),
        hmac_key=bytes(range(32)),
    )
    runner = LocalHarborRunner(tmp_path / f"runner-{job.job_id}")
    job_dir = runner.job_dir(job.job_id)
    job_dir.mkdir(parents=True)
    _, state_path = runner._prepare_harbor_plugin(job_dir)  # noqa: SLF001
    runtime_trial = (
        runner._harbor_output_dir(job.job_id)  # noqa: SLF001
        / "task-recovery__Lp7bgke"
    )
    runtime_trial.mkdir(parents=True)
    states: dict[str, ProviderState] = {
        AGENT_SESSION: provider_state,
        VERIFIER_SESSION: provider_state,
    }
    ops = _ProviderOps(states)
    monkeypatch.setattr(harbor_evidence, "_RealOps", lambda: ops)

    ack_calls: list[tuple[UUID, RunStatus]] = []
    heartbeat_calls: list[UUID] = []
    submit_calls: list[JobSpec] = []
    real_ack = store.ack
    real_heartbeat = store.heartbeat

    async def counted_ack(*args: Any, **kwargs: Any) -> None:
        ack_calls.append((args[1].job_id, kwargs["status"]))
        await real_ack(*args, **kwargs)

    async def counted_heartbeat(*args: Any, **kwargs: Any) -> None:
        heartbeat_calls.append(args[1].job_id)
        await real_heartbeat(*args, **kwargs)

    async def counted_submit(spec: JobSpec):
        submit_calls.append(spec)
        raise AssertionError("terminal cleanup must not relaunch Harbor")

    monkeypatch.setattr(store, "ack", counted_ack)
    monkeypatch.setattr(store, "heartbeat", counted_heartbeat)
    monkeypatch.setattr(runner, "submit", counted_submit)

    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = "reference-staged-terminal"
    job.output_dir = str(staged.output_dir)
    job.lease_token = uuid4()
    job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    await session.flush()
    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        replace(build_services(Settings()), runner=runner),
        WorkerSettings(lease_seconds=60),
    )
    return SimpleNamespace(
        job=job,
        runner=runner,
        service=service,
        state_path=state_path,
        states=states,
        ops=ops,
        ack_calls=ack_calls,
        heartbeat_calls=heartbeat_calls,
        submit_calls=submit_calls,
    )


async def test_r12_zero_progress_cleanup_exhausts_terminalization_attempts(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A permanent inert directory fails terminalization instead of looping."""

    case = await _terminal_gc_case(session, tmp_path, monkeypatch, "absent")
    (case.state_path / "hmac.key").unlink()
    stubborn = case.state_path / "permanent-non-quarantine"
    stubborn.mkdir()
    marker = stubborn / "must-remain"
    marker.write_bytes(b"not-empty\n")
    attempts_before = case.job.attempts

    outcomes = []
    for _ in range(case.job.max_attempts + 2):
        if case.job.status is not RunStatus.RUNNING:
            break
        outcomes.append(await case.service.poll(session, case.job))
        await session.refresh(case.job)

    assert case.job.status is RunStatus.FAILED
    assert case.job.terminalization_attempts == case.job.max_attempts
    assert case.job.last_error == "runtime cleanup made no progress"
    assert outcomes[-1].status is RunStatus.FAILED
    assert outcomes[-1].error == "runtime cleanup made no progress"
    assert marker.read_bytes() == b"not-empty\n"
    assert case.ack_calls == [(case.job.job_id, RunStatus.FAILED)]
    assert len(case.heartbeat_calls) == case.job.max_attempts - 1
    assert case.submit_calls == []
    assert case.job.attempts == attempts_before


@pytest.mark.parametrize("provider_state", ["live", "unknown"])
async def test_r12_provider_blocked_cleanup_can_resume_before_exhaustion(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider_state: ProviderState,
) -> None:
    """Blocked cleanup spends one bounded bookkeeping retry, then resumes safely."""

    case = await _terminal_gc_case(session, tmp_path, monkeypatch, provider_state)
    quarantine = case.state_path / f"verifier-quarantine-{uuid4()}"
    quarantine.mkdir()
    marker = quarantine / "provider-owned"
    marker.write_bytes(b"retain-while-live\n")
    attempts_before = case.job.attempts

    first = await case.service.poll(session, case.job)
    await session.refresh(case.job)

    assert first.status is RunStatus.RUNNING
    assert first.error == "runtime cleanup blocked by provider liveness"
    assert case.job.status is RunStatus.RUNNING
    assert case.job.terminalization_attempts == 1
    assert marker.read_bytes() == b"retain-while-live\n"
    assert case.ack_calls == []
    assert case.heartbeat_calls == [case.job.job_id]

    case.states[AGENT_SESSION] = "absent"
    case.states[VERIFIER_SESSION] = "absent"
    second = await case.service.poll(session, case.job)
    await session.refresh(case.job)

    assert second.status is RunStatus.SUCCEEDED
    assert case.job.status is RunStatus.SUCCEEDED
    assert case.job.terminalization_attempts == 1
    assert not case.state_path.exists()
    assert case.ack_calls == [(case.job.job_id, RunStatus.SUCCEEDED)]
    assert case.submit_calls == []
    assert case.job.attempts == attempts_before


async def test_r12_mixed_root_progress_precedes_provider_blocked_attempt(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any removal keeps a mixed-root pass attempt-free until progress stops."""

    case = await _terminal_gc_case(session, tmp_path, monkeypatch, "absent")
    runtime_trial = (
        case.runner._harbor_output_dir(case.job.job_id)  # noqa: SLF001
        / "task-recovery__Lp7bgke"
    )
    runtime_trial.rmdir()
    blocked_quarantine = case.state_path / f"verifier-quarantine-{uuid4()}"
    blocked_quarantine.mkdir()
    blocked_marker = blocked_quarantine / "absence-unproven"
    blocked_marker.write_bytes(b"retain\n")

    _, progress_state = case.runner._prepare_harbor_plugin(  # noqa: SLF001
        case.runner.job_dir(case.job.job_id)
    )
    for index in range(130):
        (progress_state / f"reclaim-{index:03d}").write_bytes(b"x")
    attempts_before = case.job.attempts
    terminalization_before = case.job.terminalization_attempts

    progress_polls = 0
    while progress_state.exists():
        outcome = await case.service.poll(session, case.job)
        await session.refresh(case.job)
        progress_polls += 1
        assert outcome.status is RunStatus.RUNNING
        assert case.job.terminalization_attempts == terminalization_before
        assert blocked_marker.read_bytes() == b"retain\n"
        assert case.ack_calls == []
        assert progress_polls < 10

    blocked = await case.service.poll(session, case.job)
    await session.refresh(case.job)
    assert blocked.status is RunStatus.RUNNING
    assert blocked.error == "runtime cleanup blocked by provider liveness"
    assert case.job.terminalization_attempts == terminalization_before + 1
    assert blocked_marker.read_bytes() == b"retain\n"
    assert case.ack_calls == []

    runtime_trial.mkdir()
    completed = await case.service.poll(session, case.job)
    await session.refresh(case.job)
    assert completed.status is RunStatus.SUCCEEDED
    assert case.job.status is RunStatus.SUCCEEDED
    assert case.ack_calls == [(case.job.job_id, RunStatus.SUCCEEDED)]
    assert case.submit_calls == []
    assert case.job.attempts == attempts_before
