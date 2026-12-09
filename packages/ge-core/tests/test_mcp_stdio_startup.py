"""Exercise startup of the standalone task-tools helper."""

import asyncio
import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

SOURCE = Path(
    os.environ.get(
        "GE_MCP_TEST_SOURCE",
        Path(__file__).parents[1] / "src/ge_core/benchmark_agents/mcp_stdio.py",
    )
)
FIXTURE = Path(__file__).parent / "fixtures/task_mcp_server.py"


@pytest.fixture
def helper():
    """Load the exact standalone helper without package dependencies."""
    spec = importlib.util.spec_from_file_location("standalone_mcp_stdio", SOURCE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _ExpiredSelector:
    """A selector whose startup deadline has already passed, so no test sleeps."""

    def __enter__(self):
        """Return this selector."""
        return self

    def __exit__(self, *args):
        """Close the fake selector."""
        return None

    def register(self, *args):
        """Accept the startup pipe."""
        return None

    def select(self, timeout):
        """Return the deadline expiration."""
        assert 0 < timeout <= 3
        return []


def test_start_waits_for_ready_event_without_repeated_reads(
    monkeypatch, helper, capsys
):
    """Gate real initialization and retain the status and tool session contract."""
    directory = tempfile.TemporaryDirectory(
        prefix="ge-mcp-", dir=Path.home() / ".cache"
    )
    root = Path(directory.name)
    gate, config, socket, status = (
        root / name for name in ("gate", "config", "socket", "status")
    )
    os.mkfifo(gate)
    config.write_text(
        json.dumps(
            {
                "timeout_sec": 4,
                "servers": [
                    {
                        "name": "fixture",
                        "command": sys.executable,
                        "arguments": [str(FIXTURE), "--initialize-gate", str(gate)],
                    }
                ],
            }
        )
    )
    entered = threading.Event()
    release = threading.Event()
    calls = []
    reads = []
    processes = []
    real_sleep = time.sleep
    real_exists, real_read = Path.exists, Path.read_text
    real_popen = subprocess.Popen

    def spawn(*args, **kwargs):
        """Retain the exact helper process for its final shutdown."""
        process = real_popen(*args, **kwargs)
        processes.append(process)
        return process

    def count_sleep(delay):
        """Record parent startup sleeps without changing their behavior."""
        calls.append(delay)
        real_sleep(delay)

    def open_gate():
        """Hold initialization until the test explicitly permits it."""
        with gate.open("w") as stream:
            entered.set()
            release.wait(4)
            stream.write("x")

    def exists(path):
        """Count status existence reads while startup waits."""
        if path == status:
            reads.append("exists")
        return real_exists(path)

    def read(path, *args, **kwargs):
        """Count status content reads while startup waits."""
        if path == status:
            reads.append("read")
        return real_read(path, *args, **kwargs)

    thread = threading.Thread(target=open_gate, daemon=True)
    thread.start()
    monkeypatch.setattr(helper.time, "sleep", count_sleep)
    monkeypatch.setattr(helper.subprocess, "Popen", spawn)
    monkeypatch.setattr(Path, "exists", exists)
    monkeypatch.setattr(Path, "read_text", read)
    timer = threading.Timer(0.2, release.set)
    timer.start()
    try:
        assert helper._start(config, socket, status) == 0
        assert entered.is_set()
        assert json.loads(capsys.readouterr().out) == {"ok": True, "result": None}
        assert reads == ["read"]
        state = json.loads(status.read_text())
        assert state["ready"] and not state["starting"]
        assert (
            len(state["children"]) == 1
            and str(state["pid"]) in state["process_identities"]
        )
        listing = asyncio.run(
            helper._socket_request(socket, json.dumps({"op": "list"}))
        )
        assert len(listing["result"]) == 2
        result = asyncio.run(
            helper._socket_request(
                socket,
                json.dumps(
                    {
                        "op": "call",
                        "server": "fixture",
                        "name": "increment",
                        "arguments": {"amount": 2},
                    }
                ),
            )
        )
        assert result["result"]["content"][0]["text"] == "2"
        assert not calls
    finally:
        release.set()
        timer.cancel()
        thread.join(4)
        if socket.exists():
            asyncio.run(helper._socket_request(socket, json.dumps({"op": "close"})))
        try:
            if processes:
                waiter = threading.Thread(target=processes[0].wait, daemon=True)
                waiter.start()
                waiter.join(5)
                if waiter.is_alive():
                    processes[0].kill()
                    waiter.join(5)
                    pytest.fail("helper did not exit after close")
                assert processes[0].returncode is not None
        finally:
            directory.cleanup()


@pytest.mark.parametrize(
    ("notice", "published", "expected", "terminated"),
    [
        (b"R", {"ready": True}, {"ok": True, "result": None}, False),
        (b"E", {"error": "mcp_timeout"}, {"ok": False, "error": "mcp_timeout"}, False),
        (
            b"E",
            {"error": "private provider error"},
            {"ok": False, "error": "helper_lifecycle_failure"},
            False,
        ),
        (
            b"X",
            {"ready": True},
            {"ok": False, "error": "helper_lifecycle_failure"},
            True,
        ),
        (b"", {}, {"ok": False, "error": "helper_lifecycle_failure"}, True),
    ],
)
def test_start_consumes_bounded_notice(
    tmp_path, monkeypatch, helper, capsys, notice, published, expected, terminated
):
    """Read a published state once and reject malformed or missing notices."""
    config, status, socket = (
        tmp_path / name for name in ("config", "status", "socket")
    )
    config.write_text(json.dumps({"timeout_sec": 1}))
    signals = []

    class Process:
        """Stand in for the child after emitting an immediate startup outcome."""

        pid = 12345

        def poll(self):
            """Keep the fake child alive until signaled."""
            return None

        def wait(self):
            """Record no output and return immediately."""
            return 0

    def spawn(arguments, **kwargs):
        """Publish before the parent subscribes to exercise the pipe buffer."""
        assert "--startup-fd" in arguments
        descriptor = kwargs["pass_fds"][0]
        status.write_text(json.dumps(published))
        if notice:
            os.write(descriptor, notice)
        return Process()

    monkeypatch.setattr(helper.subprocess, "Popen", spawn)
    monkeypatch.setattr(
        helper, "_signal_group", lambda pid, sig: signals.append((pid, sig))
    )
    result = helper._start(config, socket, status)
    assert result == (0 if expected["ok"] else 1)
    assert json.loads(capsys.readouterr().out) == expected
    assert bool(signals) is terminated


def test_start_timeout_signals_child_group(tmp_path, monkeypatch, helper, capsys):
    """Keep the startup deadline and signal the owned group when it expires."""
    config = tmp_path / "config"
    config.write_text(json.dumps({"timeout_sec": 1}))
    signals = []

    class Process:
        """Stand in for a child that never reports startup."""

        pid = 12345

    def spawn(arguments, **kwargs):
        """Verify that startup uses a private inherited descriptor."""
        assert "--startup-fd" in arguments and len(kwargs["pass_fds"]) == 1
        return Process()

    monkeypatch.setattr(helper.subprocess, "Popen", spawn)
    monkeypatch.setattr(helper.selectors, "DefaultSelector", _ExpiredSelector)
    monkeypatch.setattr(
        helper, "_signal_group", lambda pid, sig: signals.append((pid, sig))
    )
    assert helper._start(config, tmp_path / "socket", tmp_path / "status") == 1
    assert signals == [(12345, helper.signal.SIGTERM)]
    assert json.loads(capsys.readouterr().out)["error"] == "helper_lifecycle_failure"


def test_early_eof_signal_permission_race_still_reports_failure(
    tmp_path, monkeypatch, helper, capsys
):
    """An exiting child can reject a group signal before poll observes exit."""
    config = tmp_path / "config"
    config.write_text(json.dumps({"timeout_sec": 1}))

    class Process:
        """Stand in for an exiting but not yet reaped startup helper."""

        pid = 12345

        def poll(self):
            """The exit has not yet become visible to waitpid."""
            return None

        def wait(self):
            """Reap after the signal attempt."""
            return 1

    def denied(pid, sig):
        """Simulate the macOS exiting-group response."""
        raise PermissionError

    monkeypatch.setattr(helper.subprocess, "Popen", lambda *args, **kwargs: Process())
    monkeypatch.setattr(helper, "_signal_group", denied)
    assert helper._start(config, tmp_path / "socket", tmp_path / "status") == 1
    assert json.loads(capsys.readouterr().out)["error"] == "helper_lifecycle_failure"


def test_broken_startup_pipe_stops_real_helper_and_preserves_receipt():
    """A vanished parent cannot leave a ready helper or its socket behind."""
    with tempfile.TemporaryDirectory(
        prefix="ge-mcp-", dir=Path.home() / ".cache"
    ) as directory:
        root = Path(directory)
        config, socket, status = (
            root / name for name in ("config", "socket", "status")
        )
        config.write_text(json.dumps({"timeout_sec": 1, "servers": []}))
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            process = subprocess.run(
                [
                    sys.executable,
                    str(SOURCE),
                    "serve",
                    str(config),
                    str(socket),
                    str(status),
                    "--startup-fd",
                    str(write_fd),
                ],
                pass_fds=(write_fd,),
                capture_output=True,
                timeout=5,
            )
        finally:
            os.close(write_fd)
        assert process.returncode == 1
        state = json.loads(status.read_text())
        assert state["stopped"] and not state["ready"] and not state["starting"]
        assert state["error"] == "helper_lifecycle_failure"
        assert str(state["pid"]) in state["process_identities"]
        assert not socket.exists()


def test_real_startup_failure_keeps_safe_category_and_recovery_status(helper, capsys):
    """A rejected MCP protocol is reported after its child has been cleaned up."""
    with tempfile.TemporaryDirectory(
        prefix="ge-mcp-", dir=Path.home() / ".cache"
    ) as directory:
        root = Path(directory)
        config, socket, status = (
            root / name for name in ("config", "socket", "status")
        )
        config.write_text(
            json.dumps(
                {
                    "timeout_sec": 2,
                    "servers": [
                        {
                            "name": "fixture",
                            "command": sys.executable,
                            "arguments": [
                                str(FIXTURE),
                                "--protocol-version",
                                "invalid",
                            ],
                        }
                    ],
                }
            )
        )
        assert helper._start(config, socket, status) == 1
        assert json.loads(capsys.readouterr().out) == {
            "ok": False,
            "error": "unsupported_protocol_version",
        }
        state = json.loads(status.read_text())
        assert state["stopped"] and not state["ready"] and not state["starting"]
        assert state["error"] == "unsupported_protocol_version"
        assert str(state["pid"]) in state["process_identities"]
        assert not socket.exists()


def test_real_child_exit_before_notice_reports_failure(helper, capsys):
    """An initial status write failure closes the inherited descriptor."""
    with tempfile.TemporaryDirectory(
        prefix="ge-mcp-", dir=Path.home() / ".cache"
    ) as directory:
        root = Path(directory)
        config = root / "config"
        config.write_text(json.dumps({"timeout_sec": 1, "servers": []}))
        assert helper._start(config, root / "socket", root / "missing" / "status") == 1
        assert (
            json.loads(capsys.readouterr().out)["error"] == "helper_lifecycle_failure"
        )


def test_start_timeout_terminates_a_real_child_group(
    tmp_path, helper, monkeypatch, capsys
):
    """An unresponsive child is signaled when the startup deadline expires."""
    config = tmp_path / "config"
    config.write_text(json.dumps({"timeout_sec": 0.01, "servers": []}))
    original = subprocess.Popen
    children = []

    def spawn(arguments, **kwargs):
        """Keep the private pipe open in an unresponsive owned process."""
        assert "--startup-fd" in arguments
        child = original(
            [sys.executable, "-c", "import time; time.sleep(30)"], **kwargs
        )
        children.append(child)
        return child

    def reap():
        """Notify the test after the owned child exits."""
        children[0].wait()
        stopped.set()

    monkeypatch.setattr(helper.subprocess, "Popen", spawn)
    monkeypatch.setattr(helper.selectors, "DefaultSelector", _ExpiredSelector)
    try:
        assert helper._start(config, tmp_path / "socket", tmp_path / "status") == 1
        assert (
            json.loads(capsys.readouterr().out)["error"] == "helper_lifecycle_failure"
        )
        stopped = threading.Event()
        thread = threading.Thread(target=reap, daemon=True)
        thread.start()
        assert stopped.wait(5)
        assert children[0].returncode == -helper.signal.SIGTERM
    finally:
        if children and children[0].poll() is None:
            children[0].kill()
            children[0].wait()


class _HungServer:
    """A server process that takes each request and never answers it."""

    pid = 4242
    returncode = None

    def __init__(self) -> None:
        """Record what the session writes, and give it a stdout nothing feeds."""
        self.written: list[bytes] = []
        self.stdin_closed = False
        self.stdin = self
        self.stdout = asyncio.StreamReader()

    def write(self, data: bytes) -> None:
        """Keep one request as the session sent it."""
        self.written.append(data)

    async def drain(self) -> None:
        """Accept the write at once."""

    def close(self) -> None:
        """Note that the session closed the server's stdin."""
        self.stdin_closed = True

    async def wait(self) -> int:
        """Report an exit, as a process does after its stdin closes."""
        return 0


async def test_a_timed_out_tool_call_stops_its_server_and_is_not_replayed(
    monkeypatch, helper
):
    """A call past its deadline stops the owned server and a later call is refused."""
    descriptor, write_fd = os.pipe()
    signals = []

    async def no_sleep(delay):
        """Skip the grace period between the TERM and the KILL."""

    monkeypatch.setattr(
        helper, "_owned_session_pidfds", lambda pid, identity: [descriptor]
    )
    monkeypatch.setattr(
        helper, "_pidfd_call", lambda name, fd, sig: signals.append((name, fd, sig))
    )
    monkeypatch.setattr(helper.asyncio, "sleep", no_sleep)
    session = helper.ServerSession(
        {"name": "task", "command": "x", "arguments": []}, 0.05
    )
    server = _HungServer()
    session.process = server
    session._reader_task = asyncio.create_task(session._read_messages())
    request = {"name": "increment", "arguments": {}}
    try:
        with pytest.raises(helper.TransportFailure) as timed_out:
            await session.request("tools/call", request)
        with pytest.raises(helper.TransportFailure) as replayed:
            await session.request("tools/call", request)
        assert timed_out.value.category == "mcp_timeout"
        assert replayed.value.category == "mcp_session_unavailable"
        assert [json.loads(line)["method"] for line in server.written] == ["tools/call"]
        assert signals == [
            ("pidfd_send_signal", descriptor, helper.signal.SIGTERM),
            ("pidfd_send_signal", descriptor, helper.signal.SIGKILL),
        ]
        assert server.stdin_closed and session.process is None
    finally:
        os.close(write_fd)
        with contextlib.suppress(OSError):
            os.close(descriptor)


def test_dead_starting_helper_cleans_only_identity_fenced_children(
    tmp_path, monkeypatch, helper
):
    """A dead starter cannot prevent cleanup of its recorded live server."""
    helper_identity = {"boot_id": "boot", "start_time": "1", "session": "100"}
    child_identity = {"boot_id": "boot", "start_time": "2", "session": "200"}
    status = tmp_path / "status"
    status.write_text(
        json.dumps(
            {
                "ready": False,
                "starting": True,
                "pid": 100,
                "children": [200],
                "process_identities": {"100": helper_identity, "200": child_identity},
            }
        )
    )
    descriptor, write_fd = os.pipe()
    calls = []

    def process_identity(pid):
        """Report only the recorded server as alive."""
        return child_identity if pid == 200 else None

    def session_fds(pid, identity):
        """Return the descriptor only for the exact recorded server identity."""
        assert (pid, identity) == (200, child_identity)
        return [descriptor]

    def pidfd_call(name, fd, sig):
        """Prove the helper is absent before signaling the recorded server."""
        if name == "pidfd_open":
            raise ProcessLookupError
        calls.append((name, fd, sig))

    monkeypatch.setattr(helper, "_process_identity", process_identity)
    monkeypatch.setattr(helper, "_owned_pidfd", lambda pid, identity: None)
    monkeypatch.setattr(helper, "_owned_session_pidfds", session_fds)
    monkeypatch.setattr(helper, "_pidfd_call", pidfd_call)
    monkeypatch.setattr(helper.time, "sleep", lambda seconds: None)
    try:
        helper._terminate_status(status)
        assert calls == [
            ("pidfd_send_signal", descriptor, helper.signal.SIGTERM),
            ("pidfd_send_signal", descriptor, helper.signal.SIGKILL),
        ]
        with pytest.raises(OSError):
            os.fstat(descriptor)
    finally:
        os.close(write_fd)
        with contextlib.suppress(OSError):
            os.close(descriptor)


def test_starting_helper_with_reused_pid_refuses_cleanup(tmp_path, monkeypatch, helper):
    """A different live helper identity never grants cleanup authority."""
    identity = {"boot_id": "boot", "start_time": "1", "session": "100"}
    status = tmp_path / "status"
    status.write_text(
        json.dumps(
            {
                "ready": False,
                "starting": True,
                "pid": 100,
                "children": [],
                "process_identities": {"100": identity},
            }
        )
    )
    descriptor, write_fd = os.pipe()
    try:
        monkeypatch.setattr(
            helper, "_process_identity", lambda pid: {**identity, "start_time": "2"}
        )
        monkeypatch.setattr(helper, "_owned_pidfd", lambda pid, recorded: None)
        monkeypatch.setattr(helper, "_pidfd_call", lambda name, pid, flags: descriptor)
        monkeypatch.setattr(
            helper,
            "_owned_session_pidfds",
            lambda *args: pytest.fail("must not signal"),
        )
        with pytest.raises(helper.TransportFailure, match="helper_lifecycle_failure"):
            helper._terminate_status(status)
        with pytest.raises(OSError):
            os.fstat(descriptor)
    finally:
        os.close(write_fd)
        with contextlib.suppress(OSError):
            os.close(descriptor)


@pytest.mark.parametrize("exit_after_signal", [False, True])
def test_exited_starting_helper_cleans_recorded_servers(
    tmp_path, monkeypatch, helper, exit_after_signal
):
    """An exited pidfd permits cleanup whether exit precedes or follows TERM."""
    owner = {"boot_id": "boot", "start_time": "1", "session": "100"}
    child = {"boot_id": "boot", "start_time": "2", "session": "200"}
    status = tmp_path / "status"
    status.write_text(
        json.dumps(
            {
                "ready": False,
                "starting": True,
                "pid": 100,
                "children": [200],
                "process_identities": {"100": owner, "200": child},
            }
        )
    )
    owner_fd, owner_writer = os.pipe()
    child_fd, child_writer = os.pipe()
    if not exit_after_signal:
        os.close(owner_writer)
        owner_writer = None
    calls = []

    def pidfd_call(name, descriptor, sig):
        """Record signals and simulate the helper exiting on TERM."""
        nonlocal owner_writer
        calls.append((name, descriptor, sig))
        if descriptor == owner_fd and owner_writer is not None:
            os.close(owner_writer)
            owner_writer = None

    monkeypatch.setattr(
        helper, "_process_identity", lambda pid: {100: owner, 200: child}.get(pid)
    )
    monkeypatch.setattr(helper, "_owned_pidfd", lambda pid, identity: owner_fd)
    monkeypatch.setattr(
        helper,
        "_owned_session_pidfds",
        lambda pid, identity: (
            [child_fd]
            if (pid, identity) == (200, child)
            else pytest.fail("unowned session")
        ),
    )
    monkeypatch.setattr(helper, "_pidfd_call", pidfd_call)
    try:
        helper._terminate_status(status)
        assert [(fd, sig) for _, fd, sig in calls if fd == child_fd] == [
            (child_fd, helper.signal.SIGTERM),
            (child_fd, helper.signal.SIGKILL),
        ]
        owner_signals = [sig for _, fd, sig in calls if fd == owner_fd]
        assert owner_signals == ([helper.signal.SIGTERM] if exit_after_signal else [])
    finally:
        if owner_writer is not None:
            os.close(owner_writer)
        os.close(child_writer)
        for fd in (owner_fd, child_fd):
            with contextlib.suppress(OSError):
                os.close(fd)


def test_live_starting_helper_timeout_refuses_server_signals(
    tmp_path, monkeypatch, helper
):
    """A still-live helper retains ownership when the stop deadline expires."""
    owner = {"boot_id": "boot", "start_time": "1", "session": "100"}
    child = {"boot_id": "boot", "start_time": "2", "session": "200"}
    status = tmp_path / "status"
    status.write_text(
        json.dumps(
            {
                "ready": False,
                "starting": True,
                "pid": 100,
                "children": [200],
                "process_identities": {"100": owner, "200": child},
            }
        )
    )
    owner_fd, owner_writer = os.pipe()
    calls = []
    monkeypatch.setattr(helper, "STOP_EXIT_WAIT_SEC", 0.05)
    monkeypatch.setattr(
        helper, "_process_identity", lambda pid: {100: owner, 200: child}.get(pid)
    )
    monkeypatch.setattr(helper, "_owned_pidfd", lambda pid, identity: owner_fd)
    monkeypatch.setattr(
        helper,
        "_owned_session_pidfds",
        lambda *args: pytest.fail("live helper owns servers"),
    )
    monkeypatch.setattr(
        helper, "_pidfd_call", lambda name, fd, sig: calls.append((name, fd, sig))
    )
    try:
        with pytest.raises(helper.TransportFailure, match="helper_lifecycle_failure"):
            helper._terminate_status(status)
        assert calls == [("pidfd_send_signal", owner_fd, helper.signal.SIGTERM)]
    finally:
        os.close(owner_writer)
        with contextlib.suppress(OSError):
            os.close(owner_fd)


def test_stop_wakes_on_helper_exit_without_rereading_status(
    tmp_path, monkeypatch, helper
):
    """Stopping a starting helper waits on its exit, then reads its receipt once."""
    owner = {"boot_id": "boot", "start_time": "1", "session": "100"}
    child = {"boot_id": "boot", "start_time": "2", "session": "200"}
    status = tmp_path / "status"
    status.write_text(
        json.dumps(
            {
                "ready": False,
                "starting": True,
                "pid": 100,
                "children": [200],
                "process_identities": {"100": owner, "200": child},
            }
        )
    )
    owner_fd, owner_writer = os.pipe()
    child_fd, child_writer = os.pipe()
    reads = []
    cleaned = []
    timers = []
    real_read_text = Path.read_text
    real_sleep = time.sleep

    def finish():
        """Close the helper's end once, which is how its pidfd reports exit."""
        nonlocal owner_writer
        if owner_writer is not None:
            os.close(owner_writer)
            owner_writer = None

    def read_text(path, *args, **kwargs):
        """Count reads of the receipt."""
        if path == status:
            reads.append(path)
        return real_read_text(path, *args, **kwargs)

    def pidfd_call(name, descriptor, sig):
        """Let the helper exit 0.2 s after TERM."""
        if descriptor == owner_fd and sig == helper.signal.SIGTERM:
            timers.append(threading.Timer(0.2, finish))
            timers[-1].start()

    def session_fds(pid, identity):
        """Note when cleanup of the recorded server begins."""
        cleaned.append(time.monotonic())
        return [child_fd]

    monkeypatch.setattr(
        helper, "_process_identity", lambda pid: {100: owner, 200: child}.get(pid)
    )
    monkeypatch.setattr(helper, "_owned_pidfd", lambda pid, identity: owner_fd)
    monkeypatch.setattr(helper, "_owned_session_pidfds", session_fds)
    monkeypatch.setattr(helper, "_pidfd_call", pidfd_call)
    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(
        helper.time,
        "sleep",
        lambda seconds: None if seconds >= 0.5 else real_sleep(seconds),
    )
    started = time.monotonic()
    try:
        helper._terminate_status(status)
        assert cleaned[0] - started < 1.0
        assert len(reads) == 2
    finally:
        for timer in timers:
            timer.cancel()
            timer.join()
        finish()
        os.close(child_writer)
        for fd in (owner_fd, child_fd):
            with contextlib.suppress(OSError):
                os.close(fd)


def test_stop_returns_when_receipt_says_stopped_though_exit_is_slow(
    tmp_path, monkeypatch, helper
):
    """A helper that published its stopped receipt ends the stop before it exits."""
    owner = {"boot_id": "boot", "start_time": "1", "session": "100"}
    child = {"boot_id": "boot", "start_time": "2", "session": "200"}
    status = tmp_path / "status"
    status.write_text(
        json.dumps(
            {
                "ready": False,
                "starting": True,
                "pid": 100,
                "children": [200],
                "process_identities": {"100": owner, "200": child},
            }
        )
    )
    owner_fd, owner_writer = os.pipe()
    calls = []
    timers = []
    stopped = {"ready": False, "starting": False, "stopped": True, "children": []}

    def pidfd_call(name, descriptor, sig):
        """Record signals; the helper publishes its receipt but stays alive."""
        calls.append((name, descriptor, sig))
        timers.append(threading.Timer(0.1, helper._write_status, [status, stopped]))
        timers[-1].start()

    monkeypatch.setattr(helper, "STOP_EXIT_WAIT_SEC", 0.3)
    monkeypatch.setattr(
        helper, "_process_identity", lambda pid: {100: owner, 200: child}.get(pid)
    )
    monkeypatch.setattr(helper, "_owned_pidfd", lambda pid, identity: owner_fd)
    monkeypatch.setattr(
        helper,
        "_owned_session_pidfds",
        lambda *args: pytest.fail("a stopped helper owns no servers"),
    )
    monkeypatch.setattr(helper, "_pidfd_call", pidfd_call)
    try:
        helper._terminate_status(status)
        assert calls == [("pidfd_send_signal", owner_fd, helper.signal.SIGTERM)]
    finally:
        for timer in timers:
            timer.cancel()
            timer.join()
        os.close(owner_writer)
        with contextlib.suppress(OSError):
            os.close(owner_fd)
