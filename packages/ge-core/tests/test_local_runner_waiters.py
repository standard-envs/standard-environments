"""Waiter-slot races, wake-hint start identities, and staged publication recovery."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from ge_core import harbor_runtime
from ge_core.adapters import local_runner as local_runner_mod
from ge_core.adapters import local_runner_waiters
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.harbor_runtime import (
    claim_launch_intent,
    non_zombie_group_members,
    process_start_identity,
    write_launch_intent,
)
from ge_core.ports.runner import RunHandle, RunStatus, RuntimeState
from ge_core.pytest_isolation import read_fifo_line


def _wakes(runner: LocalHarborRunner) -> asyncio.Queue[UUID]:
    """Route *runner*'s supervisor-exit callback into the returned queue."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[UUID] = asyncio.Queue()

    def wake(job_id: UUID) -> None:
        """Hand the exited job's id to the test's loop from the waiter thread."""
        loop.call_soon_threadsafe(queue.put_nowait, job_id)

    runner.on_supervisor_exit = wake
    return queue


async def test_unreadable_post_arm_identity_keeps_wake_hint_without_reaping_or_retiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An armed in-group member whose post-arm identity read returns None stays armed as
    a wake hint: exit delivers one callback with no `waitpid` or retirement."""
    runner = LocalHarborRunner(tmp_path / "runs")
    job_id = uuid4()
    job_dir = runner.job_dir(job_id)
    job_dir.mkdir(parents=True)
    gone = subprocess.Popen(["true"])
    gone.wait()
    handle = RunHandle(
        job_id=job_id, status=RunStatus.RUNNING, external_ref=str(gone.pid)
    )
    runner._write_handle(handle)

    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    ident = process_start_identity(proc.pid)
    assert ident is not None
    runtime_path = job_dir / "runtime.json"
    runtime_path.write_text(
        json.dumps(
            {
                "run_id": str(uuid4()),
                "pid": proc.pid,
                "pgid": proc.pid,
                "start_identity": ident,
            }
        )
    )
    os.chmod(runtime_path, 0o600)

    wakes = _wakes(runner)

    real_arm = local_runner_mod._arm_pid_exit_wait
    armed_once = False
    injected_none = False

    def track_arm(pid: int) -> Any:
        """Mark when the real kernel subscription has been armed for `proc.pid`."""
        nonlocal armed_once
        result = real_arm(pid)
        if pid == proc.pid and result is not None:
            armed_once = True
        return result

    def flaky_identity(pid: int) -> str | None:
        """Return None once on the post-arm identity check for `proc.pid`."""
        nonlocal injected_none
        if pid == proc.pid and armed_once and not injected_none:
            injected_none = True
            return None
        return process_start_identity(pid)

    waitpid_calls: list[int] = []
    real_waitpid = os.waitpid

    def spy_waitpid(pid: int, options: int) -> tuple[int, int]:
        """Record any `waitpid` call made for `proc.pid`."""
        if pid == proc.pid:
            waitpid_calls.append(pid)
        return real_waitpid(pid, options)

    monkeypatch.setattr(local_runner_mod, "_arm_pid_exit_wait", track_arm)
    monkeypatch.setattr(local_runner_waiters, "process_start_identity", flaky_identity)
    monkeypatch.setattr(local_runner_waiters.os, "waitpid", spy_waitpid)
    try:
        assert runner.adopt_or_exited(job_id) is False
        assert injected_none is True

        assert proc.stdin is not None
        proc.stdin.close()
        assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job_id
        assert wakes.empty()
        assert waitpid_calls == []
        assert runner._waiters.supervisor_exited(job_id, str(proc.pid)) is False
        assert runtime_path.exists()

        await asyncio.to_thread(proc.wait, 5)
        observed = await runner.status(handle)
        assert observed.status is RunStatus.FAILED
        assert not runtime_path.exists()
    finally:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


async def test_unreadable_pre_arm_identity_and_proven_mismatch_preserve_waiter_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Proven mismatch or lost membership closes its subscription without consuming
    the bare PID, and an unreadable pre-arm child identity arms a wake hint."""
    runner = LocalHarborRunner(tmp_path / "runs")
    job_id = uuid4()
    job_dir = runner.job_dir(job_id)
    job_dir.mkdir(parents=True)
    gone = subprocess.Popen(["true"])
    gone.wait()
    handle = RunHandle(
        job_id=job_id, status=RunStatus.RUNNING, external_ref=str(gone.pid)
    )
    runner._write_handle(handle)

    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    ident = process_start_identity(proc.pid)
    assert ident is not None
    runtime_path = job_dir / "runtime.json"
    runtime_path.write_text(
        json.dumps(
            {
                "run_id": str(uuid4()),
                "pid": proc.pid,
                "pgid": proc.pid,
                "start_identity": ident,
            }
        )
    )
    os.chmod(runtime_path, 0o600)

    wakes = _wakes(runner)

    real_arm = local_runner_mod._arm_pid_exit_wait
    closed_count = 0

    def wrap_arm(pid: int) -> Any:
        """Count `.close()` calls on subscriptions closed during post-arm validation."""
        armed = real_arm(pid)
        if armed is None:
            return None
        wait_exit, close_wait = armed

        def tracked_close() -> None:
            """Increment `closed_count` and close the underlying OS subscription."""
            nonlocal closed_count
            closed_count += 1
            close_wait()

        return wait_exit, tracked_close

    mode = "mismatch"
    arm_seen = False

    def controlled_arm(pid: int) -> Any:
        """Record when `wrap_arm` opens a subscription for `proc.pid`."""
        nonlocal arm_seen
        if pid == proc.pid:
            arm_seen = True
        return wrap_arm(pid)

    def controlled_identity(pid: int) -> str | None:
        """Inject post-arm mismatch first, then unreadable pre-arm identity."""
        if pid == proc.pid:
            if mode == "mismatch":
                return "other-process" if arm_seen else ident
            if mode == "pre_none":
                return None
        return process_start_identity(pid)

    def controlled_members(pgid: int) -> list[int]:
        """Simulate lost post-arm membership during the `lost` phase."""
        if mode == "lost" and arm_seen:
            return []
        return non_zombie_group_members(pgid)

    monkeypatch.setattr(local_runner_mod, "_arm_pid_exit_wait", controlled_arm)
    monkeypatch.setattr(
        local_runner_waiters, "process_start_identity", controlled_identity
    )
    monkeypatch.setattr(
        local_runner_waiters, "non_zombie_group_members", controlled_members
    )
    try:
        assert runner.adopt_or_exited(job_id) is False
        assert closed_count == 1
        assert runner._waiters._waited_runtime_pids.get(job_id) is None

        arm_seen = False
        mode = "lost"
        assert runner.adopt_or_exited(job_id) is False
        assert closed_count == 2
        assert runner._waiters._waited_runtime_pids.get(job_id) is None

        runtime_path.write_text(
            json.dumps(
                {
                    "run_id": str(uuid4()),
                    "pid": proc.pid + 999999,
                    "pgid": proc.pid + 999999,
                    "start_identity": "gone-leader",
                }
            )
        )
        os.chmod(runtime_path, 0o600)
        monkeypatch.setattr(
            local_runner_waiters,
            "non_zombie_group_members",
            lambda _pgid: [proc.pid] if proc.poll() is None else [],
        )
        arm_seen = False
        mode = "pre_none"
        assert runner._waiters._arm_runtime_member_waiter(runner, job_id) == (
            True,
            None,
        )
        assert proc.stdin is not None
        proc.stdin.close()
        assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job_id
        await asyncio.to_thread(proc.wait, 5)
    finally:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


async def test_supervisor_exit_survives_concurrent_runtime_waiter_registration(
    tmp_path: Path,
) -> None:
    """Pausing a supervisor wait after kernel exit while a runtime waiter arms still
    records `supervisor_exited` and delivers a separate wake on the runtime's exit."""
    runner = LocalHarborRunner(tmp_path / "runs")
    job_id = uuid4()
    job_dir = runner.job_dir(job_id)
    job_dir.mkdir(parents=True)

    sup_proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    rt_proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    rt_ident = process_start_identity(rt_proc.pid)
    assert rt_ident is not None
    handle = RunHandle(
        job_id=job_id, status=RunStatus.RUNNING, external_ref=str(sup_proc.pid)
    )
    runner._write_handle(handle)
    runtime_path = job_dir / "runtime.json"
    runtime_path.write_text(
        json.dumps(
            {
                "run_id": str(uuid4()),
                "pid": rt_proc.pid,
                "pgid": rt_proc.pid,
                "start_identity": rt_ident,
            }
        )
    )
    os.chmod(runtime_path, 0o600)

    wakes = _wakes(runner)

    sup_reaped = threading.Event()
    release_sup = threading.Event()
    real_wait = sup_proc.wait

    def paused_wait(timeout: float | None = None) -> int:
        """Pause `await_launched` right after `sup_proc.wait()` finishes."""
        rc = real_wait(timeout=timeout)
        sup_reaped.set()
        release_sup.wait(timeout=5)
        return rc

    sup_proc.wait = paused_wait  # type: ignore[method-assign]
    try:
        runner._waiters.watch_launched_supervisor(runner, sup_proc, job_id)
        assert sup_proc.stdin is not None
        sup_proc.stdin.close()
        assert await asyncio.to_thread(sup_reaped.wait, 5)

        state, _ = await asyncio.to_thread(
            runner._watch_surviving_runtime, job_id, supervisor_exited=True
        )
        assert state is RuntimeState.ACTIVE

        release_sup.set()
        assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job_id
        assert runner._waiters.supervisor_exited(job_id, str(sup_proc.pid)) is True

        assert rt_proc.stdin is not None
        rt_proc.stdin.close()
        await asyncio.to_thread(rt_proc.wait, 5)
        assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job_id
    finally:
        release_sup.set()
        for p in (sup_proc, rt_proc):
            if p.stdin is not None and not p.stdin.closed:
                p.stdin.close()
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)


async def test_sigkilled_staged_runtime_publication_recovers_from_flock_handoff(
    tmp_path: Path,
) -> None:
    """SIGKILLing the runtime writer at rename wakes recovery via the launch flock and
    revokes the nonce; letting the wrapper win adopts and watches the live runtime."""
    pause_script = (
        "import os, pathlib, sys\n"
        "from ge_core import harbor_runtime\n"
        "ready_path = pathlib.Path(sys.argv[1])\n"
        "real_replace = harbor_runtime.os.replace\n"
        "def hooked_replace(src, dst):\n"
        "    if '.tmp' in str(src):\n"
        "        ready_path.write_text('staged\\n')\n"
        "        sys.stdin.readline()\n"
        "    return real_replace(src, dst)\n"
        "harbor_runtime.os.replace = hooked_replace\n"
        "sys.argv = ['harbor_runtime', *sys.argv[2:]]\n"
        "raise SystemExit(harbor_runtime.main())\n"
    )

    runner = LocalHarborRunner(tmp_path / "runs")
    wakes = _wakes(runner)
    gone = subprocess.Popen(["true"])
    gone.wait()

    # Case 1: SIGKILL writer right before rename while status() observes staged file.
    job1 = uuid4()
    dir1 = runner.job_dir(job1)
    dir1.mkdir(parents=True)
    handle1 = RunHandle(
        job_id=job1, status=RunStatus.RUNNING, external_ref=str(gone.pid)
    )
    runner._write_handle(handle1)
    rt1 = dir1 / "runtime.json"
    run1 = str(uuid4())
    write_launch_intent(rt1, run1)
    fifo1 = tmp_path / "stage1.fifo"
    os.mkfifo(fifo1)
    writer1 = subprocess.Popen(
        [
            sys.executable,
            "-c",
            pause_script,
            str(fifo1),
            "--runtime-state",
            str(rt1),
            "--run-id",
            run1,
            "--harbor-bin",
            sys.executable,
            "--",
            "-c",
            "import sys; sys.stdin.read()",
        ],
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert (await read_fifo_line(fifo1)).strip() == "staged"
        during = await runner.status(handle1)
        assert during.status is RunStatus.RUNNING

        os.kill(writer1.pid, signal.SIGKILL)
        await asyncio.to_thread(writer1.wait, 5)
        assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job1
        assert claim_launch_intent(rt1, run1) is False
        assert list(dir1.glob(".runtime.json.*.tmp")) == []
        after = await runner.status(handle1)
        assert after.status is RunStatus.FAILED
    finally:
        if writer1.stdin is not None and not writer1.stdin.closed:
            writer1.stdin.close()
        if writer1.poll() is None:
            writer1.kill()
            writer1.wait(timeout=5)

    # Case 2 (control): let the wrapper win rename and exec; live runtime is watched.
    job2 = uuid4()
    dir2 = runner.job_dir(job2)
    dir2.mkdir(parents=True)
    handle2 = RunHandle(
        job_id=job2, status=RunStatus.RUNNING, external_ref=str(gone.pid)
    )
    runner._write_handle(handle2)
    rt2 = dir2 / "runtime.json"
    run2 = str(uuid4())
    write_launch_intent(rt2, run2)
    fifo2 = tmp_path / "stage2.fifo"
    os.mkfifo(fifo2)
    writer2 = subprocess.Popen(
        [
            sys.executable,
            "-c",
            pause_script,
            str(fifo2),
            "--runtime-state",
            str(rt2),
            "--run-id",
            run2,
            "--harbor-bin",
            sys.executable,
            "--",
            "-c",
            "import sys; sys.stdin.read()",
        ],
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert (await read_fifo_line(fifo2)).strip() == "staged"
        assert (await runner.status(handle2)).status is RunStatus.RUNNING
        assert writer2.stdin is not None
        writer2.stdin.write(b"proceed\n")
        writer2.stdin.flush()
        assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job2

        writer2.stdin.close()
        await asyncio.to_thread(writer2.wait, 5)
        assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job2
        assert (await runner.status(handle2)).status is RunStatus.FAILED
    finally:
        if writer2.stdin is not None and not writer2.stdin.closed:
            writer2.stdin.close()
        if writer2.poll() is None:
            writer2.kill()
            writer2.wait(timeout=5)


def _stage(job_dir: Path, nonce: str) -> Path:
    """Create the owner-only staged runtime record a writer left behind for *nonce*."""
    staged = job_dir / f".runtime.json.{nonce}.tmp"
    record = {"run_id": nonce, "pid": 999999, "pgid": 999999, "start_identity": "x"}
    staged.write_text(json.dumps(record))
    staged.chmod(0o600)
    return staged


def _job_with_staged_launch(runner: LocalHarborRunner) -> tuple[UUID, Path, str]:
    """A job whose supervisor is gone, with its launch intent and staged publication."""
    job_id = uuid4()
    job_dir = runner.job_dir(job_id)
    job_dir.mkdir(parents=True)
    gone = subprocess.Popen(["true"])
    gone.wait()
    runner._write_handle(
        RunHandle(job_id=job_id, status=RunStatus.RUNNING, external_ref=str(gone.pid))
    )
    nonce = str(uuid4())
    write_launch_intent(job_dir / "runtime.json", nonce)
    _stage(job_dir, nonce)
    return job_id, job_dir, nonce


def _assert_intent_deadline(
    runner: LocalHarborRunner,
    state: RuntimeState,
    look_at: datetime | None,
    before: datetime,
    after: datetime,
) -> None:
    """The look left the relaunch's intent unclaimed and armed that intent's expiry,
    which a call from *before* to *after* puts one timeout past its write."""
    timeout = timedelta(seconds=runner._launch_intent_timeout_seconds)
    rounding = timedelta(milliseconds=1)
    assert state is RuntimeState.UNKNOWN
    assert look_at is not None
    assert before + timeout - rounding <= look_at <= after + timeout + rounding


def _bookkeeping_size(waiters: local_runner_waiters.LocalSupervisorWaiters) -> int:
    """Entries across every per-job map and set the waiters keep."""
    return sum(len(v) for v in vars(waiters).values() if isinstance(v, (dict, set)))


async def test_stale_publication_waiter_leaves_a_newer_launchs_files(
    tmp_path: Path,
) -> None:
    """A waiter parked on the launch lock for launch A, released after A retired and B
    staged its publication, removes nothing of B's and still asks for a fresh look."""
    runner = LocalHarborRunner(tmp_path / "runs")
    wakes = _wakes(runner)
    job_id, job_dir, run_a = _job_with_staged_launch(runner)
    runtime_path = job_dir / "runtime.json"
    run_b = str(uuid4())
    scratch = tmp_path / "launch-b"
    scratch.mkdir()
    write_launch_intent(scratch / "runtime.json", run_b)
    intent_b = (scratch / "runtime.json").read_bytes()

    lock_fd = os.open(job_dir / ".runtime.json.launch.lock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        state, _ = await asyncio.to_thread(
            runner._watch_surviving_runtime, job_id, supervisor_exited=True
        )
        assert state is RuntimeState.UNKNOWN
        runner._waiters.clear_job(job_id)
        (job_dir / f".runtime.json.{run_a}.tmp").unlink()
        runtime_path.write_bytes(intent_b)
        staged_b = _stage(job_dir, run_b)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job_id
    assert staged_b.exists()
    assert runtime_path.read_bytes() == intent_b


async def test_interrupted_stage_cleanup_finishes_on_the_next_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash between revoking a launch and removing its stage leaves the next look
    able to finish: the stage goes and the runtime reads INACTIVE."""
    runner = LocalHarborRunner(tmp_path / "runs")
    job_id, job_dir, _ = _job_with_staged_launch(runner)
    real_unlink = harbor_runtime._unlink_durable

    def interrupted(path: Path) -> None:
        """Fail the staged file's removal as a crash between the two writes would."""
        if path.suffix == ".tmp":
            raise OSError("interrupted")
        real_unlink(path)

    monkeypatch.setattr(harbor_runtime, "_unlink_durable", interrupted)
    with pytest.raises(OSError, match="interrupted"):
        await asyncio.to_thread(
            runner._watch_surviving_runtime, job_id, supervisor_exited=True
        )
    monkeypatch.setattr(harbor_runtime, "_unlink_durable", real_unlink)

    state, _ = await asyncio.to_thread(
        runner._watch_surviving_runtime, job_id, supervisor_exited=True
    )
    assert list(job_dir.glob(".runtime.json.*.tmp")) == []
    assert state is RuntimeState.INACTIVE


@pytest.mark.parametrize("keep_intent", [True, False])
async def test_stage_with_no_matching_revocation_stays_blocked(
    tmp_path: Path, keep_intent: bool
) -> None:
    """A staged record whose nonce matches neither the launch intent nor a revoked
    intent is never removed, so the runtime stays UNKNOWN."""
    runner = LocalHarborRunner(tmp_path / "runs")
    job_id, job_dir, nonce = _job_with_staged_launch(runner)
    other = str(uuid4())
    (job_dir / f".runtime.json.{nonce}.tmp").rename(
        job_dir / f".runtime.json.{other}.tmp"
    )
    if not keep_intent:
        (job_dir / "runtime.json").unlink()

    state, _ = await asyncio.to_thread(
        runner._watch_surviving_runtime, job_id, supervisor_exited=True
    )
    assert state is RuntimeState.UNKNOWN
    assert (job_dir / f".runtime.json.{other}.tmp").exists()
    assert (job_dir / "runtime.json").exists() is keep_intent


async def test_retiring_a_relaunched_job_leaves_no_bookkeeping_and_fences_old_exit(
    tmp_path: Path,
) -> None:
    """Retiring a job launched twice returns every per-job map to its starting size,
    and the first launch's late exit cannot mark the second launch's supervisor gone."""
    runner = LocalHarborRunner(tmp_path / "runs")
    wakes = _wakes(runner)
    waiters = runner._waiters
    job_id = uuid4()
    initial = _bookkeeping_size(waiters)
    first, second = (
        subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        for _ in range(2)
    )
    try:
        waiters.watch_launched_supervisor(runner, first, job_id)
        waiters.clear_job(job_id)
        waiters.watch_launched_supervisor(runner, second, job_id)

        assert first.stdin is not None and second.stdin is not None
        first.stdin.close()
        assert await asyncio.wait_for(wakes.get(), timeout=5.0) == job_id
        assert waiters.supervisor_exited(job_id, str(first.pid)) is False
        assert waiters.watched_supervisors[job_id] == second.pid

        second.stdin.close()
        assert await asyncio.wait_for(wakes.get(), timeout=5.0) == job_id
        assert waiters.supervisor_exited(job_id, str(second.pid)) is True
        waiters.clear_job(job_id)
        assert _bookkeeping_size(waiters) == initial
    finally:
        for p in (first, second):
            if p.stdin is not None and not p.stdin.closed:
                p.stdin.close()
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)


async def test_publication_waiter_leaves_a_relaunchs_intent_published_before_its_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Launch A's flock waiter, probing after A's stage is revoked and launch B wrote
    its intent but before B's supervisor exists, leaves B's intent in place."""
    runner = LocalHarborRunner(tmp_path / "runs")
    wakes = _wakes(runner)
    job_id, job_dir, _ = _job_with_staged_launch(runner)
    runtime_path = job_dir / "runtime.json"
    run_b = str(uuid4())
    real_recover = local_runner_waiters.recover_staged_publication_blocking

    def recover_then_relaunch(path: Path, nonce: str | None) -> None:
        """Revoke A's stage, then publish B's intent as `_submit_sync` does before
        Popen, so B's launch epoch does not exist yet."""
        real_recover(path, nonce)
        write_launch_intent(path, run_b)

    monkeypatch.setattr(
        local_runner_waiters,
        "recover_staged_publication_blocking",
        recover_then_relaunch,
    )
    lock_fd = os.open(job_dir / ".runtime.json.launch.lock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        state, _ = await asyncio.to_thread(
            runner._watch_surviving_runtime, job_id, supervisor_exited=True
        )
        assert state is RuntimeState.UNKNOWN
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job_id
    assert harbor_runtime._intent_run_id(runtime_path) == run_b


async def test_adoption_closes_its_exit_handle_when_the_post_arm_check_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adopting a supervisor whose exit check raises after its kernel exit handle was
    opened closes that handle and registers no waiter before the error propagates."""
    runner = LocalHarborRunner(tmp_path / "runs")
    _wakes(runner)
    job_id = uuid4()
    runner.job_dir(job_id).mkdir(parents=True)
    runner._write_handle(
        RunHandle(
            job_id=job_id, status=RunStatus.RUNNING, external_ref=str(os.getpid())
        )
    )
    closed: list[int] = []

    def arm(pid: int) -> tuple[Any, Any]:
        """Open a stand-in exit handle whose close is recorded."""
        return (lambda: None), (lambda: closed.append(pid))

    def unreadable(_job_id: UUID) -> bool:
        """Fail the post-arm exit check as a replaced or corrupt handle does."""
        raise ValueError("durable handle replaced")

    monkeypatch.setattr(local_runner_mod, "_arm_pid_exit_wait", arm)
    monkeypatch.setattr(runner, "exited", unreadable)

    with pytest.raises(ValueError, match="durable handle replaced"):
        await asyncio.to_thread(runner.adopt_or_exited, job_id)
    assert closed == [os.getpid()]
    assert job_id not in runner._waiters.watched_supervisors


async def test_non_blocking_recovery_leaves_a_relaunchs_intent_published_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A look that recovers launch A's stage without waiting, then re-probes after
    launch B wrote its intent, leaves B's intent in place."""
    runner = LocalHarborRunner(tmp_path / "runs")
    _wakes(runner)
    job_id, job_dir, _ = _job_with_staged_launch(runner)
    runtime_path = job_dir / "runtime.json"
    run_b = str(uuid4())
    real_recover = local_runner_waiters.try_recover_staged_publication

    def recover_then_relaunch(path: Path, nonce: str | None) -> bool:
        """Revoke A's stage, then publish B's intent as `_submit_sync` does before
        Popen, so B's launch epoch does not exist yet."""
        recovered = real_recover(path, nonce)
        write_launch_intent(path, run_b)
        return recovered

    monkeypatch.setattr(
        local_runner_waiters, "try_recover_staged_publication", recover_then_relaunch
    )
    before = datetime.now(UTC)
    state, look_at = await asyncio.to_thread(
        runner._watch_surviving_runtime, job_id, supervisor_exited=True
    )
    after = datetime.now(UTC)

    assert harbor_runtime._intent_run_id(runtime_path) == run_b
    _assert_intent_deadline(runner, state, look_at, before, after)


async def test_a_look_whose_stage_another_look_cleared_leaves_a_relaunchs_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A look that saw A's stage, which another look recovered before this look read
    its nonce, leaves launch B's intent published in between in place."""
    runner = LocalHarborRunner(tmp_path / "runs")
    _wakes(runner)
    job_id, job_dir, _ = _job_with_staged_launch(runner)
    runtime_path = job_dir / "runtime.json"
    run_b = str(uuid4())
    real_observe = local_runner_waiters.observed_stage_nonce

    def cleared_then_relaunched(path: Path) -> str | None:
        """Another look recovers A's stage and B publishes its intent before this
        look reads the stage nonce, which is then gone."""
        harbor_runtime.try_recover_staged_publication(path, real_observe(path))
        write_launch_intent(path, run_b)
        return real_observe(path)

    monkeypatch.setattr(
        local_runner_waiters, "observed_stage_nonce", cleared_then_relaunched
    )
    before = datetime.now(UTC)
    state, look_at = await asyncio.to_thread(
        runner._watch_surviving_runtime, job_id, supervisor_exited=True
    )
    after = datetime.now(UTC)

    assert harbor_runtime._intent_run_id(runtime_path) == run_b
    _assert_intent_deadline(runner, state, look_at, before, after)


async def test_publication_waiter_without_a_stage_nonce_leaves_a_relaunchs_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A flock waiter armed while no single valid stage existed, probing after the
    stages are gone and launch B wrote its intent, leaves B's intent in place."""
    runner = LocalHarborRunner(tmp_path / "runs")
    wakes = _wakes(runner)
    job_id, job_dir, _ = _job_with_staged_launch(runner)
    runtime_path = job_dir / "runtime.json"
    (job_dir / ".runtime.json.unreadable.tmp").write_text("{")
    run_b = str(uuid4())
    real_recover = local_runner_waiters.recover_staged_publication_blocking

    def stages_gone_then_relaunch(path: Path, nonce: str | None) -> None:
        """Recover with the observed nonce, drop the stages as their writer does on
        failure, then publish B's intent as `_submit_sync` does before Popen."""
        real_recover(path, nonce)
        for staged in job_dir.glob(".runtime.json.*.tmp"):
            staged.unlink()
        write_launch_intent(path, run_b)

    monkeypatch.setattr(
        local_runner_waiters,
        "recover_staged_publication_blocking",
        stages_gone_then_relaunch,
    )
    lock_fd = os.open(job_dir / ".runtime.json.launch.lock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        state, _ = await asyncio.to_thread(
            runner._watch_surviving_runtime, job_id, supervisor_exited=True
        )
        assert state is RuntimeState.UNKNOWN
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job_id
    assert harbor_runtime._intent_run_id(runtime_path) == run_b


async def test_a_look_whose_stage_commits_before_its_nonce_read_watches_the_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A look that saw a stage which commits before the look reads its nonce finds
    the published runtime live and arms the waiter that reports its exit."""
    commit_script = (
        "import os, pathlib, sys\n"
        "from ge_core import harbor_runtime\n"
        "ready_path = pathlib.Path(sys.argv[1])\n"
        "real_replace = harbor_runtime.os.replace\n"
        "real_execv = harbor_runtime.os.execv\n"
        "def hooked_replace(src, dst):\n"
        "    if '.tmp' in str(src):\n"
        "        ready_path.write_text('staged\\n')\n"
        "        sys.stdin.readline()\n"
        "    return real_replace(src, dst)\n"
        "def hooked_execv(path, argv):\n"
        "    sys.stdout.write('committed\\n')\n"
        "    sys.stdout.flush()\n"
        "    return real_execv(path, argv)\n"
        "harbor_runtime.os.replace = hooked_replace\n"
        "harbor_runtime.os.execv = hooked_execv\n"
        "sys.argv = ['harbor_runtime', *sys.argv[2:]]\n"
        "raise SystemExit(harbor_runtime.main())\n"
    )
    runner = LocalHarborRunner(tmp_path / "runs")
    wakes = _wakes(runner)
    gone = subprocess.Popen(["true"])
    gone.wait()
    job_id = uuid4()
    job_dir = runner.job_dir(job_id)
    job_dir.mkdir(parents=True)
    runner._write_handle(
        RunHandle(job_id=job_id, status=RunStatus.RUNNING, external_ref=str(gone.pid))
    )
    runtime_path = job_dir / "runtime.json"
    run_id = str(uuid4())
    write_launch_intent(runtime_path, run_id)
    fifo = tmp_path / "stage.fifo"
    os.mkfifo(fifo)
    writer = subprocess.Popen(
        [
            sys.executable,
            "-c",
            commit_script,
            str(fifo),
            "--runtime-state",
            str(runtime_path),
            "--run-id",
            run_id,
            "--harbor-bin",
            sys.executable,
            "--",
            "-c",
            "import sys; sys.stdin.read()",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    real_observe = local_runner_waiters.observed_stage_nonce

    def committed_first(path: Path) -> str | None:
        """The paused writer commits its stage, and releases the launch lock, before
        this look reads the stage nonce, which is then gone."""
        assert writer.stdin is not None and writer.stdout is not None
        writer.stdin.write(b"proceed\n")
        writer.stdin.flush()
        assert writer.stdout.readline() == b"committed\n"
        return real_observe(path)

    monkeypatch.setattr(local_runner_waiters, "observed_stage_nonce", committed_first)
    try:
        assert (await read_fifo_line(fifo)).strip() == "staged"
        watched = await asyncio.to_thread(
            runner._watch_surviving_runtime, job_id, supervisor_exited=True
        )
        assert watched == (RuntimeState.ACTIVE, None)
        assert wakes.empty()

        assert writer.stdin is not None
        writer.stdin.close()
        await asyncio.to_thread(writer.wait, 5)
        assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job_id
    finally:
        if writer.stdin is not None and not writer.stdin.closed:
            writer.stdin.close()
        if writer.poll() is None:
            writer.kill()
            writer.wait(timeout=5)
        if writer.stdout is not None:
            writer.stdout.close()


# Review finding shown invalid (PR 2702 r3): no repo rule caps a test file's
# length, and these cases share this module's waiter helpers;
# test_local_runner.py beside it runs 5,064 lines.


def _dead_pid() -> int:
    """A pid no process holds, above Linux's largest pid_max (2**22) and macOS's 99,998;
    a reaped child's number can be reused before the test probes it (PR 2702 r3)."""
    return 2**22 + 1


def _relaunch(
    runner: LocalHarborRunner, *, old_pid: int | None, old_nonce: str | None
) -> tuple[UUID, Path, str]:
    """Leave launch A's RUNNING handle (if *old_pid*) and publish launch B's intent
    from this process, as `_submit_sync` does before Popen."""
    job_id = uuid4()
    runner.job_dir(job_id).mkdir(parents=True)
    if old_pid is not None:
        runner._write_handle(
            RunHandle(
                job_id=job_id,
                status=RunStatus.RUNNING,
                external_ref=str(old_pid),
                launch_nonce=old_nonce,
            )
        )
    runtime_path = runner.job_dir(job_id) / "runtime.json"
    run_b = str(uuid4())
    write_launch_intent(runtime_path, run_b)
    return job_id, runtime_path, run_b


@pytest.mark.parametrize("old_pid", [None, "reaped"], ids=["first", "relaunch"])
async def test_start_pass_leaves_an_intent_this_worker_just_published(
    tmp_path: Path, old_pid: str | None
) -> None:
    """The start pass's exit proof belongs to the handle's launch, so it leaves
    launch B's intent whether no handle or A's dead handle is on disk."""
    runner = LocalHarborRunner(tmp_path / "runs")
    _wakes(runner)
    job_id, runtime_path, run_b = _relaunch(
        runner,
        old_pid=_dead_pid() if old_pid else None,
        old_nonce=str(uuid4()),
    )

    await asyncio.to_thread(runner.adopt_or_exited, job_id)

    assert harbor_runtime._intent_run_id(runtime_path) == run_b


async def test_status_after_a_recorded_exit_leaves_a_relaunchs_intent(
    tmp_path: Path,
) -> None:
    """A status look holding launch A's reaped exit leaves launch B's intent."""
    runner = LocalHarborRunner(tmp_path / "runs")
    _wakes(runner)
    process = subprocess.Popen(["true"])
    job_id, runtime_path, run_b = _relaunch(
        runner, old_pid=process.pid, old_nonce=str(uuid4())
    )
    await asyncio.to_thread(runner._await_supervisor, process, job_id)
    handle = runner.read_handle(job_id)
    assert handle is not None

    await asyncio.to_thread(runner._status_sync, handle)

    assert harbor_runtime._intent_run_id(runtime_path) == run_b


def _land_relaunch(runner: LocalHarborRunner, job_id: UUID, runtime_path: Path) -> str:
    """Write launch B's handle and intent, as a relaunch does after an exit proof."""
    run_b = str(uuid4())
    write_launch_intent(runtime_path, run_b)
    runner._write_handle(
        RunHandle(
            job_id=job_id,
            status=RunStatus.RUNNING,
            external_ref=str(os.getpid()),
            launch_nonce=run_b,
        )
    )
    return run_b


def test_reaper_proof_for_a_leaves_a_relaunch_written_after_it(tmp_path: Path) -> None:
    """A status look holding A's reaped exit leaves B's intent when B's handle landed
    after the proof (PR 2702 r1)."""
    runner = LocalHarborRunner(tmp_path / "runs")
    job_id, runtime_path, _ = _relaunch(
        runner, old_pid=_dead_pid(), old_nonce=str(uuid4())
    )
    handle_a = runner.read_handle(job_id)
    assert handle_a is not None
    run_b = _land_relaunch(runner, job_id, runtime_path)

    seen = runner._status_sync(handle_a, supervisor_exited=True)

    assert harbor_runtime._intent_run_id(runtime_path) == run_b
    assert seen.status is RunStatus.RUNNING


async def test_start_pass_proof_for_a_leaves_a_relaunch_written_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The start pass's exit proof for A leaves B's intent when B's handle landed just
    after A's exit was recorded (PR 2702 r1)."""
    runner = LocalHarborRunner(tmp_path / "runs")
    _wakes(runner)
    job_id, runtime_path, _ = _relaunch(
        runner, old_pid=_dead_pid(), old_nonce=str(uuid4())
    )
    landed: list[str] = []

    def arm_then_relaunch() -> Callable[[int], None]:
        """An exit waiter that finds A gone, as B's relaunch lands."""
        return lambda _pid: landed.append(_land_relaunch(runner, job_id, runtime_path))

    monkeypatch.setattr(runner._waiters, "_arm_wait", arm_then_relaunch)

    await asyncio.to_thread(runner.adopt_or_exited, job_id)

    assert harbor_runtime._intent_run_id(runtime_path) == landed[0]


def test_dead_handle_check_leaves_a_relaunchs_intent(tmp_path: Path) -> None:
    """The dead-supervisor check on A's stale handle leaves launch B's intent."""
    runner = LocalHarborRunner(tmp_path / "runs")
    job_id, runtime_path, run_b = _relaunch(
        runner, old_pid=_dead_pid(), old_nonce=str(uuid4())
    )

    assert runner._runtime_state_sync(job_id) is RuntimeState.UNKNOWN
    assert harbor_runtime._intent_run_id(runtime_path) == run_b


@pytest.mark.parametrize("exit_proof", [False, True], ids=["dead-pid", "reaped"])
def test_own_launchs_unclaimed_intent_is_still_retired_at_once(
    tmp_path: Path, exit_proof: bool
) -> None:
    """A supervisor that died before claiming the nonce its handle names has its
    intent retired at once, with or without the reaper's exit proof."""
    runner = LocalHarborRunner(tmp_path / "runs")
    job_id, runtime_path, run_b = _relaunch(runner, old_pid=None, old_nonce=None)
    own = RunHandle(
        job_id=job_id,
        status=RunStatus.RUNNING,
        external_ref=str(_dead_pid()),
        launch_nonce=run_b,
    )
    runner._write_handle(own)

    if exit_proof:
        seen = runner._status_sync(own, supervisor_exited=True)
        assert seen.status is RunStatus.FAILED
        assert seen.error == "harbor process disappeared without an exit code"
    else:
        assert runner._runtime_state_sync(job_id) is RuntimeState.INACTIVE

    assert not runtime_path.exists()


def test_handle_without_a_launch_nonce_retires_nothing_at_once(
    tmp_path: Path,
) -> None:
    """A handle written before launch nonces were recorded retires nothing at once,
    so the run stays unresolved while the intent's owner lives."""
    runner = LocalHarborRunner(tmp_path / "runs")
    job_id, runtime_path, run_b = _relaunch(runner, old_pid=_dead_pid(), old_nonce=None)
    old = runner.read_handle(job_id)
    assert old is not None

    seen = runner._status_sync(old, supervisor_exited=True)

    assert harbor_runtime._intent_run_id(runtime_path) == run_b
    assert seen.status is RunStatus.RUNNING


def test_handle_files_load_across_the_launch_nonce_change(tmp_path: Path) -> None:
    """A handle without `launch_nonce` loads with None, and one carrying a field
    this code does not know still loads, as the released reader needs."""
    # Review finding declined (local-start-pass-intent): this pins the handle file
    # contract across the deploy, not the retire; it fails if the field turns required
    # or extras are forbidden, and the own-launch and relaunch tests hold the retire.
    runner = LocalHarborRunner(tmp_path / "runs")
    job_id = uuid4()
    runner.job_dir(job_id).mkdir(parents=True)
    runner._write_handle(
        RunHandle(job_id=job_id, status=RunStatus.RUNNING, external_ref="4242")
    )
    path = runner._handle_path(job_id)
    payload = json.loads(path.read_text())
    payload.pop("launch_nonce", None)
    path.write_text(json.dumps(payload))
    older = runner.read_handle(job_id)
    assert older is not None and older.launch_nonce is None

    payload["field_from_a_later_release"] = "x"
    path.write_text(json.dumps(payload))
    newer = runner.read_handle(job_id)
    assert newer is not None and newer.external_ref == "4242"
