"""Waiter-slot races, wake-hint start identities, and staged publication recovery."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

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

    loop = asyncio.get_running_loop()
    wakes: asyncio.Queue[UUID] = asyncio.Queue()
    runner.on_supervisor_exit = lambda jid: loop.call_soon_threadsafe(
        wakes.put_nowait, jid
    )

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

    loop = asyncio.get_running_loop()
    wakes: asyncio.Queue[UUID] = asyncio.Queue()
    runner.on_supervisor_exit = lambda jid: loop.call_soon_threadsafe(
        wakes.put_nowait, jid
    )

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

    loop = asyncio.get_running_loop()
    wakes: asyncio.Queue[UUID] = asyncio.Queue()
    runner.on_supervisor_exit = lambda jid: loop.call_soon_threadsafe(
        wakes.put_nowait, jid
    )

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
    loop = asyncio.get_running_loop()
    wakes: asyncio.Queue[UUID] = asyncio.Queue()
    runner.on_supervisor_exit = lambda jid: loop.call_soon_threadsafe(
        wakes.put_nowait, jid
    )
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
        assert (await asyncio.to_thread(fifo1.read_text)).strip() == "staged"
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
        assert (await asyncio.to_thread(fifo2.read_text)).strip() == "staged"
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
