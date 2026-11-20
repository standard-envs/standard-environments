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


async def test_arming_runtime_waiter_propagates_oserror_when_no_member_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If `arm_pid_exit_wait` raises `OSError` for every live runtime member, both
    `adopt_or_exited` and `status` propagate it so failure-retry paths re-adopt."""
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
    attempts = 0

    def emfile_twice(pid: int) -> Any:
        """Fail with `EMFILE` twice on the runtime PID, then delegate to `real_arm`."""
        nonlocal attempts
        if pid == proc.pid:
            attempts += 1
            if attempts <= 2:
                raise OSError(errno.EMFILE, "too many open files")
        return real_arm(pid)

    monkeypatch.setattr(local_runner_mod, "_arm_pid_exit_wait", emfile_twice)
    try:
        with pytest.raises(OSError, match="too many open files"):
            runner.adopt_or_exited(job_id)
        with pytest.raises(OSError, match="too many open files"):
            await runner.status(handle)

        assert runner.adopt_or_exited(job_id) is False
        assert proc.stdin is not None
        proc.stdin.close()
        await asyncio.to_thread(proc.wait, 5)
        assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job_id
    finally:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


def test_linux_zombie_check_fails_closed_on_hidden_or_unreadable_proc_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`group_is_zombie_only` returns False on Linux when a `/proc/<pid>` entry raises
    `PermissionError` or `/proc` is mounted with `hidepid` hiding other users' PIDs."""
    from ge_core import harbor_runtime

    proc_root = tmp_path / "proc"
    (proc_root / "sys/kernel/random").mkdir(parents=True)
    (proc_root / "sys/kernel/random/boot_id").write_text("boot-1\n")
    mounts = proc_root / "mounts"
    mounts.write_text("proc /proc proc rw,nosuid,nodev,noexec,relatime 0 0\n")

    leader = proc_root / "100"
    leader.mkdir()
    zeros = " ".join(["0"] * 15)
    (leader / "stat").write_text(f"100 (harbor) Z 1 100 100 {zeros} 4242 0\n")

    real_path = Path

    def fake_path(raw: str | os.PathLike[str]) -> Path:
        """Redirect `/proc` lookups into `proc_root`."""
        text = os.fspath(raw)
        if text == "/proc":
            return proc_root
        if text.startswith("/proc/"):
            return proc_root / text.removeprefix("/proc/")
        return real_path(raw)

    monkeypatch.setattr(harbor_runtime.sys, "platform", "linux")
    monkeypatch.setattr(harbor_runtime, "Path", fake_path)

    assert harbor_runtime.group_is_zombie_only(100, 100, "linux:boot-1:4242") is True

    hidden_sibling = proc_root / "101"
    hidden_sibling.mkdir()
    unreadable_stat = hidden_sibling / "stat"
    unreadable_stat.write_text(f"101 (worker) S 100 100 100 {zeros} 4243 0\n")
    unreadable_stat.chmod(0o000)
    try:
        if os.geteuid() != 0:
            assert (
                harbor_runtime.group_is_zombie_only(100, 100, "linux:boot-1:4242")
                is False
            )
    finally:
        unreadable_stat.chmod(0o600)
    unreadable_stat.unlink()
    hidden_sibling.rmdir()

    mounts.write_text("proc /proc proc rw,relatime,hidepid=2 0 0\n")
    assert harbor_runtime.group_is_zombie_only(100, 100, "linux:boot-1:4242") is False

    live_own = proc_root / "102"
    live_own.mkdir()
    (live_own / "stat").write_text(f"102 (child) S 100 100 100 {zeros} 4244 0\n")
    assert harbor_runtime.non_zombie_group_members(100) == [102]
    (live_own / "stat").unlink()
    live_own.rmdir()

    mounts.write_text("proc /proc proc rw,relatime,hidepid=invisible 0 0\n")
    assert harbor_runtime.group_is_zombie_only(100, 100, "linux:boot-1:4242") is False


async def test_failed_waiter_thread_start_discards_candidate_so_retry_can_rearm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If `Thread.start()` raises when adopting a runtime member, the candidate PID is
    discarded from `_waited_runtime_pids` so the next attempt re-arms it."""
    from ge_core.adapters import local_runner_waiters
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
    runner.on_supervisor_exit = lambda jid: loop.call_soon_threadsafe(
        wakes.put_nowait, jid
    )
    real_thread = local_runner_waiters.threading.Thread
    failed_once = False

    class FlakyThread(real_thread):  # type: ignore[misc]
        """Fail `.start()` once for the adopted runtime waiter thread."""

        def start(self) -> None:
            """Raise `RuntimeError` on the first runtime-adopted thread start."""
            nonlocal failed_once
            if self.name.startswith("runtime-adopted-") and not failed_once:
                failed_once = True
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(local_runner_waiters.threading, "Thread", FlakyThread)
    try:
        with pytest.raises(RuntimeError, match="can't start new thread"):
            runner.adopt_or_exited(job_id)

        assert runner.adopt_or_exited(job_id) is False
        assert proc.stdin is not None
        proc.stdin.close()
        await asyncio.to_thread(proc.wait, 5)
        assert await asyncio.wait_for(wakes.get(), timeout=2.0) == job_id
    finally:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


def test_zombie_group_under_restricted_proc_raises_for_recovery_instead_of_stranding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When `hidepid` or an unreadable `/proc` entry prevents `group_is_zombie_only`
    from proving a zombie-only group finished and no live member can be watched,
    `watch_surviving_runtime` raises `PermissionError` so callers retry until reaped."""
    from ge_core import harbor_runtime

    proc_root = tmp_path / "proc"
    (proc_root / "sys/kernel/random").mkdir(parents=True)
    (proc_root / "sys/kernel/random/boot_id").write_text("boot-1\n")
    (proc_root / "mounts").write_text("proc /proc proc rw,relatime,hidepid=2 0 0\n")
    leader = proc_root / "100"
    leader.mkdir()
    zeros = " ".join(["0"] * 15)
    (leader / "stat").write_text(f"100 (harbor) Z 1 100 100 {zeros} 4242 0\n")

    real_path = Path

    def fake_path(raw: str | os.PathLike[str]) -> Path:
        """Redirect `/proc` lookups into `proc_root`."""
        text = os.fspath(raw)
        if text == "/proc":
            return proc_root
        if text.startswith("/proc/"):
            return proc_root / text.removeprefix("/proc/")
        return real_path(raw)

    zombie_reaped = False

    def fake_killpg(pgid: int, sig: int) -> None:
        """Simulate Linux `killpg(pgid, 0)` succeeding until `init` reaps the zombie."""
        assert pgid == 100 and sig == 0
        if zombie_reaped:
            raise ProcessLookupError(3, "No such process")

    monkeypatch.setattr(harbor_runtime.sys, "platform", "linux")
    monkeypatch.setattr(harbor_runtime, "Path", fake_path)
    monkeypatch.setattr(harbor_runtime.os, "killpg", fake_killpg)
    monkeypatch.setattr(
        os,
        "pidfd_open",
        lambda _pid, _flags=0: (_ for _ in ()).throw(
            ProcessLookupError(3, "No such process")
        ),
        raising=False,
    )

    runner = LocalHarborRunner(tmp_path / "runs")
    runner.on_supervisor_exit = lambda _jid: None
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
    runtime_path.write_text(
        json.dumps(
            {
                "run_id": str(uuid4()),
                "pid": 100,
                "pgid": 100,
                "start_identity": "linux:boot-1:4242",
            }
        )
    )
    os.chmod(runtime_path, 0o600)

    with pytest.raises(PermissionError):
        runner.adopt_or_exited(job_id)
    with pytest.raises(PermissionError):
        runner._status_sync(handle)

    zombie_reaped = True
    assert runner.adopt_or_exited(job_id) is True
    assert runner._status_sync(handle).status is RunStatus.FAILED


async def test_adopted_supervisor_held_as_non_child_zombie_finishes_on_status_check(
    tmp_path: Path,
) -> None:
    """An adopted non-child supervisor that exits without `exit_code` and stays a
    zombie under its own parent still transitions to FAILED on `runner.status`."""
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import subprocess, sys\n"
                "child = subprocess.Popen(\n"
                "    [sys.executable, '-c',"
                " 'import os, sys; sys.stdin.read(); os._exit(1)'],\n"
                "    stdin=subprocess.PIPE,\n"
                "    start_new_session=True,\n"
                ")\n"
                "print(child.pid, flush=True)\n"
                "sys.stdin.readline()\n"
                "assert child.stdin is not None\n"
                "child.stdin.close()\n"
                "sys.stdin.read()\n"
                "child.wait()\n"
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdin is not None
        sup_pid = int(holder.stdout.readline().strip())
        runner = LocalHarborRunner(tmp_path / "runs")
        job_id = uuid4()
        runner.job_dir(job_id).mkdir(parents=True)
        handle = RunHandle(
            job_id=job_id, status=RunStatus.RUNNING, external_ref=str(sup_pid)
        )
        runner._write_handle(handle)

        loop = asyncio.get_running_loop()
        exited = asyncio.Event()
        runner.on_supervisor_exit = lambda _jid: loop.call_soon_threadsafe(exited.set)

        assert runner.adopt_or_exited(job_id) is False
        holder.stdin.write("exit-child\n")
        holder.stdin.flush()
        await asyncio.wait_for(exited.wait(), timeout=2.0)

        os.kill(sup_pid, 0)
        current = await runner.status(handle)
        assert current.status is RunStatus.FAILED
        assert current.error == "harbor process disappeared without an exit code"

        runner2 = LocalHarborRunner(tmp_path / "runs2")
        runner2.on_supervisor_exit = lambda _jid: None
        job_id2 = uuid4()
        runner2.job_dir(job_id2).mkdir(parents=True)
        handle2 = RunHandle(
            job_id=job_id2, status=RunStatus.RUNNING, external_ref=str(sup_pid)
        )
        runner2._write_handle(handle2)
        assert runner2.adopt_or_exited(job_id2) is True
        restarted = await runner2.status(handle2)
        assert restarted.status is RunStatus.FAILED
    finally:
        if holder.stdin is not None and not holder.stdin.closed:
            holder.stdin.close()
        if holder.poll() is None:
            holder.kill()
        holder.wait(timeout=5)
