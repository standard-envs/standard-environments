"""Local completion remains retryable until login and owned-resource cleanup pass."""

import asyncio
import json
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_core.config import Settings
from ge_core.plugins.skill2env import local_runner, local_runtime
from ge_core.plugins.skill2env.contracts import GenerationResult
from ge_core.plugins.skill2env.local_runner import (
    LocalConversionState,
    Skill2EnvLocalRunner,
    save_state,
    write_private,
)
from ge_core.ports.runner import RunStatus, RuntimeState


@pytest.fixture
def conversion(tmp_path, monkeypatch):
    """Persist real local control files around mocked phase and Docker boundaries."""
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        gcpbatch={"egress_sidecar_image": "registry.example/egress@sha256:" + "e" * 64},
        skill2env={
            "enabled": True,
            "backend": "docker",
            "codex_image": "sha256:" + "a" * 64,
            "isolation_policy_version": "1",
        },
    )
    runner = Skill2EnvLocalRunner(settings)
    state = LocalConversionState(
        job_id=uuid4(),
        run_id=uuid4(),
        phase="validation",
        created_at=datetime.now(UTC),
    )
    root = runner._directory(state.job_id)
    root.mkdir(parents=True)
    handle = save_state(root, state)
    write_private(
        root / "policy.json",
        json.dumps({"settings": settings.skill2env.model_dump(mode="json")}),
    )
    (root / "credential").mkdir()
    write_private(root / "credential/auth.json", "fixture-login")
    result = GenerationResult(
        job_id=state.job_id,
        owner_id="owner",
        source_bundle_digest="b" * 64,
        candidates=[],
    )
    probe = SimpleNamespace(
        runner=runner,
        settings=settings,
        state=state,
        root=root,
        handle=handle,
        launches=[],
        finalizations=0,
        cleanups=0,
        cleanup_failures=0,
        finalizer_failures=0,
        returncode=0,
        liveness={
            "runtime.json": RuntimeState.INACTIVE,
            "phase-runtime.json": RuntimeState.INACTIVE,
        },
        result=result,
    )

    class Process:
        """Represent an already stopped phase without creating a subprocess."""

        def __init__(self):
            """Use the controlled phase exit status."""
            self.returncode = probe.returncode

        def poll(self):
            """Report that the simulated phase has stopped."""
            return self.returncode

    def launch(command, **kwargs):
        """Record phase launches and a production-shaped validation result."""
        probe.launches.append(command[command.index("--phase") + 1])
        if not probe.returncode:
            write_private(root / "result.json", result.model_dump_json())
        return Process()

    def finish(directory):
        """Inject a transient finalization error while counting retry attempts."""
        probe.finalizations += 1
        if probe.finalizer_failures:
            probe.finalizer_failures -= 1
            raise OSError("login finalization temporarily unavailable")
        (directory / "credential/auth.json").unlink(missing_ok=True)

    async def cleanup(directory, job_id):
        """Count owned teardown attempts and reject premature terminal receipts."""
        probe.cleanups += 1
        assert runner.read_handle(job_id).status is RunStatus.RUNNING
        if probe.cleanup_failures:
            probe.cleanup_failures -= 1
            raise RuntimeError("Docker teardown temporarily unavailable")

    async def sleep(delay):
        """Keep orphan-phase stop polling deterministic without wall-clock waits."""

    monkeypatch.setattr(local_runtime.subprocess, "Popen", launch)
    monkeypatch.setattr(local_runtime.signal, "signal", lambda *args: None)
    monkeypatch.setattr(local_runtime, "finish_creator_login", finish)
    monkeypatch.setattr(local_runtime, "cleanup", cleanup)
    monkeypatch.setattr(
        local_runner, "runtime_state", lambda path: probe.liveness[path.name]
    )
    monkeypatch.setattr(local_runner, "signal_runtime", lambda *args: None)
    monkeypatch.setattr(local_runner.asyncio, "sleep", sleep)
    return probe


def _state(probe):
    """Read the real journal after a supervisor or replacement worker update."""
    handle = probe.runner.read_handle(probe.state.job_id)
    return handle, LocalConversionState.model_validate_json(handle.external_ref)


@pytest.mark.parametrize(
    "outcome", [RunStatus.SUCCEEDED, RunStatus.CANCELLED, RunStatus.FAILED]
)
def test_supervisor_cleanup_failure_preserves_retryable_terminal_intent(
    conversion, outcome
):
    """A teardown error cannot terminalize success, cancellation or phase failure."""
    probe = conversion
    probe.cleanup_failures = 1
    if outcome is RunStatus.CANCELLED:
        write_private(probe.root / "cancel_requested", "true")
    elif outcome is RunStatus.FAILED:
        probe.returncode = 1
    local_runtime.supervise(probe.root)
    handle, state = _state(probe)
    assert handle.status is RunStatus.RUNNING
    assert handle.finished_at is None
    assert state.model_dump().get("cleanup_status") is outcome
    assert state.error == (
        "local validation phase failed" if outcome is RunStatus.FAILED else None
    )
    assert probe.cleanups == 1
    assert not (probe.root / "credential/auth.json").exists()


def test_supervisor_finalizer_failure_still_attempts_teardown(conversion):
    """Login errors cannot suppress Docker teardown or removal of usable credentials."""
    probe = conversion
    probe.finalizer_failures = 1
    local_runtime.supervise(probe.root)
    assert probe.cleanups == 1
    handle, state = _state(probe)
    assert handle.status is RunStatus.RUNNING
    assert state.model_dump().get("cleanup_status") is RunStatus.SUCCEEDED
    assert not (probe.root / "credential/auth.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", [RunStatus.SUCCEEDED, RunStatus.CANCELLED, RunStatus.FAILED]
)
async def test_restarted_status_retries_cleanup_without_relaunching_phase(
    conversion, outcome
):
    """Replacement workers retry teardown and preserve the original eventual outcome."""
    probe = conversion
    probe.cleanup_failures = 2
    if outcome is RunStatus.CANCELLED:
        write_private(probe.root / "cancel_requested", "true")
    elif outcome is RunStatus.FAILED:
        probe.returncode = 1
    await asyncio.to_thread(local_runtime.supervise, probe.root)
    launches = list(probe.launches)
    replacement = Skill2EnvLocalRunner(probe.settings)
    pending = await replacement.status(probe.handle)
    assert pending.status is RunStatus.RUNNING and pending.finished_at is None
    assert probe.cleanups == 2
    terminal = await replacement.status(pending)
    assert terminal.status is outcome and terminal.finished_at is not None
    assert terminal.error == (
        "local validation phase failed" if outcome is RunStatus.FAILED else None
    )
    assert probe.finalizations == probe.cleanups == 3
    assert probe.launches == launches
    assert await replacement.collect(terminal) == (
        probe.result.model_dump(mode="json") if outcome is RunStatus.SUCCEEDED else {}
    )
    assert await replacement.status(terminal) == terminal
    assert probe.cleanups == 3
    assert _state(probe)[1].model_dump().get("cleanup_status") is None


@pytest.mark.asyncio
async def test_status_retries_login_finalization_before_terminal_completion(conversion):
    """Successful Docker teardown cannot hide a failed login-finalization attempt."""
    probe = conversion
    probe.finalizer_failures = 2
    await asyncio.to_thread(local_runtime.supervise, probe.root)
    replacement = Skill2EnvLocalRunner(probe.settings)
    pending = await replacement.status(probe.handle)
    assert pending.status is RunStatus.RUNNING
    assert probe.cleanups == probe.finalizations == 2
    terminal = await replacement.status(pending)
    assert terminal.status is RunStatus.SUCCEEDED
    assert probe.cleanups == probe.finalizations == 3
    assert probe.launches == ["validation"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["finalizer", "cleanup"])
async def test_stopped_supervisor_recovery_uses_same_cleanup_retry_invariant(
    conversion, failure
):
    """Supervisor recovery journals the intended failure before teardown."""
    probe = conversion
    if failure == "finalizer":
        probe.finalizer_failures = 1
    else:
        probe.cleanup_failures = 1
    replacement = Skill2EnvLocalRunner(probe.settings)
    pending = await replacement.status(probe.handle)
    assert pending.status is RunStatus.RUNNING and pending.finished_at is None
    assert probe.cleanups == 1
    assert _state(probe)[1].model_dump().get("cleanup_status") is RunStatus.FAILED
    assert not (probe.root / "credential/auth.json").exists()
    terminal = await replacement.status(pending)
    assert terminal.status is RunStatus.FAILED
    assert terminal.error == "local runtime stopped without a completion receipt"
    assert probe.cleanups == probe.finalizations == 2
    assert not probe.launches


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "supervisor,phase",
    [
        (RuntimeState.ACTIVE, RuntimeState.INACTIVE),
        (RuntimeState.INACTIVE, RuntimeState.ACTIVE),
        (RuntimeState.UNKNOWN, RuntimeState.INACTIVE),
        (RuntimeState.INACTIVE, RuntimeState.UNKNOWN),
    ],
)
async def test_pending_cleanup_waits_for_both_runtime_identities_to_stop(
    conversion, supervisor, phase
):
    """Active or unknown runtimes block recovery teardown and login finalization."""
    probe = conversion
    probe.cleanup_failures = 1
    await asyncio.to_thread(local_runtime.supervise, probe.root)
    handle, _ = _state(probe)
    probe.liveness = {"runtime.json": supervisor, "phase-runtime.json": phase}
    current = await Skill2EnvLocalRunner(probe.settings).status(handle)
    assert current.status is RunStatus.RUNNING
    assert probe.cleanups == probe.finalizations == 1
    assert probe.launches == ["validation"]


async def test_runtime_probes_run_off_the_event_loop(conversion, monkeypatch):
    """Each liveness probe, a `/proc` walk on Linux, runs on a worker thread."""
    probe = conversion
    loop_thread = threading.get_ident()
    probe_threads: list[int] = []

    def record(path):
        """Note the probing thread and answer with the fixture's liveness."""
        probe_threads.append(threading.get_ident())
        return probe.liveness[path.name]

    monkeypatch.setattr(local_runner, "runtime_state", record)
    probe.liveness = {
        "runtime.json": RuntimeState.INACTIVE,
        "phase-runtime.json": RuntimeState.ACTIVE,
    }
    assert await probe.runner.runtime_state(probe.state.job_id) is RuntimeState.ACTIVE
    current = await probe.runner.status(probe.handle)
    assert current.status is RunStatus.RUNNING
    assert len(probe_threads) > 2 and loop_thread not in probe_threads


def test_existing_state_without_cleanup_marker_remains_readable(conversion):
    """Older local journals default to ordinary phase state without pending cleanup."""
    previous = conversion.state.model_dump(mode="json")
    previous.pop("cleanup_status", None)
    restored = LocalConversionState.model_validate(previous)
    assert restored.cleanup_status is None
    assert restored.status is RunStatus.RUNNING
