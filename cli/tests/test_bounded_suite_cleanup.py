"""Native exit evidence for lane cleanup before the suite lock can move."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import os
import select
import signal
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts import suite_lock
from scripts.lanes import bounded_suite


class ExitEvent:
    """Observe process exit without consuming its parent's wait status."""

    def __init__(self, pid: int) -> None:
        """Register the native event before cleanup can signal the process."""
        self.pid = pid
        self.exited = False
        self.fd: int | None = None
        self.queue = None
        if sys.platform == "darwin":
            self.queue = select.kqueue()
            self.queue.control(
                [
                    select.kevent(
                        pid,
                        filter=select.KQ_FILTER_PROC,
                        flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                        fflags=select.KQ_NOTE_EXIT,
                    )
                ],
                0,
                0,
            )
        else:
            if opener := getattr(os, "pidfd_open", None):
                self.fd = opener(pid)
            else:
                library = ctypes.CDLL(None, use_errno=True)
                native = library.pidfd_open
                native.argtypes = (ctypes.c_int, ctypes.c_uint)
                native.restype = ctypes.c_int
                self.fd = native(pid, 0)
                if self.fd < 0:
                    error = ctypes.get_errno()
                    raise OSError(error, os.strerror(error))

    def ready(self, timeout: float = 0) -> bool:
        """Wait for one exit event, with a one-shot assertion deadline."""
        if not self.exited:
            if self.queue is not None:
                self.exited = bool(self.queue.control(None, 1, timeout))
            else:
                assert self.fd is not None
                self.exited = bool(select.select([self.fd], [], [], timeout)[0])
        return self.exited

    def close(self) -> None:
        """Release the native watch."""
        if self.queue is not None:
            self.queue.close()
        if self.fd is not None:
            os.close(self.fd)


LANE = """
import os, signal, socket, sys
channel = socket.socket(fileno=int(sys.argv[1]))
child = os.fork()
if child == 0:
    if len(sys.argv) > 3:

        def leave_group(*_):
            '''Escape the lane's process group instead of exiting.'''
            os.setsid()

        signal.signal(signal.SIGTERM, leave_group)
    else:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    channel.sendall(str(os.getpid()).encode() + bytes([10]))
    channel.close()
    while True:
        signal.pause()
channel.close()
os.read(int(sys.argv[2]), 1)
"""


@contextlib.contextmanager
def lane_family(
    escape: bool = False,
) -> Iterator[tuple[subprocess.Popen[bytes], ExitEvent, int]]:
    """Start a lane with a TERM-ignoring child, or one that leaves the group on TERM."""
    parent, child = socket.socketpair()
    reader, writer = os.pipe()
    lane = subprocess.Popen(
        [
            sys.executable,
            "-c",
            LANE,
            str(child.fileno()),
            str(reader),
            *(["escape"] if escape else []),
        ],
        pass_fds=(child.fileno(), reader),
        start_new_session=True,
    )
    watch: ExitEvent | None = None
    try:
        child.close()
        os.close(reader)
        parent.settimeout(10)
        with parent.makefile("rb") as stream:
            pid = int(stream.readline().strip())
        watch = ExitEvent(pid)
        yield lane, watch, writer
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(lane.pid, signal.SIGKILL)
        if watch is not None:
            if escape:
                # The escaped child left the lane's group; only its own pid reaches it.
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(watch.pid, signal.SIGKILL)
            assert watch.ready(10), "test cleanup could not observe the child's exit"
            watch.close()
        parent.close()
        child.close()
        os.close(writer)
        with contextlib.suppress(ChildProcessError):
            os.waitpid(lane.pid, 0)
        lane.returncode = 0


def test_a_dead_task_state_is_not_a_live_group_member(monkeypatch) -> None:
    """ps stat X is a task that has exited, so it is not a live group member."""
    monkeypatch.setattr(
        bounded_suite,
        "_RUN",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            [], 0, stdout="42 42 X\n", stderr=""
        ),
    )
    assert bounded_suite._group_members([42]) == {}


def test_exited_lane_cleans_term_ignoring_orphan_before_reaping() -> None:
    """Returning from cleanup proves actual orphan exit, not TERM delivery."""
    with lane_family() as (lane, child_exit, release):
        os.write(release, b"x")
        leader_exit = ExitEvent(lane.pid)
        try:
            assert leader_exit.ready(10)
            bounded_suite.end_lanes([lane.pid])
            assert child_exit.ready(), "cleanup returned while the orphan still ran"
            assert os.waitpid(lane.pid, 0)[0] == lane.pid
        finally:
            leader_exit.close()


def test_stopping_live_lane_preserves_leader_wait_status() -> None:
    """Stopping awaits both members while the runner alone reaps the leader."""
    with lane_family() as (lane, child_exit, _):
        leader_exit = ExitEvent(lane.pid)
        try:
            bounded_suite.end_lanes([lane.pid])
            assert leader_exit.ready() and child_exit.ready()
            assert os.waitpid(lane.pid, 0)[0] == lane.pid
            assert lane.returncode is None
        finally:
            leader_exit.close()


@pytest.mark.timeout(20, method="signal")
def test_member_that_leaves_its_group_does_not_hold_cleanup() -> None:
    """A child that escapes on TERM is outside the boundary and is not awaited."""
    with lane_family(escape=True) as (lane, child_exit, _):
        leader_exit = ExitEvent(lane.pid)
        try:
            bounded_suite.end_lanes([lane.pid])
            assert leader_exit.ready(), "cleanup returned before the leader exited"
            assert not child_exit.ready(), "the escaped child should outlive cleanup"
            assert os.waitpid(lane.pid, 0)[0] == lane.pid
        finally:
            leader_exit.close()


def use_lane(
    monkeypatch: pytest.MonkeyPatch, lane: subprocess.Popen[bytes], release: int
) -> None:
    """Make the first pytest chunk this controlled real lane."""
    original_popen = subprocess.Popen

    def start(command: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Use the controlled real lane for the first pytest chunk."""
        if command[1:3] != ["-m", "pytest"]:
            return original_popen(command, **kwargs)
        os.write(release, b"x")
        return lane

    monkeypatch.setattr(bounded_suite.subprocess, "Popen", start)


def test_run_cleans_its_child_before_it_returns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The run does not return while its pytest child is still alive."""
    with lane_family() as (lane, child_exit, release):
        use_lane(monkeypatch, lane, release)
        environment = dict(os.environ)
        environment.pop(bounded_suite.SHARE, None)
        budget = bounded_suite.Budget("test", 1, 1024, 1)
        assert (
            bounded_suite.run(
                [["first"]], budget, [], cwd=tmp_path, environment=environment
            )
            == 0
        )
        assert child_exit.ready(), "run returned while its child still ran"


def test_run_names_itself_the_holder_before_it_cleans_an_exited_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A queued run never watches the unreaped leader, which is already readable."""
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(tmp_path / "locks"))
    slots = suite_lock.acquire_slots(1)
    named: list[int] = []
    clean = bounded_suite.end_lanes

    def watch(pids: list[int]) -> None:
        """Note who the slot names as cleanup starts, then clean as usual."""
        if pids:
            named.append(int(os.pread(slots.inherited[0], 64, 0)))
        clean(pids)

    try:
        with lane_family() as (lane, _, release):
            use_lane(monkeypatch, lane, release)
            monkeypatch.setattr(bounded_suite, "end_lanes", watch)
            environment = dict(os.environ)
            environment.pop(bounded_suite.SHARE, None)
            budget = bounded_suite.Budget("test", 1, 1024, 1)
            assert (
                bounded_suite.run(
                    [["first"]],
                    budget,
                    [],
                    cwd=tmp_path,
                    environment=environment,
                    workers=slots.indexes,
                    slot_fds=slots.inherited,
                    holders=dict(zip(slots.indexes, slots.inherited, strict=False)),
                )
                == 0
            )
        assert named == [os.getpid()], "the slot still named the exited leader"
    finally:
        slots.close()


def test_sigterm_during_lane_start_awaits_child_without_reaping(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A real runner stop finishes child cleanup and leaves leader wait status."""
    with lane_family() as (lane, child_exit, _):
        original_popen = subprocess.Popen
        previous = signal.getsignal(signal.SIGTERM)

        def start(command: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
            """Deliver the stop while admission holds it until the lane is recorded."""
            if command[1:3] != ["-m", "pytest"]:
                return original_popen(command, **kwargs)
            os.kill(os.getpid(), signal.SIGTERM)
            return lane

        monkeypatch.setattr(bounded_suite.subprocess, "Popen", start)
        environment = dict(os.environ)
        environment.pop(bounded_suite.SHARE, None)
        budget = bounded_suite.Budget("test", 1, 1024, 1)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        try:
            with pytest.raises(SystemExit) as stopped:
                bounded_suite.run(
                    [["first"]], budget, [], cwd=tmp_path, environment=environment
                )
            assert stopped.value.code == 128 + signal.SIGTERM
            assert child_exit.ready(), "stop returned before the child exited"
            assert os.waitpid(lane.pid, 0)[0] == lane.pid
            assert lane.returncode is None
        finally:
            signal.signal(signal.SIGTERM, previous)


def test_empty_cleanup_does_not_start_process_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No lane groups means no discovery command and no native wait."""

    def unexpected(*args: object, **kwargs: object) -> None:
        """Reject process work for an empty owned set."""
        pytest.fail("empty cleanup tried to discover or signal processes")

    monkeypatch.setattr(bounded_suite, "_RUN", unexpected)
    monkeypatch.setattr(bounded_suite.os, "killpg", unexpected)
    bounded_suite.end_lanes([])


def test_native_watch_revalidates_membership_after_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A PID reused outside the pinned group is removed from exit obligations."""

    def other_group(pid: int) -> int:
        """Report a process group the lane never owned."""
        return 999_999

    with contextlib.closing(bounded_suite._Exits()) as exits:
        monkeypatch.setattr(bounded_suite.os, "getpgid", other_group)
        assert not exits.add(os.getpid(), 111_111)
        assert not exits.members


def test_native_watch_accepts_exit_before_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ESRCH between the group snapshot and native registration is already exited."""
    with contextlib.closing(bounded_suite._Exits()) as exits:

        def disappeared(*args: object, **kwargs: object) -> int:
            """Model the native watch racing with the observed member's exit."""
            raise ProcessLookupError("already exited")

        if exits.queue is not None:
            exits.queue.close()

            class GoneQueue:
                """A kqueue registration that loses the exit race."""

                control = staticmethod(disappeared)

                def close(self) -> None:
                    """The mocked queue holds no descriptor."""

            exits.queue = GoneQueue()
        else:
            monkeypatch.setattr(exits, "open_pid", disappeared)
        assert not exits.add(999_999, 111_111)
        assert not exits.members


def test_exited_childless_lane_needs_no_group_signal() -> None:
    """An unreaped zombie leader has no live group member to signal or await."""
    reader, writer = os.pipe()
    lane = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os, sys; os.read(int(sys.argv[1]), 1)",
            str(reader),
        ],
        pass_fds=(reader,),
        start_new_session=True,
    )
    os.close(reader)
    exit_event = ExitEvent(lane.pid)
    try:
        os.write(writer, b"x")
        assert exit_event.ready(10)
        bounded_suite.end_lanes([lane.pid])
        assert os.waitpid(lane.pid, 0)[0] == lane.pid
        assert lane.returncode is None
    finally:
        os.close(writer)
        exit_event.close()
        with contextlib.suppress(ChildProcessError):
            os.waitpid(lane.pid, 0)
        lane.returncode = 0


@pytest.mark.skipif(sys.platform != "linux", reason="Linux public libc pidfd API")
def test_linux_watch_uses_libc_when_python_has_no_pidfd_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The libc descriptor reports real child exit without Python's optional API."""
    if not hasattr(ctypes.CDLL(None), "pidfd_open"):
        pytest.skip("libc has no public pidfd_open")
    monkeypatch.delattr(bounded_suite.os, "pidfd_open", raising=False)
    with pytest.raises(OSError) as failure:
        bounded_suite._open_pidfd(-1)
    assert failure.value.errno == errno.EINVAL
    with (
        lane_family() as (lane, child_exit, _),
        contextlib.closing(bounded_suite._Exits()) as exits,
    ):
        assert exits.add(child_exit.pid, lane.pid)
        bounded_suite.end_lanes([lane.pid])
        assert child_exit.ready(), "libc cleanup returned before native exit"
        assert exits.wait(10) == [child_exit.pid]
        assert os.waitpid(lane.pid, 0)[0] == lane.pid
