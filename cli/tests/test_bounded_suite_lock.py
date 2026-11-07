"""Suite lock ownership and handoff across bounded gate runs."""

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.lanes import bounded_suite

REPO = Path(__file__).resolve().parents[2]
GATE = bounded_suite.BUDGETS["gate"]


@pytest.mark.parametrize("outcome", [0, 1, RuntimeError("lane failed")])
def test_main_owns_the_suite_lock_after_resource_entry_and_target_expansion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: int | Exception
) -> None:
    """The CLI hands its held lock to chunks and releases it on every run outcome."""
    events: list[str] = []
    monkeypatch.delenv("GE_TEST_MAX_LANES", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["bounded_suite.py", "gate", "--suite-lock", "test_one.py"]
    )

    class Suite:
        """Record the CLI's lock ownership without taking the host lock."""

        def __init__(self) -> None:
            """Open only after target expansion and resource entry."""
            events.append("open")

        def acquire(self) -> None:
            """Record exclusive ownership."""
            events.append("acquire")

        def close(self) -> None:
            """Record release on either return or exception."""
            events.append("close")

    def enter(budget: bounded_suite.Budget) -> None:
        """Keep the unchanged gate budget and resource-entry order."""
        assert budget == GATE
        events.append("enter")

    def chunks(targets: list[str]) -> list[list[str]]:
        """Consume the runner flag instead of treating it as a pytest target."""
        assert targets == ["test_one.py"]
        events.append("chunks")
        return [targets]

    def temp() -> str:
        """Give the locked run its private temporary directory."""
        events.append("temp")
        return str(tmp_path)

    def run(
        planned: list[list[str]],
        budget: bounded_suite.Budget,
        args: list[str],
        *,
        lock: Suite,
    ) -> int:
        """Require a held lock on the existing scheduler's optional lock input."""
        assert planned == [["test_one.py"]] and budget == GATE and args == []
        assert isinstance(lock, Suite) and os.environ["TMPDIR"] == str(tmp_path)
        events.append("run")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(bounded_suite, "SuiteLock", Suite, raising=False)
    monkeypatch.setattr(bounded_suite, "make_gate_temp_dir", temp, raising=False)
    monkeypatch.setattr(bounded_suite, "enter", enter)
    monkeypatch.setattr(bounded_suite, "chunks", chunks)
    monkeypatch.setattr(bounded_suite, "run", run)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "old"))
    if isinstance(outcome, Exception):
        with pytest.raises(RuntimeError, match="lane failed"):
            bounded_suite.main()
    else:
        assert bounded_suite.main() == outcome
    assert events == ["enter", "chunks", "temp", "open", "acquire", "run", "close"]


_LOCKED_GATE_HARNESS = """
import os, socket, sys
from scripts import suite_lock
from scripts.lanes import bounded_suite
control = socket.socket(fileno=int(sys.argv[1]))
role, root, runner = sys.argv[2:5]
suite_lock.LOCK_DIRECTORY = root + '/locks'
original_flock = suite_lock.fcntl.flock
turns = set()
original_open = suite_lock._open

def opened(path):
    '''Remember the descriptor that announces a queued contender.'''
    fd = original_open(path)
    if path.endswith('.turn'):
        turns.add(fd)
    return fd

def flock(fd, operation):
    '''Announce only after the contender actually owns its queue turn.'''
    result = original_flock(fd, operation)
    if role == 'waiter' and fd in turns and operation == suite_lock.fcntl.LOCK_EX:
        control.send(b'queued')
    return result

def enter(budget):
    '''Preserve the production cap without host-dependent resource wrappers.'''
    assert (budget.lanes, budget.memory_mb, budget.cpus) == (2, 2048, 2)

original_popen = bounded_suite.subprocess.Popen

def popen(*args, **kwargs):
    '''Let each synthetic pytest child report through the event socket.'''
    return original_popen(*args, **kwargs, pass_fds=(control.fileno(),))

original_run = bounded_suite.run

def run(planned, budget, args, **kwargs):
    '''Run the actual scheduler against event-controlled child processes.'''
    return original_run(planned, budget, args, python=runner, cwd=root, **kwargs)

def one_file_chunks(targets):
    '''Give each target file its own chunk.'''
    return [[target] for target in targets]

suite_lock._open = opened
suite_lock.fcntl.flock = flock
bounded_suite.enter = enter
bounded_suite.chunks = one_file_chunks
bounded_suite.subprocess.Popen = popen
bounded_suite.run = run
os.environ['GE_TEST_MAX_LANES'] = '2'
os.environ['GATE_CONTROL_FD'] = str(control.fileno())
os.environ['GATE_ROLE'] = role
os.environ.pop(bounded_suite.SHARE, None)
targets = sys.argv[5:]
if os.environ.get('GATE_OUTER_WRAPPER') == '1':
    sys.argv = ['bounded_suite.py', 'gate', *targets]
    suite = suite_lock.SuiteLock()
    try:
        suite.acquire()
        status = bounded_suite.main()
    finally:
        suite.close()
else:
    sys.argv = ['bounded_suite.py', 'gate', '--suite-lock', *targets]
    status = bounded_suite.main()
raise SystemExit(status)
"""

_LOCKED_GATE_CHILD = """
import fcntl, os, socket, sys
control = socket.socket(fileno=int(os.environ['GATE_CONTROL_FD']))
label = sys.argv[5]
active = open('active', 'a')
mode = fcntl.LOCK_EX if os.environ['GATE_ROLE'] == 'waiter' else fcntl.LOCK_SH
fcntl.flock(active, mode | fcntl.LOCK_NB)
control.send(('start:' + label).encode())
with open(label + '.fifo', 'rb', buffering=0) as release:
    assert release.read(1) == b'x'
fcntl.flock(active, fcntl.LOCK_UN)
control.send(('end:' + label).encode())
raise SystemExit(int(os.environ['GATE_EXIT_STATUS']))
"""


@pytest.mark.timeout(30, method="signal")
@pytest.mark.parametrize(("waits", "status"), [(False, 0), (True, 0), (True, 2)])
def test_locked_gates_handoff_only_after_all_active_chunks_drain(
    tmp_path: Path, waits: bool, status: int
) -> None:
    """Two real gate processes share the host lock between chunks without overlap."""
    runner = tmp_path / "pytest-child"
    runner.write_text(f"#!{sys.executable}\n" + _LOCKED_GATE_CHILD)
    runner.chmod(0o700)
    labels = ["first", "second", "third", "fourth", "waiting"]
    releases: dict[str, int] = {}
    for label in labels:
        fifo = tmp_path / f"{label}.fifo"
        os.mkfifo(fifo)
        releases[label] = os.open(fifo, os.O_RDWR)
    parent, child = socket.socketpair(type=socket.SOCK_DGRAM)
    parent.settimeout(30)
    processes: list[subprocess.Popen[bytes]] = []

    def start(role: str, targets: list[str]) -> subprocess.Popen[bytes]:
        """Start one bounded CLI with the same isolated lock and native event pipe."""
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _LOCKED_GATE_HARNESS,
                str(child.fileno()),
                role,
                str(tmp_path),
                str(runner),
                *targets,
            ],
            cwd=REPO,
            env=os.environ
            | {
                "PYTHONPATH": str(REPO),
                "GATE_EXIT_STATUS": str(status if role == "waiter" else 0),
                "GATE_OUTER_WRAPPER": "0",
            },
            pass_fds=(child.fileno(),),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        processes.append(process)
        return process

    def event() -> str:
        """Block for a kernel-delivered event, with a one-shot safety deadline."""
        return parent.recv(256).decode()

    def release(label: str) -> None:
        """Finish exactly the child named by the preceding start event."""
        os.write(releases[label], b"x")

    try:
        holder = start("holder", labels[:4])
        assert {event(), event()} == {"start:first", "start:second"}
        if waits:
            waiter = start("waiter", ["waiting"])
            assert event() == "queued"
            release("first")
            assert event() == "end:first"
            release("second")
            assert event() == "end:second"
            assert event() == "start:waiting"
            release("waiting")
            assert event() == "end:waiting"
            assert waiter.wait() == status, waiter.stderr.read().decode()
            assert {event(), event()} == {"start:third", "start:fourth"}
        else:
            release("first")
            assert event() == "end:first"
            assert event() == "start:third"
            release("second")
            assert event() == "end:second"
            assert event() == "start:fourth"
        release("third")
        release("fourth")
        assert {event(), event()} == {"end:third", "end:fourth"}
        assert holder.wait() == 0, holder.stderr.read().decode()
    finally:
        for descriptor in releases.values():
            os.write(descriptor, b"x")
            os.close(descriptor)
        for process in processes:
            if process.returncode is None:
                process.kill()
            process.wait()
            if process.stderr is not None:
                process.stderr.close()
        parent.close()
        child.close()
