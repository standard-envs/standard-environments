"""Exercise same-clone admission through the hook, classifier and bounded runner."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from cli.tests.test_prepush_queue import _Hook
from cli.tests.test_repo_tooling import _hook_make_calls_for_change

PROBES = tuple(
    f"cli/tests/test_clone_{name}.py" for name in ("first", "second", "third", "fourth")
)

# The public interface under test is the classifier's existing bounded invocation;
# it must transfer admission using `--clone-lock PATH`, after resource entry.
_BOOTSTRAP = r'''
import fcntl, json, os, runpy, socket, sys
from pathlib import Path
root = Path(os.environ['GE_CLONE_PROBE_ROOT'])
repo = Path(os.environ['GE_CLONE_PROBE_REPO'])
target = Path(sys.argv[1])
sys.argv = sys.argv[1:]
sys.path[:0] = [str(repo / 'scripts'), str(repo)]
role = os.environ['GE_CLONE_PROBE_ROLE']

def emit(event, **values):
    """Publish an actual process or lock event on a blocking native socket."""
    address = ('127.0.0.1', int(os.environ['GE_CLONE_PROBE_PORT']))
    with socket.create_connection(address) as channel:
        payload = json.dumps(dict(event=event, role=role, pid=os.getpid(), **values))
        channel.sendall((payload + '\n').encode())

opened = {}
original_open = os.open
original_flock = fcntl.flock
announced = False

def open_file(path, *args, **kwargs):
    """Remember the actual inode's pathname without changing lock ownership."""
    fd = original_open(path, *args, **kwargs)
    opened[fd] = os.fsdecode(path)
    return fd

def flock(fd, operation):
    """Expose admission's real queue boundary, including the pre-turn baseline."""
    global announced
    path = opened.get(fd, '')
    clone = Path(path).name.startswith('ge-prepush.lock')
    if role == 'waiter' and clone and not announced:
        if path.endswith('.turn') and operation & fcntl.LOCK_EX:
            result = original_flock(fd, operation)
            announced = True
            emit('queued')
            return result
        if path.endswith('.queue') and operation == fcntl.LOCK_EX:
            has_turn = any(
                Path(name).name.startswith('ge-prepush.lock')
                and name.endswith('.turn')
                for name in opened.values()
            )
            if not has_turn:
                announced = True
                emit('queued')
    return original_flock(fd, operation)

os.open = open_file
fcntl.flock = flock
import suite_lock
suite_lock.LOCK_DIRECTORY = str(root / 'host-locks')
suite_lock._CACHE = str(root / 'cache')
sys.modules['scripts.suite_lock'] = suite_lock
if target.name == 'suite_lock.py':
    raise SystemExit(suite_lock.main())
if target.name == 'bounded_suite.py':
    from scripts.lanes import bounded_suite
    original_run = bounded_suite.run

    def enter(budget):
        """Assert the production per-lane cap while controlling this small probe."""
        assert (budget.lanes, budget.memory_mb, budget.cpus) == (2, 2048, 2)
        emit(
            'resource-entry',
            budget=[budget.lanes, budget.memory_mb, budget.cpus],
            argv=sys.argv,
        )

    def chunks(targets):
        """Replace pytest work only, preserving the real classifier invocation."""
        labels = ('first', 'second', 'third', 'fourth')
        expected = ['cli/tests/test_clone_' + label + '.py' for label in labels]
        assert set(targets) == set(expected), targets
        return [[path] for path in (expected if role == 'holder' else expected[:1])]

    def run(planned, budget, args, **kwargs):
        """Keep native completion, descendant cleanup and lock handoff unchanged."""
        return original_run(
            planned, budget, args, python=str(root / 'pytest-child'), **kwargs
        )

    bounded_suite.enter = enter
    bounded_suite.chunks = chunks
    bounded_suite.run = run
    os.environ.pop(bounded_suite.SHARE, None)
    raise SystemExit(bounded_suite.main())
runpy.run_path(str(target), run_name='__main__')
'''

_CHILD = r"""
import fcntl, json, os, socket, sys
from pathlib import Path
root = Path(os.environ['GE_CLONE_PROBE_ROOT'])
role = os.environ['GE_CLONE_PROBE_ROLE']
label = (
    Path(sys.argv[5]).stem.removeprefix('test_clone_')
    if role == 'holder'
    else 'waiting'
)
active = (root / 'active').open('a')
mode = fcntl.LOCK_SH if role == 'holder' else fcntl.LOCK_EX
fcntl.flock(active, mode | fcntl.LOCK_NB)
values = dict(
    role=role,
    label=label,
    pid=os.getpid(),
    cwd=os.getcwd(),
    content=Path('cli/tests/test_clone_first.py').read_text(),
)
address = ('127.0.0.1', int(os.environ['GE_CLONE_PROBE_PORT']))
with socket.create_connection(address) as channel:
    channel.sendall((json.dumps(dict(event='start', **values)) + '\n').encode())
    assert channel.recv(1) == b'x'
fcntl.flock(active, fcntl.LOCK_UN)
with socket.create_connection(address) as channel:
    channel.sendall((json.dumps(dict(event='end', **values)) + '\n').encode())
"""


def clone_gate_trial(
    tmp_path: Path, *, mutate_checkout: bool = False
) -> dict[str, Any]:
    """Measure one two-gate flow with fresh locks and released chunks."""
    measurement: dict[str, Any] = {}

    def run(
        repo: Path, env: dict[str, str], updates: str
    ) -> subprocess.CompletedProcess[str]:
        """Drive native events while both hooks retain captured outbound refs."""
        root = repo.parent
        shutil.rmtree(repo / ".review")
        bootstrap = root / "bootstrap.py"
        bootstrap.write_text(_BOOTSTRAP)
        runner = root / "pytest-child"
        runner.write_text(f"#!{sys.executable}\n" + _CHILD)
        runner.chmod(0o700)
        python = root / "bin/python3"
        python.write_text(
            f"#!{sys.executable}\n"
            + "import os, sys\n"
            + f"os.execv(sys.executable, [sys.executable, {str(bootstrap)!r}, "
            "*sys.argv[1:]])\n"
        )
        python.chmod(0o700)
        uv = root / "bin/uv"
        uv.write_text(
            f"#!{sys.executable}\n"
            + "import os, sys\n"
            + "args = sys.argv[1:]\n"
            + "if len(args) > 2 and args[:2] == ['run', 'python'] "
            + "and args[2].endswith('/lanes/bounded_suite.py'):\n"
            + f"    os.execv(sys.executable, [sys.executable, {str(bootstrap)!r}, "
            "*args[2:]])\n"
        )
        uv.chmod(0o700)
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(30)
        env = env | {
            "GE_CLONE_PROBE_ROOT": str(root),
            "GE_CLONE_PROBE_REPO": str(repo),
            "GE_CLONE_PROBE_PORT": str(server.getsockname()[1]),
            "GE_TEST_MAX_LANES": "2",
        }
        hooks: list[_Hook] = []
        channels: dict[str, socket.socket] = {}
        runners: set[int] = set()
        events: list[dict[str, Any]] = []
        completed = False

        def start(role: str) -> _Hook:
            """Launch the unchanged hook with its original outbound update manifest."""
            hook = _Hook(repo, env | {"GE_CLONE_PROBE_ROLE": role}, updates)
            hooks.append(hook)
            return hook

        def event() -> dict[str, Any]:
            """Block for an emitted event, recording its monotonic receipt time."""
            channel, _address = server.accept()
            channel.settimeout(30)
            with channel.makefile("r") as stream:
                value = json.loads(stream.readline())
            value["time"] = time.monotonic()
            events.append(value)
            if value["event"] == "start":
                channels[value["label"]] = channel
            else:
                channel.close()
            if value["event"] == "resource-entry":
                runners.add(value["pid"])
            return value

        def next_work() -> dict[str, Any]:
            """Ignore diagnostic resource events, never rereading unchanged state."""
            while True:
                value = event()
                if value["event"] != "resource-entry":
                    return value

        try:
            holder = start("holder")
            initial = [next_work(), next_work()]
            assert {(value["event"], value.get("label")) for value in initial} == {
                ("start", "first"),
                ("start", "second"),
            }
            if mutate_checkout:
                (repo / PROBES[0]).write_text("VALUE = 99\n")
                subprocess.run(
                    ["git", "commit", "-qam", "change checkout while gate runs"],
                    cwd=repo,
                    check=True,
                )
            waiter = start("waiter")
            queued = next_work()
            assert queued["event"] == "queued", queued
            for label in ("first", "second"):
                channels[label].sendall(b"x")
            ended: set[str] = set()
            while len(ended) < 5:
                value = next_work()
                if value["event"] == "start":
                    channels[value["label"]].sendall(b"x")
                elif value["event"] == "end":
                    ended.add(value["label"])
            holder_result, waiter_result = holder.finish(), waiter.finish()
            assert holder_result.returncode == 0, holder_result.stdout
            assert waiter_result.returncode == 0, waiter_result.stdout
            completed = True
            waiting = next(
                value["time"]
                for value in events
                if value["event"] == "start" and value["label"] == "waiting"
            )
            measurement.update(
                {
                    "pending_holder_chunks_before_waiter": sum(
                        value["event"] == "start"
                        and value.get("label") in {"third", "fourth"}
                        and value["time"] < waiting
                        for value in events
                    ),
                    "queue_to_waiter_ms": (waiting - queued["time"]) * 1000,
                    "events": events,
                    "repo": str(repo),
                    "budget": {"lanes": 2, "memory_mb": 2048, "cpus": 2},
                    "holder_output": holder_result.stdout,
                    "waiter_output": waiter_result.stdout,
                }
            )
            return holder_result
        finally:
            for channel in channels.values():
                with suppress(OSError):
                    channel.sendall(b"x")
                channel.close()
            for pid in runners if not completed else ():
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGTERM)
            for hook in hooks:
                hook.stop()
            server.close()

    _hook_make_calls_for_change(tmp_path, PROBES, hook_runner=run)
    return measurement


@pytest.mark.timeout(40, method="signal")
@pytest.mark.parametrize("mutate_checkout", [False, True])
def test_same_clone_gate_yields_before_pending_chunks_and_retains_outbound_tree(
    tmp_path: Path, mutate_checkout: bool
) -> None:
    """A queued push gets the next turn while gates read immutable trees."""
    result = clone_gate_trial(tmp_path, mutate_checkout=mutate_checkout)
    assert result["pending_holder_chunks_before_waiter"] == 0, result
    starts = [event for event in result["events"] if event["event"] == "start"]
    assert all(event["content"] == "VALUE = 2\n" for event in starts), result
    assert all(event["cwd"] != result["repo"] for event in starts), result
    entries = [
        event for event in result["events"] if event["event"] == "resource-entry"
    ]
    assert all("--clone-lock" in event["argv"] for event in entries), result
