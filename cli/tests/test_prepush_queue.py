"""Exercise clone admission through the real hook using explicit process events."""

from __future__ import annotations

import fcntl
import json
import os
import queue
import selectors
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from cli.tests.test_repo_tooling import _hook_make_calls_for_change
from scripts import suite_lock

PROBE = "cli/tests/test_queue_probe.py"

# 2026-12-22: a push at load 23 timed out at 10 s (STA-970); 60 s matches
# test_repo_tooling.py's 2026-11-14 hook deadline. Each wait ends on its event.
GATE_DEADLINE_S = 60


class _Hook:
    """Read hook output and process completion without timed subprocess polling."""

    def __init__(self, repo: Path, env: dict[str, str], updates: str) -> None:
        """Start the real hook with its complete outbound ref input."""
        self.process = subprocess.Popen(
            [str(repo / ".githooks/pre-push"), "origin", "unused"],
            cwd=repo,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.lines: list[str] = []
        self.events: queue.Queue[str | None] = queue.Queue()
        self.done = threading.Event()
        self.output_done = threading.Event()
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._reap, daemon=True).start()
        assert self.process.stdin is not None
        self.process.stdin.write(updates)
        self.process.stdin.close()

    def _read(self) -> None:
        """Forward actual output events and signal the final EOF."""
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.lines.append(line)
            self.events.put(line)
        self.events.put(None)
        self.output_done.set()

    def _reap(self) -> None:
        """Wait once for the hook shell's process-exit event."""
        self.process.wait()
        self.done.set()

    def until(self, text: str) -> None:
        """Require a named output event within one bounded deadline."""
        deadline = time.monotonic() + GATE_DEADLINE_S
        while True:
            line = self.events.get(timeout=max(0, deadline - time.monotonic()))
            assert line is not None, "".join(self.lines)
            if text in line:
                return

    def finish(self) -> subprocess.CompletedProcess[str]:
        """Return the completed hook after both exit and output EOF arrive."""
        assert self.done.wait(GATE_DEADLINE_S), "hook did not exit"
        assert self.output_done.wait(GATE_DEADLINE_S), "gate retained the hook's output"
        return subprocess.CompletedProcess(
            self.process.args, self.process.returncode, "".join(self.lines), ""
        )

    def stop(self) -> None:
        """End a failed test's hook without polling its process state."""
        if not self.done.is_set():
            self.process.kill()
            assert self.done.wait(GATE_DEADLINE_S)


class _Gate:
    """Hold fake static commands on a socket message instead of a marker poll."""

    def __init__(self, repo: Path, env: dict[str, str], stage: str = "uv") -> None:
        """Install the controlled first command in the shared hook fixture."""
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen()
        self.server.settimeout(GATE_DEADLINE_S)
        self.connections: list[socket.socket] = []
        self.hooks: list[_Hook] = []
        self.repo = repo
        self.env = env
        port = self.server.getsockname()[1]
        command = repo.parent / "bin" / stage
        original = command.read_text()
        command.write_text(
            original
            + "\nimport os, socket\n"
            + "from pathlib import Path\n"
            + f"marker = Path({str(repo.parent)!r}) / os.environ['GE_QUEUE_TAG']\n"
            + "if not marker.exists():\n"
            + "    marker.touch()\n"
            + f"    with socket.create_connection(('127.0.0.1', {port})) as channel:\n"
            + f"        probe = Path({PROBE!r})\n"
            + "        content = probe.read_text() if probe.exists() else ''\n"
            + "        event = {'tag': os.environ['GE_QUEUE_TAG']}\n"
            + "        event['content'] = content\n"
            + "        event['git_env'] = os.environ.get('GIT_DIR', '') "
            "+ os.environ.get('GIT_WORK_TREE', '')\n"
            + "        channel.sendall((json.dumps(event) + '\\n').encode())\n"
            + "        if not os.environ.get('GE_QUEUE_RELEASED'):\n"
            + "            channel.recv(1)\n"
            + "    raise SystemExit(int(os.environ.get('GE_QUEUE_EXIT', '0')))\n"
        )

    def start(self, tag: str, updates: str, **extra: str) -> _Hook:
        """Start a separately identified hook against the same clone."""
        hook = _Hook(self.repo, self.env | {"GE_QUEUE_TAG": tag} | extra, updates)
        self.hooks.append(hook)
        return hook

    def entered(self, tag: str) -> tuple[socket.socket, dict[str, str]]:
        """Receive one gate-entry event and keep its explicit release channel."""
        channel, _address = self.server.accept()
        self.connections.append(channel)
        channel.settimeout(GATE_DEADLINE_S)
        with channel.makefile("r") as stream:
            event = json.loads(stream.readline())
        assert event["tag"] == tag
        return channel, event

    def assert_waiting(self) -> None:
        """Check once, after the lock-wait event, that no gate has entered."""
        with selectors.DefaultSelector() as selector:
            selector.register(self.server, selectors.EVENT_READ)
            assert selector.select(0) == [], "a gate entered before lock release"

    def close(self) -> None:
        """Release every fake command and end hooks if an assertion failed."""
        for channel in self.connections:
            channel.close()
        for hook in self.hooks:
            hook.stop()
        self.server.close()


def _clean(repo: Path) -> None:
    """No completed or rejected hook leaves its temporary manifests behind."""
    assert list((repo / ".git").glob("ge-prepush-updates.*")) == []
    assert list((repo / ".git").glob("ge-prepush-paths.*")) == []


def _run_overlap(
    repo: Path,
    env: dict[str, str],
    updates: str,
    stage: str,
    crash_hook: bool,
) -> subprocess.CompletedProcess[str]:
    """Share event-controlled stage overlap with the original hook fixture."""
    gate = _Gate(repo, env, stage)
    try:
        owner = gate.start("owner", updates)
        first, _event = gate.entered("owner")
        if crash_hook:
            owner.process.kill()
            assert owner.done.wait(GATE_DEADLINE_S)
        waiter = gate.start("waiter", updates)
        waiter.until("waiting")
        gate.assert_waiting()
        first.sendall(b"1")
        second, _event = gate.entered("waiter")
        second.sendall(b"1")
        queued_result = waiter.finish()
        assert queued_result.returncode == 0, queued_result.stdout
        return owner.finish()
    finally:
        gate.close()


@pytest.mark.parametrize("checkout_changed", [False, True])
def test_contended_hook_queues_and_verifies_outbound_sha(
    tmp_path: Path, checkout_changed: bool
) -> None:
    """A kernel-lock waiter starts once released and still tests its outbound SHA."""

    def run(repo: Path, env: dict[str, str], updates: str):
        """Measure the wait, then release it with changed checkout state."""
        gate = _Gate(repo, env)
        lock = repo / ".git/ge-prepush.lock"
        try:
            with lock.open("w") as holder:
                fcntl.flock(holder, fcntl.LOCK_EX)
                started = time.monotonic()
                hook = gate.start("queued", updates)
                hook.until("waiting")
                gate.assert_waiting()
                if checkout_changed:
                    (repo / PROBE).write_text("VALUE = 'other checkout'\n")
                    subprocess.run(
                        ["git", "commit", "-qam", "new checkout"], cwd=repo, check=True
                    )
                released = time.monotonic()
                fcntl.flock(holder, fcntl.LOCK_UN)
                channel, event = gate.entered("queued")
                assert event["content"] == "VALUE = 2\n"
                channel.sendall(b"1")
                result = hook.finish()
            assert result.returncode == 0, result.stdout
            _clean(repo)
            print(json.dumps({"queue_wait_s": released - started}))
            return result
        finally:
            gate.close()

    _hook_make_calls_for_change(tmp_path, PROBE, hook_runner=run)


@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGKILL])
def test_hook_exit_leaves_running_gate_holding_clone_lock(
    tmp_path: Path, stop_signal: signal.Signals
) -> None:
    """A terminated shell cannot admit a second gate beside its surviving child."""

    def run(repo: Path, env: dict[str, str], updates: str):
        """Terminate only the shell and release its gate after a second hook queues."""
        gate = _Gate(repo, env)
        try:
            owner = gate.start("owner", updates)
            first, _event = gate.entered("owner")
            inode = (repo / ".git/ge-prepush.lock.queue").stat().st_ino
            owner.process.send_signal(stop_signal)
            assert owner.done.wait(GATE_DEADLINE_S)
            assert owner.process.returncode == (
                143 if stop_signal == signal.SIGTERM else -signal.SIGKILL
            )
            waiter = gate.start("waiter", updates)
            waiter.until("waiting")
            gate.assert_waiting()
            first.sendall(b"1")
            second, _event = gate.entered("waiter")
            second.sendall(b"1")
            result = waiter.finish()
            assert result.returncode == 0, result.stdout
            assert (repo / ".git/ge-prepush.lock.queue").stat().st_ino == inode
            owner.finish()
            _clean(repo)
            return result
        finally:
            gate.close()

    _hook_make_calls_for_change(tmp_path, PROBE, hook_runner=run)


def test_clone_gate_enters_a_blocking_kernel_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contention must invoke blocking flock before any gate command can execute."""
    operations = []
    turn = tmp_path / "clone.lock.turn"

    def blocked(fd: int, operation: int) -> None:
        """Refuse the probe, take the turn announcement, stop at the queue's wait."""
        operations.append(operation)
        if operation & fcntl.LOCK_NB:
            raise BlockingIOError
        if os.path.samestat(os.fstat(fd), turn.stat()):
            return
        raise InterruptedError("blocked kernel wait")

    def executed(*_args: object) -> None:
        """No command may execute while its kernel wait has not completed."""
        pytest.fail("gate executed before blocking admission completed")

    monkeypatch.setattr(suite_lock.fcntl, "flock", blocked)
    monkeypatch.setattr(suite_lock.os, "execvp", executed)
    with pytest.raises(InterruptedError, match="blocked kernel wait"):
        suite_lock.clone_gate(str(tmp_path / "clone.lock"), ["unused"])
    assert operations == [
        fcntl.LOCK_EX | fcntl.LOCK_NB,
        fcntl.LOCK_EX,  # the turn announcement
        fcntl.LOCK_EX,  # the queue wait
    ]


@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGKILL])
def test_aborted_queued_hook_does_not_start_a_gate(
    tmp_path: Path, stop_signal: signal.Signals
) -> None:
    """A hook aborted while queued releases its manifest without starting tests."""

    def run(repo: Path, env: dict[str, str], updates: str):
        """Abort the waiting hook, then observe the queue child's final EOF."""
        gate = _Gate(repo, env)
        lock = repo / ".git/ge-prepush.lock"
        try:
            with lock.open("w") as holder:
                fcntl.flock(holder, fcntl.LOCK_EX)
                hook = gate.start("aborted", updates, GE_QUEUE_RELEASED="1")
                hook.until("waiting")
                hook.process.send_signal(stop_signal)
                assert hook.done.wait(GATE_DEADLINE_S)
                fcntl.flock(holder, fcntl.LOCK_UN)
                result = hook.finish()
            gate.assert_waiting()
            _clean(repo)
            return result
        finally:
            gate.close()

    _hook_make_calls_for_change(tmp_path, PROBE, hook_runner=run, expect_success=False)


@pytest.mark.parametrize("state", ["stale", "no_binaries", "failure", "legacy_live"])
def test_clone_admission_cleanup_and_upgrade(tmp_path: Path, state: str) -> None:
    """Recover stale files, retain live legacy owners and propagate gate failure."""

    def run(repo: Path, env: dict[str, str], updates: str):
        """Run the real hook with one controlled legacy or command outcome."""
        gate = _Gate(repo, env)
        lock = repo / ".git/ge-prepush.lock"
        try:
            if state in {"stale", "legacy_live"}:
                lock.write_text(
                    f"{os.getpid() if state == 'legacy_live' else 999999999}\n"
                )
            if state == "no_binaries":
                gate.env = env | {
                    "GIT_DIR": str(repo / ".git"),
                    "GIT_WORK_TREE": str(repo),
                }
                for name in ("flock", "shlock"):
                    binary = repo.parent / "bin" / name
                    binary.write_text(
                        "#!/bin/sh\necho external-lock-was-called >&2\nexit 77\n"
                    )
                    binary.chmod(0o755)
            hook = gate.start(
                "gate", updates, GE_QUEUE_EXIT="7" if state == "failure" else "0"
            )
            if state == "legacy_live":
                result = hook.finish()
                assert result.returncode != 0
                assert "legacy" in result.stdout
                assert lock.read_text() == f"{os.getpid()}\n"
            else:
                channel, event = gate.entered("gate")
                assert event["git_env"] == ""
                channel.sendall(b"1")
                result = hook.finish()
                assert (result.returncode != 0) == (state == "failure"), result.stdout
                assert "external-lock-was-called" not in result.stdout
                with lock.open("r+") as free:
                    fcntl.flock(free, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _clean(repo)
            return result
        finally:
            gate.close()

    _hook_make_calls_for_change(
        tmp_path,
        PROBE,
        hook_runner=run,
        expect_success=state not in {"legacy_live", "failure"},
    )


def test_late_legacy_cleanup_cannot_split_modern_gate_admission(tmp_path: Path) -> None:
    """An old shlock shell's delayed unlink cannot admit two modern gates."""

    def run(repo: Path, env: dict[str, str], updates: str):
        """Unlink the stale legacy path only after a real gate holds its lock."""
        gate = _Gate(repo, env)
        lock = repo / ".git/ge-prepush.lock"
        lock.write_text("999999999\n")
        try:
            owner = gate.start("owner", updates)
            first, _event = gate.entered("owner")
            lock.unlink()
            waiter = gate.start("waiter", updates, GE_QUEUE_RELEASED="1")
            try:
                waiter.until("waiting")
            except AssertionError:
                gate.entered("waiter")
                pytest.fail("legacy cleanup admitted a second gate before owner exit")
            gate.assert_waiting()
            first.sendall(b"1")
            gate.entered("waiter")
            assert owner.finish().returncode == 0
            result = waiter.finish()
            assert result.returncode == 0, result.stdout
            _clean(repo)
            return result
        finally:
            gate.close()

    _hook_make_calls_for_change(tmp_path, PROBE, hook_runner=run)


@pytest.fixture
def lease(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A lease on real lock and queue files, as `clone_gate` leaves them."""
    lock = tmp_path / "clone.lock"
    queue_fd = suite_lock._open(f"{lock}.queue")
    lock_fd = suite_lock._open(str(lock))
    monkeypatch.setenv(suite_lock.CLONE_FDS_ENV, f"{queue_fd},{lock_fd}")
    held = suite_lock.CloneLease.inherited(str(lock))
    assert held is not None
    yield held
    held.close()
    os.close(queue_fd)
    os.close(lock_fd)


def test_a_yielded_clone_is_refused_when_its_lock_file_was_replaced(
    tmp_path: Path, lease: suite_lock.CloneLease
) -> None:
    """A gate that finds another file at the lock's path must not run beside it."""
    lease.release()
    (tmp_path / "other").write_text("")
    os.replace(tmp_path / "other", lease.path)
    with pytest.raises(RuntimeError, match="push again"):
        lease.acquire()


def test_a_yielded_clone_is_refused_when_a_legacy_gate_now_owns_it(
    lease: suite_lock.CloneLease,
) -> None:
    """An older hook's shlock leaves its live process id in the lock file."""
    lease.release()
    os.pwrite(lease.fds[1], str(os.getpid()).encode(), 0)
    with pytest.raises(RuntimeError, match="push again"):
        lease.acquire()


@pytest.mark.parametrize("fds", [None, "not,numbers", "7", "0,1"])
def test_descriptors_that_do_not_name_the_clone_files_are_not_inherited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fds: str | None
) -> None:
    """A missing, malformed or foreign descriptor pair is not a clone lease."""
    if fds is None:
        monkeypatch.delenv(suite_lock.CLONE_FDS_ENV, raising=False)
    else:
        monkeypatch.setenv(suite_lock.CLONE_FDS_ENV, fds)
    assert suite_lock.inherited_clone_fds(str(tmp_path / "clone.lock")) is None
    monkeypatch.setenv(suite_lock.CLONE_LOCK_ENV, str(tmp_path / "clone.lock"))
    assert suite_lock.clone_handoff() == ([], ())


def test_a_yielded_gate_announces_itself_while_it_waits_to_retake_the_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate that took the clone sees the yielded one waiting, so it yields back."""
    lock = str(tmp_path / "clone.lock")

    def lease_on_new_descriptors() -> suite_lock.CloneLease:
        """A lease like each gate's: its own open descriptors on the shared files."""
        fds = (suite_lock._open(f"{lock}.queue"), suite_lock._open(lock))
        monkeypatch.setenv(suite_lock.CLONE_FDS_ENV, ",".join(map(str, fds)))
        held = suite_lock.CloneLease.inherited(lock)
        assert held is not None
        return held

    yielded, owner = lease_on_new_descriptors(), lease_on_new_descriptors()
    owner.acquire()
    reached, real_flock = threading.Event(), fcntl.flock

    def flock(fd: int, operation: int) -> None:
        """Signal when the yielded gate reaches its blocking wait for the queue."""
        if fd == yielded.fds[0] and operation == fcntl.LOCK_EX:
            reached.set()
        real_flock(fd, operation)

    monkeypatch.setattr(suite_lock.fcntl, "flock", flock)
    waiter = threading.Thread(target=yielded.acquire)
    waiter.start()
    try:
        assert reached.wait(GATE_DEADLINE_S)
        announced = owner.queued()
    finally:
        owner.release()
        waiter.join(timeout=GATE_DEADLINE_S)
        for held in (yielded, owner):
            held.close()
            for fd in held.fds:
                os.close(fd)
    assert announced and not waiter.is_alive()
