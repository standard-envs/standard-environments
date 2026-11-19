"""OS-level exit waiters, runtime-group adoption, and zombie/selector invariants."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from ge_core.adapters import local_runner as local_runner_mod
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.harbor_runtime import runtime_state
from ge_core.ports.runner import RunHandle, RunStatus, RuntimeState


def test_linux_pidfd_closes_descriptor_when_selector_creation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If `DefaultSelector()` raises after `pidfd_open`, the opened pidfd is closed."""
    from ge_core.adapters import local_runner_waiters

    closed: list[int] = []

    def fail_selector() -> Any:
        """Simulate `EMFILE` when opening the selector's epoll fd."""
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(local_runner_waiters.sys, "platform", "linux")
    monkeypatch.setattr(
        local_runner_waiters.os, "pidfd_open", lambda _pid, _flags: 4242, raising=False
    )
    monkeypatch.setattr(local_runner_waiters.os, "close", closed.append)
    monkeypatch.setattr(
        local_runner_waiters.selectors, "DefaultSelector", fail_selector
    )

    with pytest.raises(OSError, match="Too many open files"):
        local_runner_waiters.arm_pid_exit_wait(12345)

    assert closed == [4242]


def test_darwin_kqueue_closes_descriptor_when_kevent_creation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If `select.kevent()` raises after `select.kqueue()`, the kqueue fd is closed."""
    from ge_core.adapters import local_runner_waiters

    closed: list[str] = []

    class FakeKqueue:
        """Stand-in kqueue tracking `.close()`."""

        def close(self) -> None:
            """Record closing the kqueue descriptor."""
            closed.append("kq")

    def fail_kevent(*_args: Any, **_kwargs: Any) -> Any:
        """Simulate `OverflowError` during kevent construction."""
        raise OverflowError("signed integer is greater than maximum")

    monkeypatch.setattr(local_runner_waiters.sys, "platform", "darwin")
    monkeypatch.setattr(
        local_runner_waiters.select, "kqueue", FakeKqueue, raising=False
    )
    monkeypatch.setattr(
        local_runner_waiters.select, "kevent", fail_kevent, raising=False
    )

    with pytest.raises(OverflowError, match="greater than maximum"):
        local_runner_waiters.arm_pid_exit_wait(12345)

    assert closed == ["kq"]


async def test_wait_exit_failure_wakes_job_and_allows_rearming_live_runtime_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If `wait_exit()` raises on a waiter thread, `on_supervisor_exit` still fires and
    the live runtime PID is un-marked so the next status check re-arms it."""
    from ge_core.harbor_runtime import process_start_identity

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

    def notify_wake(jid: UUID) -> None:
        """Forward waiter wakes onto the test event loop."""
        loop.call_soon_threadsafe(wakes.put_nowait, jid)

    runner.on_supervisor_exit = notify_wake
    real_arm = local_runner_mod._arm_pid_exit_wait
    calls = 0

    def flaky_arm(pid: int) -> Any:
        """Return a broken `wait_exit` once, then delegate to the real subscription."""
        nonlocal calls
        calls += 1
        if calls == 1:
            closed_once: list[int] = []

            def broken_wait() -> None:
                """Raise an unexpected OS error from the waiter call."""
                raise OSError(errno.EBADF, "bad file descriptor")

            return broken_wait, lambda: closed_once.append(pid)
        return real_arm(pid)

    monkeypatch.setattr(local_runner_mod, "_arm_pid_exit_wait", flaky_arm)
    try:
        assert (await runner.status(handle)).status is RunStatus.RUNNING
        assert await asyncio.wait_for(wakes.get(), timeout=1.0) == job_id

        assert (await runner.status(handle)).status is RunStatus.RUNNING
        assert calls == 2

        assert proc.stdin is not None
        proc.stdin.close()
        await asyncio.to_thread(proc.wait, 5)
        assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job_id
        assert (await runner.status(handle)).status is RunStatus.FAILED
    finally:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


async def test_zombie_only_runtime_group_is_inactive_immediately_without_polling(
    tmp_path: Path,
) -> None:
    """A runtime group whose only remaining members are zombies (`Z`) has already
    completed in the kernel and reports `INACTIVE` / `FAILED` with zero waiters."""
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
    runtime_path = job_dir / "runtime.json"

    holder_code = (
        "import os, sys\n"
        "from ge_core.harbor_runtime import process_start_identity\n"
        "r, w = os.pipe()\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    os.close(r)\n"
        "    os.setsid()\n"
        "    ident = process_start_identity(os.getpid())\n"
        "    os.write(w, f'{os.getpid()}\\t{ident}\\n'.encode())\n"
        "    os.close(w)\n"
        "    os._exit(0)\n"
        "os.close(w)\n"
        "sys.stdout.write(os.read(r, 512).decode())\n"
        "sys.stdout.flush()\n"
        "os.close(r)\n"
        "sys.stdin.read()\n"
        "os.waitpid(pid, 0)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    wakes: list[UUID] = []
    runner.on_supervisor_exit = wakes.append
    try:
        assert holder.stdout is not None
        zombie_line = (await asyncio.to_thread(holder.stdout.readline)).strip()
        zombie_pid_str, zombie_ident = zombie_line.split("\t", 1)
        zombie_pid = int(zombie_pid_str)
        armed = local_runner_mod._arm_pid_exit_wait(zombie_pid)
        if armed is not None:
            wait_exit, close_wait = armed
            try:
                await asyncio.to_thread(wait_exit)
            finally:
                close_wait()

        runtime_path.write_text(
            json.dumps(
                {
                    "run_id": str(uuid4()),
                    "pid": zombie_pid,
                    "pgid": zombie_pid,
                    "start_identity": zombie_ident,
                }
            )
        )
        os.chmod(runtime_path, 0o600)

        assert runtime_state(runtime_path) is RuntimeState.INACTIVE
        assert runner.adopt_or_exited(job_id) is True
        observed = await runner.status(handle)
        assert observed.status is RunStatus.FAILED
        assert wakes == []
    finally:
        if holder.stdin is not None and not holder.stdin.closed:
            holder.stdin.close()
        if holder.poll() is None:
            holder.kill()
        holder.wait(timeout=5)


async def test_watch_surviving_runtime_is_idempotent_and_chains_across_group_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`watch_surviving_runtime` is safe to call twice on one member and chains to a
    surviving non-zombie group child when the recorded runtime leader exits first."""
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

    leader_gate = tmp_path / "leader.gate"
    child_gate = tmp_path / "child.gate"
    ready_fifo = tmp_path / "group.ready"
    reaped_fifo = tmp_path / "group.reaped"
    for fifo in (leader_gate, child_gate, ready_fifo, reaped_fifo):
        os.mkfifo(fifo)
    group_script = (
        "import os, pathlib\n"
        "from ge_core.harbor_runtime import process_start_identity\n"
        "r, w = os.pipe()\n"
        "leader = os.fork()\n"
        "if leader == 0:\n"
        "    os.close(r)\n"
        "    os.setpgid(0, 0)\n"
        "    ident = process_start_identity(os.getpid())\n"
        "    os.write(w, f'{os.getpid()}\\t{ident}\\n'.encode())\n"
        "    os.close(w)\n"
        f"    pathlib.Path({str(leader_gate)!r}).read_text()\n"
        "    os._exit(0)\n"
        "os.close(w)\n"
        "line = os.read(r, 512).decode().strip()\n"
        "os.close(r)\n"
        "leader_pid = int(line.split('\\t', 1)[0])\n"
        "cr, cw = os.pipe()\n"
        "child = os.fork()\n"
        "if child == 0:\n"
        "    os.close(cr)\n"
        "    os.setpgid(0, leader_pid)\n"
        "    os.write(cw, b'1')\n"
        "    os.close(cw)\n"
        f"    pathlib.Path({str(child_gate)!r}).read_text()\n"
        "    os._exit(0)\n"
        "os.close(cw)\n"
        "os.read(cr, 1)\n"
        "os.close(cr)\n"
        f"pathlib.Path({str(ready_fifo)!r}).write_text(f'{{line}}\\t{{child}}\\n')\n"
        "os.waitpid(leader, 0)\n"
        "os.waitpid(child, 0)\n"
        f"pathlib.Path({str(reaped_fifo)!r}).write_text('done\\n')\n"
    )
    reaper = subprocess.Popen(
        [sys.executable, "-c", group_script],
        start_new_session=True,
    )
    loop = asyncio.get_running_loop()
    wakes: asyncio.Queue[UUID] = asyncio.Queue()

    def notify_wake(jid: UUID) -> None:
        """Deliver each runtime exit callback onto the running event loop."""
        loop.call_soon_threadsafe(wakes.put_nowait, jid)

    runner.on_supervisor_exit = notify_wake
    real_arm = local_runner_mod._arm_pid_exit_wait
    armed_pids: list[int] = []

    def count_arm(pid: int) -> Any:
        """Record each kernel exit subscription opened by the runner."""
        armed_pids.append(pid)
        return real_arm(pid)

    monkeypatch.setattr(local_runner_mod, "_arm_pid_exit_wait", count_arm)
    leader_pid: int | None = None
    try:
        ready = (await asyncio.to_thread(ready_fifo.read_text)).strip()
        leader_str, ident, child_str = ready.split("\t")
        leader_pid, child_pid = int(leader_str), int(child_str)
        runtime_path = job_dir / "runtime.json"
        runtime_path.write_text(
            json.dumps(
                {
                    "run_id": str(uuid4()),
                    "pid": leader_pid,
                    "pgid": leader_pid,
                    "start_identity": ident,
                }
            )
        )
        os.chmod(runtime_path, 0o600)

        assert (await runner.status(handle)).status is RunStatus.RUNNING
        assert (await runner.status(handle)).status is RunStatus.RUNNING
        assert armed_pids == [leader_pid]

        await asyncio.to_thread(leader_gate.write_text, "exit-leader\n")
        assert await asyncio.wait_for(wakes.get(), timeout=2) == job_id

        assert (await runner.status(handle)).status is RunStatus.RUNNING
        assert (await runner.status(handle)).status is RunStatus.RUNNING
        assert armed_pids == [leader_pid, child_pid]

        await asyncio.to_thread(child_gate.write_text, "exit-child\n")
        await asyncio.to_thread(reaped_fifo.read_text)
        assert await asyncio.wait_for(wakes.get(), timeout=2) == job_id
        assert (await runner.status(handle)).status is RunStatus.FAILED
    finally:
        for fifo in (leader_gate, child_gate, ready_fifo, reaped_fifo):
            with contextlib.suppress(OSError):
                fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                os.close(fd)
        if leader_pid is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(leader_pid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(reaper.pid, signal.SIGKILL)
        if reaper.poll() is None:
            reaper.wait(timeout=5)
