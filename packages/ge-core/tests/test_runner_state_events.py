"""Local cancellation waits for native receipt changes."""

from __future__ import annotations

import asyncio
import signal
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.gcp_batch.runner import _runtime_group_exit
from ge_core.ports.runner import RunHandle, RunStatus


@pytest.mark.parametrize("enforce_subscribe", [False, True])
def test_cancel_subscribes_before_read_and_waits_for_receipt(
    tmp_path, monkeypatch, enforce_subscribe
):
    """A pending cancellation rereads its receipt only after its native event."""
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    handle = RunHandle(job_id=uuid4(), status=RunStatus.RUNNING)
    job = runner.job_dir(handle.job_id)
    job.mkdir(parents=True)
    receipt = job / "exit_code"
    waiting = threading.Event()
    changed = threading.Event()
    subscriptions = []
    checks = []
    original_exists = Path.exists

    class Changes:
        """Deliver one event after the receipt is atomically published."""

        def __init__(self, paths, *, predicate):
            """Record observation before the first authoritative status read."""
            subscriptions.append(paths)

        def wait(self, timeout):
            """Wait for the controlled receipt publication."""
            waiting.set()
            return {receipt} if changed.wait(timeout) else set()

        def close(self):
            """Release the controlled observer."""

    def status(_handle):
        """Require a subscription before the first status read."""
        if enforce_subscribe:
            assert subscriptions
        return handle

    def exists(path):
        """Count only reads of the cancellation receipt."""
        if path == receipt:
            checks.append(path)
        return original_exists(path)

    def publish():
        """Publish only after the native wait is actually armed."""
        if not waiting.wait(1):
            return
        staged = job / ".exit_code.1.tmp"
        staged.write_text(str(128 + signal.SIGTERM))
        staged.replace(receipt)
        changed.set()

    def ignore_signal(*_args):
        """Keep the test independent of a real runtime process."""
        return False

    monkeypatch.setattr("ge_core.adapters.local_runner._NativeTreeChanges", Changes)
    monkeypatch.setattr(runner, "_status_sync", status)
    monkeypatch.setattr("ge_core.adapters.local_runner.signal_runtime", ignore_signal)
    monkeypatch.setattr(Path, "exists", exists)
    publisher = threading.Thread(target=publish)
    publisher.start()
    try:
        started = time.monotonic()
        result = runner._cancel_sync(handle)
        assert waiting.is_set(), "native wait was never entered"
        assert time.monotonic() - started < 2, "receipt wake missed its deadline"
        assert result.status is RunStatus.CANCELLED
        assert len(checks) == 2
        assert subscriptions
    finally:
        publisher.join()


async def test_runtime_group_wake_follows_only_kernel_disappearance(
    tmp_path, monkeypatch
):
    """A group transition wakes once without rereading the runtime record."""
    reads = []
    probes = []

    def read_record(path):
        """Capture one snapshot of the recorded runtime group."""
        reads.append(path)
        return SimpleNamespace(pgid=42)

    def group_exists(pgid, signum):
        """Report a live group twice before its kernel disappearance."""
        probes.append((pgid, signum))
        if len(probes) == 3:
            raise ProcessLookupError

    monkeypatch.setattr("ge_core.gcp_batch.runner.read_runtime_record", read_record)
    monkeypatch.setattr("ge_core.gcp_batch.runner.os.killpg", group_exists)
    await asyncio.wait_for(_runtime_group_exit(tmp_path, 0.01), 2)
    assert reads == [tmp_path / "runtime.json"]
    assert probes == [(42, 0)] * 3


async def test_real_runtime_group_exit_matches_authoritative_status(tmp_path):
    """A reaped owned group wakes the same terminal state that status observes."""
    import subprocess
    import sys

    from ge_core.harbor_runtime import (
        RuntimeRecord,
        _write_record,
        process_start_identity,
        write_launch_intent,
    )

    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    handle = RunHandle(job_id=uuid4(), status=RunStatus.RUNNING)
    job = runner.job_dir(handle.job_id)
    job.mkdir(parents=True)
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )
    try:
        identity = process_start_identity(process.pid)
        assert identity is not None
        write_launch_intent(job / "runtime.json", str(handle.job_id))
        _write_record(
            job / "runtime.json",
            RuntimeRecord(str(handle.job_id), process.pid, process.pid, identity),
        )
        runner._write_handle(handle)
        assert (
            await runner._status_after_supervisor_exit(handle)
        ).status is RunStatus.RUNNING
        waiter = asyncio.create_task(_runtime_group_exit(job, 0.05))
        process.terminate()
        await asyncio.to_thread(process.wait)
        await asyncio.wait_for(waiter, 2)
        assert (
            await runner._status_after_supervisor_exit(handle)
        ).status is RunStatus.FAILED
    finally:
        if process.poll() is None:
            process.kill()
            await asyncio.to_thread(process.wait)


def test_cancel_observes_atomic_receipt_published_during_initial_read(
    tmp_path, monkeypatch
):
    """An immediate receipt cannot fall between subscription and the first read."""
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    handle = RunHandle(job_id=uuid4(), status=RunStatus.RUNNING)
    job = runner.job_dir(handle.job_id)
    job.mkdir(parents=True)
    subscribed = []

    class Changes:
        """Record the already-armed receipt observer."""

        def __init__(self, paths, *, predicate):
            """Expose registration to the status callback."""
            subscribed.append(paths)

        def wait(self, timeout):
            """Refuse a wait after the receipt is already visible."""
            raise AssertionError("missed an already published receipt")

        def close(self):
            """Release the controlled observer."""

    def status(_handle):
        """Publish the receipt between observation and the status result."""
        assert subscribed
        staged = job / ".exit_code.1.tmp"
        staged.write_text(str(128 + signal.SIGTERM))
        staged.replace(job / "exit_code")
        return handle

    def ignore_signal(*_args):
        """Keep the test independent of a real runtime process."""
        return False

    monkeypatch.setattr("ge_core.adapters.local_runner._NativeTreeChanges", Changes)
    monkeypatch.setattr(runner, "_status_sync", status)
    monkeypatch.setattr("ge_core.adapters.local_runner.signal_runtime", ignore_signal)
    result = runner._cancel_sync(handle)
    assert result.status is RunStatus.CANCELLED


@pytest.mark.parametrize("failure", ["setup", "wait"])
def test_cancel_recovers_receipt_after_native_watcher_failure(
    tmp_path, monkeypatch, failure
):
    """Rearming checks a receipt published during a watcher failure gap."""
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    handle = RunHandle(job_id=uuid4(), status=RunStatus.RUNNING)
    job = runner.job_dir(handle.job_id)
    job.mkdir(parents=True)
    attempts = []

    class Changes:
        """Fail once, then publish while the replacement is armed."""

        def __init__(self, paths, *, predicate):
            """Control whether setup or the first wait loses its subscription."""
            attempts.append(len(attempts))
            if len(attempts) == 1 and failure == "setup":
                raise RuntimeError("setup lost")
            if len(attempts) == 2:
                (job / "exit_code").write_text(str(128 + signal.SIGTERM))

        def wait(self, timeout):
            """Fail the first wait before rearming."""
            assert failure == "wait" and len(attempts) == 1
            raise RuntimeError("watch lost")

        def close(self):
            """Close the controlled watcher."""

    monkeypatch.setattr("ge_core.adapters.local_runner._NativeTreeChanges", Changes)
    monkeypatch.setattr(
        "ge_core.adapters.local_runner.signal_runtime", lambda *_: False
    )
    monkeypatch.setattr(runner, "_status_sync", lambda _: handle)
    monkeypatch.setattr(runner, "_write_handle", lambda _: None)
    assert runner._cancel_sync(handle).status is RunStatus.CANCELLED
    assert len(attempts) == 2


@pytest.mark.parametrize("fence", ["staged", "active"])
async def test_reaped_supervisor_does_not_bypass_runtime_fence(
    tmp_path, monkeypatch, fence
):
    """An incomplete handoff or live runtime remains nonterminal after reaping."""
    from ge_core.ports.runner import RuntimeState

    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    handle = RunHandle(job_id=uuid4(), status=RunStatus.RUNNING, external_ref="42")
    job = runner.job_dir(handle.job_id)
    job.mkdir(parents=True)
    if fence == "staged":
        (job / ".runtime.json.staged.tmp").write_text("partial")
    else:
        (job / "runtime.json").write_text("runtime")

        def active_runtime(_path, **_kwargs):
            """Report a still-live runtime without inspecting a real process."""
            return RuntimeState.ACTIVE

        monkeypatch.setattr(
            "ge_core.adapters.local_runner.probe_runtime_state", active_runtime
        )
    result = await runner._status_after_supervisor_exit(handle)
    assert result.status is RunStatus.RUNNING


async def test_reaped_supervisor_keeps_unexpired_intent_without_pid_read(
    tmp_path, monkeypatch
):
    """A pending launch intent remains unknown without consulting a reused PID."""
    from ge_core.harbor_runtime import LaunchIntent, _publish_launch_intent

    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    handle = RunHandle(job_id=uuid4(), status=RunStatus.RUNNING, external_ref="42")
    job = runner.job_dir(handle.job_id)
    job.mkdir(parents=True)
    runner._write_handle(handle)
    _publish_launch_intent(
        job / "runtime.json",
        LaunchIntent(str(handle.job_id), 999999, "dead", time.time()),
    )

    def missing_owner(_pid):
        """Represent a dead launch owner before its bounded expiry."""
        return None

    def forbidden_pid_read(_pid):
        """Reject numeric supervisor-PID inspection after its owned reap."""
        raise AssertionError("reaped supervisor PID was read")

    monkeypatch.setattr("ge_core.harbor_runtime.process_start_identity", missing_owner)
    monkeypatch.setattr("ge_core.adapters.local_runner._pid_alive", forbidden_pid_read)
    result = await runner._status_after_supervisor_exit(handle)
    assert result.status is RunStatus.RUNNING
    assert (job / "runtime.json").exists()


@pytest.mark.parametrize("staged", [False, True])
async def test_reaped_supervisor_retires_only_owned_unclaimed_intent(
    tmp_path, monkeypatch, staged
):
    """Reaping permits owner-only retirement unless a staged handoff exists."""
    import subprocess
    import sys

    from ge_core.harbor_runtime import write_launch_intent

    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    job_id = uuid4()
    job = runner.job_dir(job_id)
    job.mkdir(parents=True)
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    run_id = str(uuid4())
    handle = RunHandle(
        job_id=job_id,
        status=RunStatus.RUNNING,
        external_ref=str(process.pid),
        launch_nonce=run_id,
    )
    runner._write_handle(handle)
    write_launch_intent(job / "runtime.json", run_id)
    if staged:
        (job / ".runtime.json.staged.tmp").write_text("partial")
    reaped = threading.Event()

    def note_reaped(_job_id):
        """Record the exact owned supervisor's completion."""
        reaped.set()

    runner.on_supervisor_exit = note_reaped

    def forbidden_pid_read(_pid):
        """The exact reaper event must replace the numeric PID check."""
        raise AssertionError("reaped supervisor PID was read")

    monkeypatch.setattr("ge_core.adapters.local_runner._pid_alive", forbidden_pid_read)
    try:
        await asyncio.to_thread(runner._await_supervisor, process, job_id)
        assert reaped.is_set()
        result = await runner._status_after_supervisor_exit(handle)
        assert result.status is (RunStatus.RUNNING if staged else RunStatus.FAILED)
        assert (job / "runtime.json").exists() is staged
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


@pytest.mark.parametrize(
    ("recorded", "current", "pid_alive", "waiter_saw_exit", "supervisor", "direct"),
    [
        ("boot:1", "boot:1", True, False, [4242], 0),
        ("boot:1", "boot:1", False, False, [4242], 1),
        ("boot:1", "boot:1", True, True, [4242], 1),
        ("boot:1", "boot:2", True, False, [], 1),
        ("boot:1", None, True, False, [4242], 0),
        (None, "boot:2", True, False, [4242], 1),
    ],
    ids=["live", "zombie", "exit-seen", "reused-pid", "unreadable", "older-handle"],
)
def test_cancel_signals_harbor_itself_only_without_its_supervisor(
    tmp_path,
    monkeypatch,
    recorded,
    current,
    pid_alive,
    waiter_saw_exit,
    supervisor,
    direct,
):
    """A live supervisor forwards the cancel, and a second signal from the worker ends
    Harbor's clean-up early. A reused pid is not that supervisor."""
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    handle = RunHandle(
        job_id=uuid4(),
        status=RunStatus.RUNNING,
        external_ref="4242",
        supervisor_start_identity=recorded,
    )
    runner.job_dir(handle.job_id).mkdir(parents=True)
    runner._write_handle(handle)
    supervisor_groups: list[int] = []
    harbor_signals: list[int] = []

    def signal_harbor(_path, signum):
        """Note a signal sent straight to Harbor's recorded group."""
        harbor_signals.append(signum)
        return True

    monkeypatch.setattr(runner, "_status_sync", lambda _handle: handle)
    monkeypatch.setattr(
        runner._waiters, "supervisor_exited", lambda *_args: waiter_saw_exit
    )
    monkeypatch.setattr(
        "ge_core.adapters.local_runner._pid_alive", lambda _pid: pid_alive
    )
    monkeypatch.setattr(
        "ge_core.adapters.local_runner.process_start_identity", lambda _pid: current
    )
    monkeypatch.setattr("os.getpgid", lambda pid: pid)
    monkeypatch.setattr(
        "os.killpg", lambda group, _signum: supervisor_groups.append(group)
    )
    monkeypatch.setattr("ge_core.adapters.local_runner.signal_runtime", signal_harbor)
    ticks = iter([0.0, 7.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks))

    assert runner._cancel_sync(handle).status is RunStatus.RUNNING

    assert supervisor_groups == supervisor
    assert harbor_signals == [signal.SIGTERM] * direct


def test_a_reused_pid_does_not_keep_a_cancelled_job_running(tmp_path, monkeypatch):
    """The process now holding a dead supervisor's pid settles nothing about the job."""
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    handle = RunHandle(
        job_id=uuid4(),
        status=RunStatus.RUNNING,
        external_ref="4242",
        supervisor_start_identity="boot:1",
    )
    job = runner.job_dir(handle.job_id)
    job.mkdir(parents=True)
    runner._write_handle(handle)
    (job / "cancel_requested").write_text("requested\n")
    monkeypatch.setattr("ge_core.adapters.local_runner._pid_alive", lambda _pid: True)
    monkeypatch.setattr(
        "ge_core.adapters.local_runner.process_start_identity", lambda _pid: "boot:2"
    )

    assert runner.exited(handle.job_id)
    assert runner._status_sync(handle).status is RunStatus.CANCELLED
