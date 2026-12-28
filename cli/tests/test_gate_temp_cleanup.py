"""A gate's throwaway folders leave with the gate: on clean exit, on failure, and
when a lane kills the gate's process group with SIGTERM."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import pwd
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import types
from pathlib import Path
from uuid import uuid4

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from scripts import gate_temp  # noqa: E402
from scripts.gate_temp import (  # noqa: E402
    GATE_ROOT_ENV,
    OWNER_FILE,
    enclosing_gate_folder,
    forget_child,
    forget_lane,
    gate_root,
    gate_temp_dir,
    prune_gate_temp_dirs,
    record_child,
    record_lane,
)

# Another test file may leave `scripts/` on `sys.path`; `run_touched_tests` would then
# load a second `gate_temp` with its own open scopes.
sys.modules["gate_temp"] = gate_temp

#: A gate that runs one command through `run()`; its recipe writes both pids, reports
#: ready, and the command ignores TERM so only a group stop ends it.
GATE_WITH_A_COMMAND = (
    "import os, sys\n"
    "sys.path.insert(0, os.getcwd())\n"
    "from scripts import gate_temp, run_touched_tests\n"
    "script = sys.argv[5] + '.py'\n"
    "open(script, 'w').write(sys.argv[6])\n"
    "recipe = sys.argv[7] + '.py'\n"
    "open(recipe, 'w').write(sys.argv[8])\n"
    "with gate_temp.gate_temp_dir('ge-prepush-tree-', root=sys.argv[1]):\n"
    "    run_touched_tests.run(\n"
    "        [sys.executable, script, sys.argv[2], sys.argv[4], sys.argv[3], recipe],\n"
    "        pass_fds=(int(sys.argv[2]), int(sys.argv[3])),\n"
    "    )\n"
)

#: The command: it ignores TERM, starts the recipe that holds the pipe, and closes its
#: own copies so EOF follows the recipe's death alone.
FORWARDED_COMMAND = (
    "import os, signal, subprocess, sys, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "subprocess.Popen(\n"
    "    [sys.executable, sys.argv[4], sys.argv[2], sys.argv[1], sys.argv[3]],\n"
    "    pass_fds=(int(sys.argv[1]), int(sys.argv[3])),\n"
    ")\n"
    "os.close(int(sys.argv[1]))\n"
    "os.close(int(sys.argv[3]))\n"
    "time.sleep(60)\n"
)

#: The recipe: default TERM, both pids and readiness, then it holds the pipe sleeping.
FORWARDED_RECIPE = (
    "import os, signal, sys, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
    "open(sys.argv[1], 'w').write(f'{os.getppid()} {os.getpid()}')\n"
    "os.write(int(sys.argv[2]), b'g')\n"
    "time.sleep(60)\n"
)


def _gate_root(tmp_path: Path) -> Path:
    """A gate temp root of the test's own, so every folder it sees is its own."""
    root = tmp_path / "ge-gate-tmp" / REPO.name
    root.mkdir(parents=True)
    return root


def _readable(descriptor: int, seconds: float = 30) -> None:
    """Wait for bytes on *descriptor*, failing rather than hanging on a dead child."""
    assert select.select([descriptor], [], [], seconds)[0], "the child never wrote"


def _pidfd(pid: int) -> int:
    """Linux pidfd for *pid*, via os.pidfd_open or libc when CPython has no wrapper."""
    if opener := getattr(os, "pidfd_open", None):
        return opener(pid)
    library = ctypes.CDLL(None, use_errno=True)
    native = library.pidfd_open
    native.argtypes = (ctypes.c_int, ctypes.c_uint)
    native.restype = ctypes.c_int
    descriptor = native(pid, 0)
    if descriptor < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return descriptor


class _ExitWatch:
    """The kernel exit event for one pid, opened before the kill."""

    def __init__(self, pid: int) -> None:
        """Register pidfd or kqueue NOTE_EXIT while the process is still alive."""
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
            self.fd = _pidfd(pid)

    def wait(self, seconds: float) -> bool:
        """Block until the process exits or *seconds* pass."""
        if self.queue is not None:
            return bool(self.queue.control(None, 1, seconds))
        assert self.fd is not None
        return bool(select.select([self.fd], [], [], seconds)[0])

    def close(self) -> None:
        """Release the watch."""
        if self.queue is not None:
            self.queue.close()
        if self.fd is not None:
            os.close(self.fd)


def _claim(folder: Path) -> None:
    """Write *folder*'s owner marker as a running gate does: this pid and identity."""
    (folder / OWNER_FILE).write_text(gate_temp._marker_text(os.getpid()))


def test_a_gate_folder_is_removed_on_a_clean_exit(tmp_path, monkeypatch) -> None:
    """The ordinary path takes the folder and its owner marker with it."""
    root = _gate_root(tmp_path)
    with gate_temp_dir("ge-bounded-suite-", root=root) as folder:
        assert folder.is_dir()
        assert (folder / OWNER_FILE).read_text().split()[0] == str(os.getpid())
        made = folder
    assert not made.exists()
    assert list(root.glob("ge-bounded-suite-*")) == []


def _bare_env(**extra: str) -> dict[str, str]:
    """The hook's environment: the bare interpreter, with no workspace venv or path."""
    dropped = ("VIRTUAL_ENV", "PYTHONPATH", "UV_PROJECT_ENVIRONMENT", "PYTHONHOME")
    clean = {name: value for name, value in os.environ.items() if name not in dropped}
    return {**clean, **extra}


def _own_repo(tmp_path: Path) -> Path:
    """A repository of the test's own: a test never registers a worktree in ours."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        ],
        cwd=repo,
        check=True,
    )
    return repo


def test_a_gate_tree_is_removed_when_the_gate_is_killed(tmp_path, monkeypatch) -> None:
    """Killing the gate's process group with SIGTERM leaves no folder and no
    worktree registration, which is how the disk filled: today both survive."""
    root = _gate_root(tmp_path)
    repo = _own_repo(tmp_path)
    script = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from scripts.gate_temp import gate_temp_dir\n"
        f"with gate_temp_dir('ge-prepush-tree-', root=Path({str(root)!r})) as folder:\n"
        "    tree = folder / 'tree'\n"
        "    subprocess.run(['git', 'worktree', 'add', '--detach', '--quiet',\n"
        "                    str(tree), 'HEAD'], check=True)\n"
        "    print(folder, flush=True)\n"
        "    time.sleep(120)\n"
    )
    started = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=repo,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
        env=dict(os.environ),
    )
    try:
        assert started.stdout is not None
        folder = Path(started.stdout.readline().strip())
        assert folder.is_dir() and (folder / "tree" / ".git").exists()
        os.killpg(os.getpgid(started.pid), signal.SIGTERM)
        started.wait(timeout=60)
    finally:
        if started.poll() is None:
            os.killpg(os.getpgid(started.pid), signal.SIGKILL)

    assert not folder.exists(), "the killed gate left its tree folder behind"
    listed = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert str(folder / "tree") not in listed


def test_a_gate_tree_is_removed_while_a_child_still_writes(tmp_path) -> None:
    """A writer the earlier handler must stop first: the folder is still whole when
    that handler runs, and both it and the registration go afterwards."""
    root = _gate_root(tmp_path)
    repo = _own_repo(tmp_path)
    marker = tmp_path / "stop.json"
    script = (
        "import json, os, signal, subprocess, sys, threading, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from scripts.gate_temp import gate_temp_dir\n"
        "folder = None\n"
        "writing = threading.Event()\n"
        "writing.set()\n"
        "def stop(number, frame):\n"
        '    """Record the folder\'s state, then stop the writer."""\n'
        "    Path(os.environ['STOP_MARKER']).write_text(json.dumps({\n"
        "        'folder_present': folder is not None and folder.is_dir()}))\n"
        "    writing.clear()\n"
        "    raise SystemExit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "try:\n"
        "    with gate_temp_dir('ge-prepush-tree-',\n"
        f"                        root=Path({str(root)!r})) as held:\n"
        "        folder = held\n"
        "        tree = folder / 'tree'\n"
        "        subprocess.run(['git', 'worktree', 'add', '--detach', '--quiet',\n"
        "                        str(tree), 'HEAD'], check=True)\n"
        "        print(folder, flush=True)\n"
        "        def write():\n"
        '            """Write until the stop handler clears it."""\n'
        "            target = folder / 'writer.log'\n"
        "            while writing.is_set():\n"
        "                target.write_text('x' * 4096)\n"
        "                time.sleep(0.01)\n"
        "        threading.Thread(target=write, daemon=True).start()\n"
        "        time.sleep(120)\n"
        "finally:\n"
        "    print('cleaned' if not folder.exists() else 'leaked', flush=True)\n"
    )
    started = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
        cwd=repo,
        env={**os.environ, "STOP_MARKER": str(marker)},
    )
    try:
        assert started.stdout is not None
        folder = Path(started.stdout.readline().strip())
        assert (folder / "tree" / ".git").exists()
        os.killpg(os.getpgid(started.pid), signal.SIGTERM)
        assert started.stdout.readline().strip() == "cleaned", (
            "the child left its own folder behind"
        )
        started.wait(timeout=60)
    finally:
        if started.poll() is None:
            os.killpg(os.getpgid(started.pid), signal.SIGKILL)

    assert json.loads(marker.read_text())["folder_present"] is True, (
        "the folder was removed before the earlier handler stopped its writer"
    )
    assert not folder.exists(), "the killed gate left a folder a child was writing to"
    listed = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert str(folder / "tree") not in listed


def test_a_nested_scope_lands_under_the_recorded_root(tmp_path, monkeypatch) -> None:
    """A gate that stepped into its pushed tree keeps the root it started from, so a
    nested contracts folder is still under the folder the next gate prunes."""
    root = _gate_root(tmp_path)
    monkeypatch.setenv(GATE_ROOT_ENV, str(root))
    pushed = root / "ge-prepush-tree-inner" / "tree"
    pushed.mkdir(parents=True)

    monkeypatch.chdir(pushed)
    with gate_temp_dir("ge-prepush-contracts-") as inner:
        assert inner.parent == root
    assert not inner.exists()


def test_an_ignored_signal_leaves_its_scope_in_use(tmp_path) -> None:
    """A caller that ignores SIGHUP keeps running, so its folder stays: cleaning it
    would delete scratch the gate is still writing to."""
    root = _gate_root(tmp_path)
    script = (
        "import signal, sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from scripts.gate_temp import gate_temp_dir\n"
        "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
        f"with gate_temp_dir('ge-prepush-tree-', root=Path({str(root)!r})) as folder:\n"
        "    print(folder, flush=True)\n"
        "    time.sleep(1.5)\n"
        "    print('alive' if folder.is_dir() else 'removed', flush=True)\n"
    )
    started = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=REPO,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert started.stdout is not None
        folder = Path(started.stdout.readline().strip())
        os.killpg(os.getpgid(started.pid), signal.SIGHUP)
        assert started.stdout.readline().strip() == "alive"
    finally:
        started.wait(timeout=60)
    assert not folder.exists()


def test_every_nested_scope_is_cleaned_before_a_signal_ends_the_gate(tmp_path) -> None:
    """An outer scope whose signal has no earlier handler reaps every open scope,
    the inner one included, before the process dies."""
    root = _gate_root(tmp_path)
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from scripts.gate_temp import gate_temp_dir\n"
        "with gate_temp_dir('ge-prepush-tree-',\n"
        f"                    root=Path({str(root)!r})) as outer:\n"
        "    with gate_temp_dir('ge-prepush-contracts-',\n"
        f"                        root=Path({str(root)!r})) as inner:\n"
        "        print(outer, inner, flush=True)\n"
        "        time.sleep(120)\n"
    )
    started = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=REPO,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert started.stdout is not None
        outer, inner = (Path(part) for part in started.stdout.readline().split())
        assert outer.is_dir() and inner.is_dir()
        os.killpg(os.getpgid(started.pid), signal.SIGTERM)
        started.wait(timeout=60)
    finally:
        if started.poll() is None:
            os.killpg(os.getpgid(started.pid), signal.SIGKILL)

    assert not outer.exists(), "the outer scope survived"
    assert not inner.exists(), "the inner scope survived"


def test_a_stale_registration_waits_while_its_lanes_run(tmp_path, monkeypatch) -> None:
    """A SIGKILLed owner's workers keep running in their own sessions; their tree must
    not be pulled out from under them."""
    root = _gate_root(tmp_path)
    repo = _own_repo(tmp_path)
    real_run = gate_temp.subprocess.run

    def in_repo(command, *args, **kwargs):
        """Run the module's git in the test's own repository."""
        return real_run(command, *args, **{**kwargs, "cwd": repo})

    folder = root / "ge-prepush-tree-stale"
    folder.mkdir()
    (folder / OWNER_FILE).write_text("999999999\n")
    tree = folder / "tree"
    subprocess.run(
        ["git", "worktree", "add", "--detach", "--quiet", str(tree), "HEAD"],
        cwd=repo,
        check=True,
    )
    record_lane(folder, os.getpid())
    monkeypatch.setattr(gate_temp, "_registrations", lambda: [tree])
    monkeypatch.setattr(gate_temp.subprocess, "run", in_repo)

    assert str(tree) not in [str(path) for path in prune_gate_temp_dirs(root=root)]
    assert tree.is_dir()
    listed = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert str(tree) in listed, "the lane's checkout left git"

    forget_lane(folder, os.getpid())
    prune_gate_temp_dirs(root=root)
    assert not tree.exists()
    listed = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert str(tree) not in listed


def test_the_gate_root_honours_the_recorded_one(tmp_path, monkeypatch) -> None:
    """A suite opened inside a pushed tree keeps the root its gate recorded."""
    recorded = tmp_path / "recorded"
    recorded.mkdir()
    monkeypatch.setenv(GATE_ROOT_ENV, str(recorded))
    monkeypatch.chdir(recorded)

    assert gate_root() == recorded
    assert gate_root(root=tmp_path) == tmp_path


def test_a_cleaned_scope_is_left_alone_while_its_lanes_run(tmp_path) -> None:
    """A lane in its own session keeps writing after the owner is signalled, so the
    in-process reaping must skip the folder its pid is recorded under."""
    root = _gate_root(tmp_path)
    folder = root / "ge-bounded-suite-busy"
    folder.mkdir()
    (folder / OWNER_FILE).write_text(f"{os.getpid()}\n")
    record_lane(folder, os.getpid())

    assert prune_gate_temp_dirs(root=root) == []
    assert folder.is_dir()


def test_a_running_lane_is_recorded_until_its_group_ends(tmp_path, monkeypatch) -> None:
    """Through the scheduler, not a hand-written marker: a lane's pid is recorded in
    the suite folder and in the checkout it runs in while it works, and gone after."""
    from scripts.lanes import bounded_suite

    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-scheduler"
    tree = folder / "tree"
    tree.mkdir(parents=True)
    seen: list[tuple[Path, int]] = []
    dropped: list[tuple[Path, int]] = []
    monkeypatch.setattr(
        bounded_suite, "record_lane", lambda where, pid, *_: seen.append((where, pid))
    )
    monkeypatch.setattr(
        bounded_suite, "forget_lane", lambda where, pid: dropped.append((where, pid))
    )
    (tree / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    probe = tree / "test_a.py"
    probe.write_text("import time\n\n\ndef test_slow() -> None:\n    time.sleep(0.4)\n")
    code = bounded_suite.run(
        [[str(probe)]], bounded_suite.Budget("t", 1, 512, 1), [], cwd=str(tree)
    )

    assert code == 0
    # The checkout it runs in is vouched for, as is the suite's own scratch.
    assert (folder, seen[0][1]) in seen, seen
    assert sorted(set(seen)) == sorted(set(dropped)), (seen, dropped)


def test_the_bare_hook_interpreter_can_import_the_gate_helper(tmp_path) -> None:
    """The pre-push task gives the gate `uv run --no-project` Python, which has no
    workspace packages on its path: the helper must still load and identify a pid."""
    done = subprocess.run(
        [
            "uv",
            "run",
            "--no-project",
            "python",
            "-c",
            "import sys; sys.path.insert(0, {scripts!r}); import gate_temp, os;"
            "print(gate_temp._identity(os.getpid()) is not None)".format(
                scripts=str(REPO / "scripts")
            ),
        ],
        # A fresh checkout, as the hook's bare interpreter sees one: no .venv, so no
        # workspace package on the path.
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=180,
        env=_bare_env(),
    )

    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == "True"


def test_the_bare_gate_interpreter_prunes_through_the_entry_point(tmp_path) -> None:
    """The `--run-gate` entry point prunes on start under the bare interpreter the hook
    gives it, in the folder that run owns — the check a push needs before any test."""
    cache = Path(pwd.getpwuid(os.geteuid()).pw_dir) / ".cache" / "ge-gate-tmp"
    run_root = cache / tmp_path.name
    stale = run_root / f"ge-prepush-tree-pytest-{uuid4().hex[:8]}"
    try:
        stale.mkdir(parents=True)
    except OSError:  # pragma: no cover - a read-only account
        pytest.skip("the gate cache is not writable here")
    (stale / OWNER_FILE).write_text("999999999\n")
    paths = tmp_path / "paths.json"
    paths.write_text('{"version": 2, "groups": []}\n', encoding="utf-8")
    gate = REPO / "scripts" / "run_touched_tests.py"
    done = subprocess.run(
        ["uv", "run", "--no-project", "python", str(gate), "--run-gate", str(paths)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=180,
        # A TMPDIR that is itself a gate root would be inherited as the run's root;
        # this run owns the folder named for its own tree.
        env=_bare_env(TMPDIR=str(tmp_path / "plain")),
    )
    gone = not stale.exists()
    shutil.rmtree(stale, ignore_errors=True)

    assert done.returncode == 0, done.stderr[-2000:]
    assert gone, "the entry point did not prune the stale folder"


def test_a_lane_is_recorded_at_its_process_start(tmp_path, monkeypatch) -> None:
    """The lane's own start is the one watched, and its pid reaches disk in the record
    call: a stop is held until then, so nothing can act on an unrecorded lane."""
    from scripts.lanes import bounded_suite

    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-early"
    tree = folder / "tree"
    tree.mkdir(parents=True)
    (tree / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    probe = tree / "test_a.py"
    probe.write_text("def test_ok() -> None:\n    assert True\n")
    starts: list[int] = []
    records: list[tuple[int, bool]] = []
    real_popen = bounded_suite.subprocess.Popen
    real_record = bounded_suite.record_lane

    def watched(command, **kwargs):
        """Note the lane's start alone: the runner's ps probes are not lane starts."""
        child = real_popen(command, **kwargs)
        if kwargs.get("start_new_session"):
            starts.append(child.pid)
        return child

    def record(where, pid, *group):
        """Record as the runner does, noting the marker the same call left."""
        real_record(where, pid, *group)
        records.append((pid, (where / "lanes" / str(pid)).is_file()))

    monkeypatch.setattr(bounded_suite.subprocess, "Popen", watched)
    monkeypatch.setattr(bounded_suite, "record_lane", record)
    bounded_suite.run(
        [[str(probe)]], bounded_suite.Budget("t", 1, 512, 1), [], cwd=str(tree)
    )

    assert len(starts) == 1, f"the lane's own start was not the one watched: {starts}"
    assert records, "the started lane was never recorded"
    assert all(pid == starts[0] for pid, _ in records), records
    assert all(written for _, written in records), records


def test_a_lane_whose_leader_exited_is_live_while_its_group_runs(tmp_path) -> None:
    """A leader that exits leaves subprocesses in its group behind: the marker names
    the group too, so the prune keeps the checkout they still use."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-group"
    folder.mkdir()
    (folder / OWNER_FILE).write_text("999999999\n")
    # The launcher's shape: the leader forks a worker in its own session and exits, so
    # the group outlives the pid the marker names.
    leader = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os, sys, time\n"
            "pid = os.fork()\n"
            "if pid == 0:\n"
            "    print(os.getpid(), flush=True)\n"
            "    time.sleep(60)\n"
            "    os._exit(0)\n"
            "sys.exit(0)\n",
        ],
        start_new_session=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    member_pid = int(leader.stdout.readline().strip()) if leader.stdout else 0
    try:
        group = leader.pid
        shares = os.getpgid(member_pid) == group
        assert shares, "the worker must share its leader's group"
        leader.wait()  # the leader is gone; its group still has the worker
        assert gate_temp.group_alive(group), "the live worker's group was lost"
        lanes = folder / "lanes"
        lanes.mkdir()
        (lanes / str(group)).write_text(f"{group} - {group}", encoding="utf-8")

        removed = prune_gate_temp_dirs(root=root)

        assert folder not in removed, "a live group's checkout was taken"
        assert folder.is_dir()
    finally:
        leader.kill()
        leader.wait()
        with contextlib.suppress(ProcessLookupError):
            os.kill(member_pid, 9)


def test_a_lane_that_became_a_zombie_reads_as_dead(tmp_path) -> None:
    """A lane that exited but was never reaped writes nothing, so its folder is
    leftover: the pid is there, the process is not."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-zombie"
    folder.mkdir()
    (folder / OWNER_FILE).write_text("999999999\n")
    lanes = folder / "lanes"
    lanes.mkdir()
    # The handler is in place and SIGCHLD is blocked before the fork: a child that ends
    # at once would otherwise deliver its signal into a default that drops it.
    exited = threading.Event()
    previous_handler = signal.signal(signal.SIGCHLD, lambda *_: exited.set())
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGCHLD})
    pid = os.fork()
    if pid == 0:  # pragma: no cover - the child ends at once
        os._exit(0)
    try:
        # Delivering the pending signal is the event; no poll is needed.
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        assert exited.wait(10), "the child never exited"
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        assert state.startswith("Z"), f"the child is not a zombie: {state!r}"
        (lanes / str(pid)).write_text(str(pid))
        removed = prune_gate_temp_dirs(root=root)
        assert folder in removed, "an ended lane kept its folder alive"
    finally:
        signal.signal(signal.SIGCHLD, previous_handler)
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        os.waitpid(pid, 0)


def test_a_command_the_gate_started_keeps_its_folder_until_it_ends(
    tmp_path, monkeypatch
) -> None:
    """Through the gate's own `run()`, not a hand-written record: the child lands in
    every open scope, and a prune in another process reads its marker, not memory."""
    from scripts import run_touched_tests

    root = _gate_root(tmp_path)
    release_r, release_w = os.pipe()
    recorded: list[int] = []
    written = threading.Event()
    real_record = run_touched_tests.record_child_in_scopes

    def record(pid: int) -> None:
        """Record the child, then tell the test its marker is in place."""
        real_record(pid)
        recorded.append(pid)
        written.set()

    monkeypatch.setattr(run_touched_tests, "record_child_in_scopes", record)
    worker = threading.Thread(
        target=lambda: run_touched_tests.run(
            [
                sys.executable,
                "-c",
                "import os, sys\nos.read(int(sys.argv[1]), 1)\n",
                str(release_r),
            ],
            pass_fds=(release_r,),
        ),
        daemon=True,
    )
    try:
        with gate_temp_dir("ge-prepush-contracts-", root=root) as folder:
            worker.start()
            assert written.wait(10), "the child was never recorded"
            assert recorded and (folder / gate_temp.CHILDREN_DIR).is_dir()
            # Another process sees the marker alone, and it must carry the folder.
            gate_temp._CHILDREN.clear()
            assert gate_temp._children_alive(folder), "the marker does not carry it"
            gate_temp._clean_all()
            assert folder.is_dir(), "the folder went while its child still ran"
            os.write(release_w, b"1")
            worker.join(10)
            assert not worker.is_alive()
            assert not list((folder / gate_temp.CHILDREN_DIR).glob("*"))
            assert folder.is_dir(), "a finished scope kept its folder"
    finally:
        for descriptor in (release_r, release_w):
            with contextlib.suppress(OSError):
                os.close(descriptor)
        worker.join(10)
        if worker.is_alive():  # pragma: no cover - a stuck child is the test's fault
            raise AssertionError("the gate's command never ended")


def test_a_command_is_recorded_in_every_open_scope(tmp_path, monkeypatch) -> None:
    """Nested scopes: the child lands in the outer tree's folder and the inner scratch,
    so neither can go while it runs."""
    from scripts import run_touched_tests

    root = _gate_root(tmp_path)
    release_r, release_w = os.pipe()
    recorded = threading.Event()
    real_record = run_touched_tests.record_child_in_scopes

    def record(pid: int) -> None:
        """Record the child, then tell the test its markers are in place."""
        real_record(pid)
        recorded.set()

    def markers(folder: Path) -> list[str]:
        """The child markers a folder holds."""
        return sorted(path.name for path in (folder / gate_temp.CHILDREN_DIR).glob("*"))

    monkeypatch.setattr(run_touched_tests, "record_child_in_scopes", record)
    worker = threading.Thread(
        target=lambda: run_touched_tests.run(
            [
                sys.executable,
                "-c",
                "import os, sys\nos.read(int(sys.argv[1]), 1)\n",
                str(release_r),
            ],
            pass_fds=(release_r,),
        ),
        daemon=True,
    )
    try:
        with (
            gate_temp_dir("ge-prepush-tree-", root=root) as tree_scope,
            gate_temp_dir("ge-prepush-contracts-", root=root) as scratch,
        ):
            worker.start()
            assert recorded.wait(10), "the child was never recorded"
            assert markers(tree_scope) == markers(scratch) != []
            # Another process sees only the markers: both folders must survive.
            gate_temp._CHILDREN.clear()
            gate_temp._clean_all()
            assert tree_scope.is_dir() and scratch.is_dir()
            os.write(release_w, b"1")
            worker.join(10)
            assert not worker.is_alive()
    finally:
        with contextlib.suppress(OSError):
            os.write(release_w, b"1")
        for descriptor in (release_r, release_w):
            with contextlib.suppress(OSError):
                os.close(descriptor)
        worker.join(10)
        if worker.is_alive():  # pragma: no cover - a stuck child is the test's fault
            raise AssertionError("the gate's command never ended")


def test_an_interrupt_ends_the_commands_own_tree(tmp_path, monkeypatch) -> None:
    """A stop that reaches the gate alone ends the recipes make started with it: the
    command leads its own group and that whole group takes the kill."""
    from scripts import run_touched_tests

    root = _gate_root(tmp_path)
    ready_r, ready_w = os.pipe()
    gone_r, gone_w = os.pipe()
    grandchild = tmp_path / "grandchild"
    real_popen = run_touched_tests.subprocess.Popen
    interrupted: list[bool] = []

    class Interrupting:
        """The real command, whose first wait is the interrupt this test sends."""

        def __init__(self, real: subprocess.Popen) -> None:
            """Wrap the command process *real* started."""
            self.real = real

        def __getattr__(self, name: str) -> object:
            """Every other attribute is the Popen's own."""
            return getattr(self.real, name)

        def wait(self, *args: object, **kwargs: object) -> int:
            """Interrupt the first wait once the command has started its recipe."""
            if not interrupted:
                interrupted.append(True)
                _readable(ready_r)
                assert os.read(ready_r, 1) == b"g", "the command never started"
                raise KeyboardInterrupt
            return self.real.wait(*args, **kwargs)

    def started(command: list[str], **options: object) -> subprocess.Popen:
        """Start the real child; only this test's own command gets the interrupt view,
        so the gate's `ps` probes still run through their own Popen."""
        child = real_popen(command, **options)
        return Interrupting(child) if "pass_fds" in options else child

    script = (
        "import os, subprocess, sys, time\n"
        "recipe = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
        "    pass_fds=(int(sys.argv[3]),),\n"
        ")\n"
        "open(sys.argv[1], 'w').write(str(recipe.pid))\n"
        "os.write(int(sys.argv[2]), b'g')\n"
        "time.sleep(60)\n"
    )
    monkeypatch.setattr(run_touched_tests.subprocess, "Popen", started)
    try:
        with (
            pytest.raises(KeyboardInterrupt),
            gate_temp_dir("ge-prepush-contracts-", root=root),
        ):
            run_touched_tests.run(
                [
                    sys.executable,
                    "-c",
                    script,
                    str(grandchild),
                    str(ready_w),
                    str(gone_w),
                ],
                pass_fds=(ready_w, gone_w),
            )
        os.close(ready_w)
        os.close(gone_w)
        # Both writers hold the pipe: EOF means the command and its recipe are gone.
        assert select.select([gone_r], [], [], 10)[0], "the recipe outlived the command"
        assert os.read(gone_r, 1) == b""
        assert int(grandchild.read_text()) > 0
    finally:
        for descriptor in (ready_r, ready_w, gone_r, gone_w):
            with contextlib.suppress(OSError):
                os.close(descriptor)


def test_a_stop_sent_to_the_gate_reaches_the_commands_group(tmp_path) -> None:
    """The command leads its own group, so a stop for the gate must be forwarded to it;
    otherwise the recipe outlives the gate it was started for."""
    root = _gate_root(tmp_path)
    ready_r, ready_w = os.pipe()
    gone_r, gone_w = os.pipe()
    pid_file = tmp_path / "command"
    script = tmp_path / "forwarded-command"
    recipe = tmp_path / "forwarded-recipe"
    gate = subprocess.Popen(
        [
            sys.executable,
            "-c",
            GATE_WITH_A_COMMAND,
            str(root),
            str(ready_w),
            str(gone_w),
            str(pid_file),
            str(script),
            FORWARDED_COMMAND,
            str(recipe),
            FORWARDED_RECIPE,
        ],
        cwd=str(REPO),
        start_new_session=True,
        pass_fds=(ready_w, gone_w),
    )
    try:
        _readable(ready_r)
        assert os.read(ready_r, 1) == b"g", "the gate's command never started"
        os.close(ready_w)
        os.close(gone_w)
        os.killpg(gate.pid, signal.SIGTERM)

        assert select.select([gone_r], [], [], 10)[0], "the recipe outlived the gate"
        assert os.read(gone_r, 1) == b""
        assert gate.wait(10) == -signal.SIGTERM
    finally:
        for descriptor in (ready_r, ready_w, gone_r, gone_w):
            with contextlib.suppress(OSError):
                os.close(descriptor)
        if gate.poll() is None:  # pragma: no cover - the gate failed to stop
            gate.kill()
            gate.wait()
        if pid_file.exists():
            # A regressed forward leaves the command and its recipe running: end both.
            for text in pid_file.read_text().split():
                with contextlib.suppress(ProcessLookupError, ValueError):
                    os.killpg(int(text), signal.SIGKILL)


def test_a_command_outside_a_scope_stays_in_the_gates_group(
    tmp_path, monkeypatch
) -> None:
    """With no scope open there is no marker or handler, so a command keeps the gate's
    group: a stop sent to that group still ends it."""
    from scripts import run_touched_tests

    seen: list[dict] = []
    real_popen = run_touched_tests.subprocess.Popen

    def watched(command, **options):
        """Note the options each command was started with."""
        seen.append(dict(options))
        return real_popen(command, **options)

    starts: list[bool] = []
    real_child_start = gate_temp.child_start

    def held() -> object:
        """Note that the runner held the stops for a child it records."""
        starts.append(True)
        return real_child_start()

    monkeypatch.setattr(run_touched_tests.subprocess, "Popen", watched)
    monkeypatch.setattr(run_touched_tests, "child_start", held)
    run_touched_tests.run([sys.executable, "-c", "import sys; sys.exit(0)"])
    assert not starts, "an unrecorded command held the stops"
    with gate_temp_dir("ge-prepush-tree-", root=_gate_root(tmp_path)):
        run_touched_tests.run([sys.executable, "-c", "import sys; sys.exit(0)"])

    assert seen[0].get("process_group") is None, "an unrecorded command was isolated"
    assert seen[1].get("process_group") == 0, "a recorded command kept the gate's group"
    assert starts == [True], "the recorded command's start was not held"


def test_an_interrupt_kills_a_command_that_ignores_the_stop(
    tmp_path, monkeypatch
) -> None:
    """A command that ignores SIGTERM must not outlive a second interrupt: the stop that
    escapes the cleanup wait KILLs its group, while the interrupt still propagates."""
    from scripts import run_touched_tests

    root = _gate_root(tmp_path)
    ready_r, ready_w = os.pipe()
    script = (
        "import os, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "os.write(int(sys.argv[1]), b'g')\n"
        "time.sleep(60)\n"
    )
    real_popen = run_touched_tests.subprocess.Popen
    interrupted: list[bool] = []
    started: list[int] = []
    finished = threading.Event()
    errors: list[BaseException] = []

    class Interrupting:
        """The real command, whose first wait is the interrupt this test sends."""

        def __init__(self, real: subprocess.Popen) -> None:
            """Wrap the command process *real* started."""
            self.real = real

        def __getattr__(self, name: str) -> object:
            """Every other attribute is the Popen's own."""
            return getattr(self.real, name)

        def wait(self, *args: object, **kwargs: object) -> int:
            """Interrupt the first wait once the command ignores SIGTERM, then interrupt
            the cleanup wait as a second Ctrl-C would."""
            if not interrupted:
                interrupted.append(True)
                _readable(ready_r)
                assert os.read(ready_r, 1) == b"g", "the command never ignored the stop"
                raise KeyboardInterrupt
            if len(interrupted) == 1:
                interrupted.append(True)
                raise KeyboardInterrupt
            return self.real.wait(*args, **kwargs)

    def started_command(command, **options):
        """Wrap the runner's own isolated command, not its ps probes."""
        child = real_popen(command, **options)
        if options.get("process_group") == 0:
            started.append(child.pid)
            return Interrupting(child)
        return child

    def interrupt_run() -> None:
        """Run the command and let the interrupt reach its cleanup."""
        try:
            with pytest.raises(KeyboardInterrupt):
                run_touched_tests.run(
                    [sys.executable, "-c", script, str(ready_w)],
                    pass_fds=(ready_w,),
                )
        except BaseException as raised:  # pragma: no cover - the test's own failure
            errors.append(raised)
        finally:
            finished.set()

    monkeypatch.setattr(run_touched_tests.subprocess, "Popen", started_command)
    worker = threading.Thread(target=interrupt_run, daemon=True)
    try:
        with gate_temp_dir("ge-prepush-contracts-", root=root):
            worker.start()
            assert finished.wait(10), "the interrupt never returned"
            worker.join(10)
    finally:
        # A regressed cleanup must not leave the TERM-ignoring command asleep.
        for pid in started:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)
        worker.join(10)
        for descriptor in (ready_r, ready_w):
            with contextlib.suppress(OSError):
                os.close(descriptor)

    assert not errors, errors
    assert started
    for pid in started:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_the_runner_refuses_a_callers_own_group(tmp_path, monkeypatch) -> None:
    """The runner owns the command's group: a caller asking for another group or its own
    session is refused before anything starts."""
    from scripts import run_touched_tests

    root = _gate_root(tmp_path)
    started: list[dict] = []
    real_popen = run_touched_tests.subprocess.Popen

    def watched(command, **options):
        """Note the options of every command that starts."""
        started.append(dict(options))
        return real_popen(command, **options)

    monkeypatch.setattr(run_touched_tests.subprocess, "Popen", watched)
    with gate_temp_dir("ge-prepush-tree-", root=root):
        for option in ({"process_group": -1}, {"start_new_session": True}):
            with pytest.raises(ValueError, match="run owns the command"):
                run_touched_tests.run(
                    [sys.executable, "-c", "import sys; sys.exit(0)"], **option
                )
        # The explicit defaults ask for nothing, so the runner still names the group.
        for accepted in (
            {"process_group": None, "start_new_session": False},
            {"process_group": 0},
        ):
            run_touched_tests.run(
                [sys.executable, "-c", "import sys; sys.exit(0)"], **accepted
            )

    commands = [
        options
        for options in started
        if options.get("start_new_session") or "process_group" in options
    ]
    assert len(commands) == 2, commands
    assert all(options["process_group"] == 0 for options in commands), commands


def test_a_command_that_cannot_start_keeps_its_error(tmp_path) -> None:
    """A missing executable raises the launch error itself, never one about a child that
    was never made."""
    from scripts import run_touched_tests

    with (
        gate_temp_dir("ge-prepush-tree-", root=_gate_root(tmp_path)),
        pytest.raises(FileNotFoundError),
    ):
        run_touched_tests.run(["/nonexistent/gate-command"])


def test_a_dead_task_state_is_not_a_live_group_member(monkeypatch) -> None:
    """ps stat X is a task that has exited, so it does not keep its group alive."""
    monkeypatch.setattr(
        gate_temp.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            [], 0, stdout="42 42 X\n", stderr=""
        ),
    )
    assert gate_temp._group_members(42) == set()


def test_a_dead_task_state_is_not_a_live_pid(monkeypatch) -> None:
    """ps stat X has exited, so the pid check reads it as dead, like Z."""
    monkeypatch.setattr(
        gate_temp.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            [], 0, stdout="X\n", stderr=""
        ),
    )
    assert gate_temp._zombie(42)


def test_a_command_that_leaves_a_recipe_keeps_its_marker(tmp_path) -> None:
    """A wrapper can exit while a background recipe still runs: the marker records the
    group, so the folder waits until nothing of that group is left."""
    from scripts import run_touched_tests

    root = _gate_root(tmp_path)
    recipe_file = tmp_path / "recipe"
    gone_r, gone_w = os.pipe()
    ended = False
    try:
        with gate_temp_dir("ge-prepush-contracts-", root=root) as folder:
            run_touched_tests.run(
                [
                    sys.executable,
                    "-c",
                    "import subprocess, sys\n"
                    "recipe = subprocess.Popen(\n"
                    "    [sys.executable, '-c', 'import time; time.sleep(30)'],\n"
                    "    pass_fds=(int(sys.argv[2]),),\n"
                    ")\n"
                    "open(sys.argv[1], 'w').write(str(recipe.pid))\n",
                    str(recipe_file),
                    str(gone_w),
                ],
                pass_fds=(gone_w,),
            )

            recipe = int(recipe_file.read_text())
            assert gate_temp._children_alive(folder), "the marker went with the wrapper"
            watch = _ExitWatch(recipe)
            try:
                os.close(gone_w)
                with contextlib.suppress(ProcessLookupError):
                    os.kill(recipe, signal.SIGKILL)
                # The exit event is the process leaving. EOF checks the pipe.
                assert watch.wait(30), "the recipe never exited"
                _readable(gone_r)
                assert os.read(gone_r, 1) == b""
                ended = True
            finally:
                watch.close()
    finally:
        if recipe_file.exists() and not ended:
            # A failed marker check must not leave the recipe asleep for its 30s.
            with contextlib.suppress(ProcessLookupError, ValueError):
                os.kill(int(recipe_file.read_text()), signal.SIGKILL)
        for descriptor in (gone_r, gone_w):
            with contextlib.suppress(OSError):
                os.close(descriptor)

    assert not folder.exists(), "a folder waited on a group that was gone"


def test_a_stop_during_the_start_waits_for_the_record(tmp_path) -> None:
    """A stop that lands while a child starts is held, then delivered once its marker
    exists, so no handler can act on the stop before the child is recorded."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-starting"
    folder.mkdir()
    seen: list[int] = []

    def stop(number: int, _frame: object) -> None:
        """The earlier handler a scope hands the stop to."""
        seen.append(number)

    previous = signal.signal(signal.SIGTERM, stop)
    previous_hup = signal.signal(signal.SIGHUP, stop)
    owned = gate_temp._Owned(folder)
    owned.install()
    try:
        with gate_temp.child_start():
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGHUP)
            assert not seen, "a stop ran before the record"

        # Every held stop is delivered, not only the first.
        assert sorted(seen) == [signal.SIGHUP, signal.SIGTERM], seen
    finally:
        owned.restore()
        signal.signal(signal.SIGTERM, previous)
        signal.signal(signal.SIGHUP, previous_hup)


def test_a_stop_reaches_a_child_group_once(tmp_path, monkeypatch) -> None:
    """A child recorded under two scopes has two markers; its group gets one stop, not
    two, so a suite cannot read the second as a request to kill its lanes."""
    root = _gate_root(tmp_path)
    sent: list[tuple[int, int]] = []
    ready_r, ready_w = os.pipe()
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os, signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "os.write(int(sys.argv[1]), b'g')\n"
            "time.sleep(30)\n",
            str(ready_w),
        ],
        process_group=0,
        pass_fds=(ready_w,),
    )
    try:
        with (
            gate_temp_dir("ge-prepush-tree-", root=root),
            gate_temp_dir("ge-prepush-contracts-", root=root),
        ):
            gate_temp.record_child_in_scopes(child.pid)
            _readable(ready_r)
            assert os.read(ready_r, 1) == b"g", "the child never ignored TERM"
            real_killpg = gate_temp.os.killpg

            def watch(pgid: int, number: int) -> None:
                """Note each group signal, then send it."""
                sent.append((pgid, number))
                real_killpg(pgid, number)

            monkeypatch.setattr(gate_temp.os, "killpg", watch)
            gate_temp._signal_children(signal.SIGTERM)

            assert sent == [(child.pid, signal.SIGTERM)], sent
    finally:
        for descriptor in (ready_r, ready_w):
            with contextlib.suppress(OSError):
                os.close(descriptor)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def test_a_failed_handler_install_restores_the_earlier_ones(
    tmp_path, monkeypatch
) -> None:
    """A failure taking a later stop signal must not leave the ones already taken in
    place: the scope still has them to restore."""
    folder = _gate_root(tmp_path) / "ge-prepush-tree-handlers"
    folder.mkdir()
    real = gate_temp.signal.signal
    calls: list[int] = []

    def flaky(number: int, handler: object) -> object:
        """Take SIGTERM, then refuse SIGINT; SIGHUP is never reached."""
        calls.append(number)
        if number == signal.SIGINT:
            raise ValueError("refused")
        return real(number, handler)

    sentinel = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(gate_temp, "signal", types.SimpleNamespace(signal=flaky))
    owned = gate_temp._Owned(folder)
    with pytest.raises(ValueError):
        owned.install()
    owned.restore()

    assert calls == [signal.SIGTERM, signal.SIGINT, signal.SIGTERM], calls
    assert signal.getsignal(signal.SIGTERM) is sentinel, "the stop handler was left on"


def test_a_failed_record_stops_the_child_before_the_held_stop(
    tmp_path, monkeypatch
) -> None:
    """A marker write that fails must not replay a held stop over a live child: the
    command is stopped first, so nothing runs unrecorded."""
    from scripts import run_touched_tests

    root = _gate_root(tmp_path)
    pids: list[int] = []
    gone: list[bool] = []
    seen: list[int] = []

    def stop(number: int, _frame: object) -> None:
        """Record whether the command had already ended when the stop arrived."""
        seen.append(number)
        try:
            os.kill(pids[0], 0)
        except ProcessLookupError:
            gone.append(True)
        else:
            gone.append(False)

    def refuse(*_args: object, **_kwargs: object) -> None:
        """Fail the marker write the way a full disk would."""
        raise OSError("marker write refused")

    real_popen = run_touched_tests.subprocess.Popen

    def started(command, **options):
        """Start the runner's command, then stop it as its record fails."""
        child = real_popen(command, **options)
        if options.get("process_group") == 0:
            pids.append(child.pid)
            os.kill(os.getpid(), signal.SIGTERM)
        return child

    previous = signal.signal(signal.SIGTERM, stop)
    monkeypatch.setattr(run_touched_tests.subprocess, "Popen", started)
    monkeypatch.setattr(run_touched_tests, "record_child_in_scopes", refuse)
    try:
        with (
            gate_temp_dir("ge-prepush-tree-", root=root),
            pytest.raises(OSError),
        ):
            run_touched_tests.run([sys.executable, "-c", "import time; time.sleep(30)"])
    finally:
        signal.signal(signal.SIGTERM, previous)
        for pid in pids:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)

    assert seen == [signal.SIGTERM], seen
    assert gone == [True], "the held stop found the command still running"


def test_a_held_stop_waits_for_the_marker(tmp_path, monkeypatch) -> None:
    """A stop sent between Popen and the record is delivered only once the marker is
    written, so the handler can protect the child's folder."""
    from scripts import run_touched_tests

    root = _gate_root(tmp_path)
    folders: list[Path] = []
    marks: list[list[str]] = []

    def stop(number: int, _frame: object) -> None:
        """Record the child markers the scope holds when the stop arrives."""
        marks.append(
            sorted(
                path.name for path in (folders[0] / gate_temp.CHILDREN_DIR).glob("*")
            )
            if folders
            else []
        )

    real_popen = run_touched_tests.subprocess.Popen

    def started(command, **options):
        """Start the runner's command, then stop before its record is written."""
        child = real_popen(command, **options)
        if options.get("process_group") == 0:
            os.kill(os.getpid(), signal.SIGTERM)
        return child

    previous = signal.signal(signal.SIGTERM, stop)
    monkeypatch.setattr(run_touched_tests.subprocess, "Popen", started)
    try:
        with gate_temp_dir("ge-prepush-tree-", root=root) as folder:
            folders.append(folder)
            run_touched_tests.run([sys.executable, "-c", "import sys; sys.exit(0)"])
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert len(marks) == 1 and marks[0], marks


def test_a_raising_handler_does_not_stop_the_other_held_stops(tmp_path) -> None:
    """A raising handler must not keep the other held stop from arriving."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-raising"
    folder.mkdir()
    seen: list[int] = []

    def stop(number: int, _frame: object) -> None:
        """Record the stop, and fail the first one."""
        seen.append(number)
        if number == signal.SIGTERM:
            raise RuntimeError("the stop failed")

    previous = signal.signal(signal.SIGTERM, stop)
    previous_hup = signal.signal(signal.SIGHUP, stop)
    owned = gate_temp._Owned(folder)
    owned.install()
    try:
        with pytest.raises(RuntimeError), gate_temp.child_start():
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGHUP)
    finally:
        owned.restore()
        signal.signal(signal.SIGTERM, previous)
        signal.signal(signal.SIGHUP, previous_hup)

    assert sorted(seen) == [signal.SIGHUP, signal.SIGTERM], seen


def test_an_in_memory_child_with_a_stale_identity_reads_dead(tmp_path) -> None:
    """The in-memory record carries the identity the marker has: a reused pid with a
    different start identity keeps no folder."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-in-memory"
    folder.mkdir()
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], process_group=0
    )
    try:
        gate_temp.record_child(folder, child.pid)
        (folder / gate_temp.CHILDREN_DIR / str(child.pid)).unlink()
        # No marker: only the in-memory record can answer, and it must.
        assert gate_temp._children_alive(folder)
        gate_temp._CHILDREN[str(folder)] = {child.pid: "0" * 16}
        assert not gate_temp._children_alive(folder), "a reused pid kept the folder"
    finally:
        child.kill()
        child.wait()
        gate_temp.forget_child(folder, child.pid)


def test_a_marker_whose_identity_probe_failed_still_reads_alive(
    tmp_path, monkeypatch
) -> None:
    """A `ps` probe that fails must not make a live owner look dead: the folder waits,
    while a pid that no longer answers still goes with the next prune."""
    root = _gate_root(tmp_path)
    live = root / "ge-prepush-tree-unprobed"
    dead = root / "ge-prepush-tree-gone"
    for folder in (live, dead):
        folder.mkdir()
    _claim(live)
    (dead / OWNER_FILE).write_text("999999999 0f0f0f0f0f0f0f0f\n")
    monkeypatch.setattr(gate_temp, "_identity", lambda _pid: None)

    removed = prune_gate_temp_dirs(root=root)

    assert removed == [dead], removed
    assert live.is_dir()


def test_a_zombie_still_reads_dead_when_the_probe_fails(tmp_path, monkeypatch) -> None:
    """An unread identity leaves a pid alive, but an exited one is still a zombie: the
    state alone tells the prune that nothing writes there."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-unreaped"
    folder.mkdir()
    exited = threading.Event()
    previous_handler = signal.signal(signal.SIGCHLD, lambda *_: exited.set())
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGCHLD})
    pid = os.fork()
    if pid == 0:  # pragma: no cover - the child ends at once
        os._exit(0)
    try:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        assert exited.wait(10), "the child never exited"
        (folder / OWNER_FILE).write_text(f"{pid} 0f0f0f0f0f0f0f0f\n")
        monkeypatch.setattr(gate_temp, "_identity", lambda _pid: None)

        removed = prune_gate_temp_dirs(root=root)

        assert folder in removed, "an unreaped owner kept its folder alive"
    finally:
        signal.signal(signal.SIGCHLD, previous_handler)
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        os.waitpid(pid, 0)


def test_a_group_whose_probe_cannot_read_keeps_its_folder(
    tmp_path, monkeypatch
) -> None:
    """A process table the probe cannot read is no proof the lane ended: its folder
    waits, because a surviving member may still be writing there."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-unreadable-groups"
    folder.mkdir()
    (folder / OWNER_FILE).write_text("999999999\n")
    member = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        lanes = folder / "lanes"
        lanes.mkdir()
        # The leader is gone; only a member of the group it led still runs.
        (lanes / str(member.pid)).write_text(f"999999999 - {member.pid}")
        real_run = gate_temp.subprocess.run

        def unreadable(command, *args, **kwargs):
            """Fail the process table read alone, as a restricted machine does."""
            if command[:2] == ["ps", "-A"]:
                return subprocess.CompletedProcess(command, 1, "", "ps: cannot read")
            return real_run(command, *args, **kwargs)

        monkeypatch.setattr(gate_temp.subprocess, "run", unreadable)

        removed = prune_gate_temp_dirs(root=root)

        assert removed == [] and folder.is_dir()
    finally:
        member.kill()
        member.wait()


def test_a_reused_group_id_does_not_keep_a_folder_alive(tmp_path) -> None:
    """A marker's group id can be taken by an unrelated group later; only the
    recorded leader's identity tells the two apart."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-regrouped"
    folder.mkdir()
    (folder / OWNER_FILE).write_text("999999999\n")
    leader = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        lanes = folder / "lanes"
        lanes.mkdir()
        # The group id is live, but its leader hashes differently from the marker's.
        (lanes / str(leader.pid)).write_text(f"{leader.pid} {'0' * 16} {leader.pid}")

        removed = prune_gate_temp_dirs(root=root)

        assert folder in removed, "a reused group id kept an abandoned folder"
    finally:
        leader.kill()
        leader.wait()


def test_a_group_of_zombies_does_not_keep_a_folder_alive(tmp_path) -> None:
    """A lane that exited but was never reaped still answers a group probe; the group
    counts only while a member that is not a zombie lives in it."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-zombie-group"
    folder.mkdir()
    (folder / OWNER_FILE).write_text("999999999\n")
    exited = threading.Event()
    previous_handler = signal.signal(signal.SIGCHLD, lambda *_: exited.set())
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGCHLD})
    pid = os.fork()
    if pid == 0:  # pragma: no cover - the child ends at once
        # Its own session, so its pid is the marker's group; it waits for its one
        # child first, so the group holds only this unreaped leader afterwards.
        os.setsid()
        child = os.fork()
        if child == 0:
            os._exit(0)
        os.waitpid(child, 0)
        os._exit(0)
    try:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        assert exited.wait(10), "the child never exited"
        lanes = folder / "lanes"
        lanes.mkdir()
        (lanes / str(pid)).write_text(f"{pid} - {pid}")

        removed = prune_gate_temp_dirs(root=root)

        assert folder in removed, "a group of zombies kept an abandoned folder"
    finally:
        signal.signal(signal.SIGCHLD, previous_handler)
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        os.waitpid(pid, 0)


def test_a_reused_pid_does_not_keep_a_folder_alive(tmp_path) -> None:
    """A marker from a killed gate can be matched by an unrelated process later; the
    stored start time is what tells them apart."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-reused"
    folder.mkdir()
    (folder / OWNER_FILE).write_text(f"{os.getpid()} Thu Jan  1 00:00:00 1970\n")

    removed = prune_gate_temp_dirs(root=root)

    assert folder in removed, "a reused pid kept an abandoned folder"


def test_an_orphaned_registration_goes_even_without_a_folder(tmp_path, monkeypatch):
    """Git lists a worktree whose folder a kill removed: nothing is testing there, so
    the registration is dropped rather than carried by every later gate."""
    root = _gate_root(tmp_path)
    repo = _own_repo(tmp_path)
    folder = root / "ge-prepush-tree-gone"
    folder.mkdir()
    tree = folder / "tree"
    subprocess.run(
        ["git", "worktree", "add", "--detach", "--quiet", str(tree), "HEAD"],
        cwd=repo,
        check=True,
    )
    real_run = gate_temp.subprocess.run

    def in_repo(command, *args, **kwargs):
        """Run the module's git in the test's own repository."""
        return real_run(command, *args, **{**kwargs, "cwd": repo})

    monkeypatch.setattr(gate_temp, "_registrations", lambda: [tree])
    monkeypatch.setattr(gate_temp.subprocess, "run", in_repo)
    shutil.rmtree(folder)

    removed = prune_gate_temp_dirs(root=root)

    assert removed == [tree]
    listed = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert str(tree) not in listed, "git still lists the removed registration"


def test_a_caller_pytest_root_beside_the_gate_root_is_kept(
    tmp_path, monkeypatch
) -> None:
    """A sibling whose name merely starts with the root's characters is the caller's
    own root, not one inside the gate."""
    root = _gate_root(tmp_path)
    sibling = root.parent / f"{root.name}-other"
    sibling.mkdir()
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(sibling))

    with gate_temp_dir("ge-prepush-tree-", root=root):
        assert os.environ["PYTEST_DEBUG_TEMPROOT"] == str(sibling)

    assert os.environ["PYTEST_DEBUG_TEMPROOT"] == str(sibling)


def test_a_prune_survives_a_folder_a_second_pruner_took(tmp_path, monkeypatch) -> None:
    """Two gates can share a temp root: a lane folder removed between the check and
    the read must not raise out of cleanup."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-raced"
    folder.mkdir()
    (folder / OWNER_FILE).write_text("999999999\n")
    lanes = folder / "lanes"
    lanes.mkdir()
    (lanes / "999999998").write_text("999999998 - 0", encoding="utf-8")
    real_iterdir = Path.iterdir

    def racing(self):
        """Take the folder as the other pruner would, then read it."""
        if self.name == "lanes":
            shutil.rmtree(folder, ignore_errors=True)
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", racing)

    prune_gate_temp_dirs(root=root)


def test_a_marker_is_written_whole_or_not_at_all(tmp_path, monkeypatch) -> None:
    """A concurrent prune must never read a half-written marker: the file appears only
    once its text is complete."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-atomic"
    folder.mkdir()
    seen: list[str] = []
    real_replace = os.replace

    def watching(src, dst):
        """Read the marker from the reader's side just before it is published."""
        seen.append(Path(dst).read_text() if Path(dst).exists() else "")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", watching)
    gate_temp._write_marker(folder / OWNER_FILE, "123 456\n")

    assert seen == [""], seen
    assert (folder / OWNER_FILE).read_text() == "123 456\n"


def test_a_scope_creates_a_root_that_is_not_there_yet(tmp_path) -> None:
    """A recorded or caller root new to this machine is created, not refused."""
    root = tmp_path / "missing" / "root"

    with gate_temp_dir("ge-prepush-tree-", root=root) as folder:
        assert folder.parent == root
    assert root.is_dir()


def test_the_prune_says_nothing_when_the_root_is_absent(tmp_path) -> None:
    """Cleanup is best effort: an absent root is nothing to do, never a crash."""
    assert prune_gate_temp_dirs(root=tmp_path / "absent") == []


def test_an_unmarked_registration_is_left_alone(tmp_path, monkeypatch) -> None:
    """A gate on the older code writes no marker and may be testing right now."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-legacy"
    folder.mkdir()
    tree = folder / "tree"
    tree.mkdir()
    # This clone's own list cannot hold a test's registration, so name one.
    monkeypatch.setattr(gate_temp, "_registrations", lambda: [tree])

    assert prune_gate_temp_dirs(root=root) == []
    assert tree.is_dir()


def test_a_scope_keeps_its_folder_while_a_child_it_started_runs(tmp_path) -> None:
    """A signal to the gate alone must not take the folder its own child is using:
    the scope records the children it starts, and the clean exits skip them."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-contracts-child"
    folder.mkdir()
    gate_temp._write_marker(folder / OWNER_FILE, f"{os.getpid()} -")
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], process_group=0
    )
    owned = gate_temp._Owned(folder)
    gate_temp._ACTIVE.append(owned)
    record_child(folder, child.pid)
    try:
        gate_temp._clean_all()

        assert folder.is_dir(), "the folder went while its child still ran"
    finally:
        child.kill()
        child.wait()
        forget_child(folder, child.pid)
        gate_temp._ACTIVE.remove(owned)
        owned.clean()
    assert not folder.exists()


def test_a_second_stop_ends_every_lane(tmp_path, monkeypatch) -> None:
    """A stop during cleanup must not leave the other lanes running: the real
    `end_lanes` stop path KILLs every group the cleanup handed it, not only one."""
    from scripts.lanes import bounded_suite

    root = _gate_root(tmp_path)
    monkeypatch.setenv("GATE_TEMP_ROOT", str(root))
    script = tmp_path / "lane-sleeper"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "time.sleep(60)\n"
    )
    script.chmod(0o755)
    started: list[int] = []
    real_popen = bounded_suite.subprocess.Popen

    def watched(command, **options):
        """Note the lane's own start alone: the runner's ps probes are not lanes."""
        child = real_popen(command, **options)
        if options.get("start_new_session"):
            started.append(child.pid)
        return child

    def interrupted(_exits: object, _timeout: float | None = None) -> list[int]:
        """The stop arrives once both lanes run, so cleanup is what comes next; its own
        grace wait raises again, which is the second stop `end_lanes` must survive."""
        raise KeyboardInterrupt

    def ended(pid: int, seconds: float = 10) -> bool:
        """Whether the lane is reaped within *seconds*: these lanes ignore TERM, so only
        the KILL after the second stop can end them."""
        done = threading.Event()

        def reap() -> None:
            """Reap the lane once the runner's stop reaches it."""
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, 0)
            done.set()

        threading.Thread(target=reap, daemon=True).start()
        return done.wait(seconds)

    kills: list[tuple[int, int]] = []
    real_killpg = bounded_suite.os.killpg

    def watched_killpg(pgid: int, signum: int) -> None:
        """Note every group signal the cleanup sends."""
        kills.append((pgid, signum))
        real_killpg(pgid, signum)

    monkeypatch.setattr(bounded_suite.subprocess, "Popen", watched)
    monkeypatch.setattr(bounded_suite._Exits, "wait", interrupted)
    monkeypatch.setattr(bounded_suite.os, "killpg", watched_killpg)
    try:
        with pytest.raises(KeyboardInterrupt):
            bounded_suite.run(
                [["chunk-one"], ["chunk-two"]],
                bounded_suite.Budget("t", 2, 512, 2),
                [],
                cwd=str(tmp_path),
                python=str(script),
            )

        assert len(started) == 2, started
        assert all(ended(pid) for pid in started), "a stop left a lane running"
        assert {pid for pid, signum in kills if signum == signal.SIGKILL} >= set(
            started
        ), kills
    finally:
        for pid in started:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, 0)


def test_a_dying_gate_keeps_a_folder_its_lane_still_uses(tmp_path) -> None:
    """A lane still writing keeps its folder rather than losing it under a write: the
    dying gate leaves it for the next prune, which skips live owners."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-busy"
    folder.mkdir()
    (folder / OWNER_FILE).write_text("999999999\n")
    record_lane(folder, os.getpid())
    owned = gate_temp._Owned(folder)
    gate_temp._ACTIVE.append(owned)

    gate_temp._clean_all()

    assert folder.is_dir(), "a folder a live lane writes into was removed"
    assert prune_gate_temp_dirs(root=root) == []
    assert folder.is_dir(), "the next prune took a folder its lane still uses"


def test_the_next_prune_removes_it_once_its_lane_is_gone(tmp_path) -> None:
    """Nothing is lost by leaving it: the folder goes on the next pass."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-busy"
    folder.mkdir()
    (folder / OWNER_FILE).write_text("999999999\n")
    record_lane(folder, os.getpid())
    owned = gate_temp._Owned(folder)
    gate_temp._ACTIVE.append(owned)
    gate_temp._clean_all()
    gate_temp._ACTIVE.remove(owned)

    forget_lane(folder, os.getpid())
    removed = prune_gate_temp_dirs(root=root)

    assert folder in removed
    assert not folder.exists()


def test_a_scope_entered_off_the_main_thread_leaves_nothing_behind(tmp_path) -> None:
    """`signal.signal` refuses a worker thread: the failed scope still restores the
    environment it found and takes its folder with it."""
    root = _gate_root(tmp_path)
    before = (os.environ.get("TMPDIR"), os.environ.get("PYTEST_DEBUG_TEMPROOT"))
    refused: list[BaseException] = []

    def enter() -> None:
        """Open a scope where signals cannot be taken."""
        try:
            with gate_temp_dir("ge-prepush-tree-", root=root):
                pass
        except BaseException as raised:  # noqa: BLE001 - the failure is the assertion
            refused.append(raised)

    worker = threading.Thread(target=enter)
    worker.start()
    worker.join(10)

    assert not worker.is_alive()
    assert refused and isinstance(refused[0], ValueError), refused
    assert (os.environ.get("TMPDIR"), os.environ.get("PYTEST_DEBUG_TEMPROOT")) == before
    assert list(root.glob("ge-prepush-tree-*")) == []


def test_a_scope_routes_temp_and_restores_what_it_found(tmp_path, monkeypatch) -> None:
    """Temp files and pytest's basetemps land inside the folder while it is open, and
    the caller's own values come back afterwards."""
    root = _gate_root(tmp_path)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "caller-tmp"))
    monkeypatch.delenv("PYTEST_DEBUG_TEMPROOT", raising=False)

    with gate_temp_dir("ge-prepush-tree-", root=root) as folder:
        assert os.environ["TMPDIR"] == str(folder)
        assert Path(os.environ["TMPDIR"]).parent == root
        assert (folder / "pytest").is_dir()
        assert os.environ["PYTEST_DEBUG_TEMPROOT"] == str(folder / "pytest")

    assert os.environ["TMPDIR"] == str(tmp_path / "caller-tmp")
    assert "PYTEST_DEBUG_TEMPROOT" not in os.environ


def test_a_callers_pytest_root_outside_the_gate_is_kept(tmp_path, monkeypatch) -> None:
    """A caller that names its own pytest root keeps it: it is not ours to move."""
    root = _gate_root(tmp_path)
    caller_pytest_root = tmp_path / "caller-pytest"
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(caller_pytest_root))

    with gate_temp_dir("ge-prepush-tree-", root=root) as folder:
        assert os.environ["PYTEST_DEBUG_TEMPROOT"] == str(caller_pytest_root)
        assert not (folder / "pytest").exists()

    assert os.environ["PYTEST_DEBUG_TEMPROOT"] == str(caller_pytest_root)


def test_a_standalone_suite_prunes_the_checkouts_own_root(
    tmp_path, monkeypatch
) -> None:
    """Outside a gate nothing else runs the start pass on the checkout's folder, so the
    suite prunes that root and a killed run's folder there does not stay."""
    from scripts.lanes import bounded_suite

    root = tmp_path / "checkout-root"
    root.mkdir()
    stale = root / "ge-bounded-suite-stale"
    stale.mkdir()
    (stale / OWNER_FILE).write_text("999999999\n")
    lane = tmp_path / "lane-sleeper"
    lane.write_text("#!/usr/bin/env python3\nimport sys\n\nsys.exit(0)\n")
    lane.chmod(0o755)
    monkeypatch.delenv("GATE_TEMP_ROOT", raising=False)
    monkeypatch.setattr(bounded_suite, "gate_root", lambda *_: root)
    # A gate's own pytest tmp lives under ~/.cache, so the caller branch of
    # `_suite_root` must not see this TMPDIR there: a home of its own keeps them apart.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "plain"))

    code = bounded_suite.run(
        [["test_a.py"]], bounded_suite.Budget("t", 1, 512, 1), [], python=str(lane)
    )

    assert code == 0
    assert not stale.exists(), "a killed run's folder stayed in the checkout's root"


def test_a_standalone_suite_leaves_the_callers_scratch_alone(
    tmp_path, monkeypatch
) -> None:
    """A caller's own root is not the suite's to prune: a killed run's folder there
    waits for its owner, while the suite's own folder still goes with the run."""
    from scripts.lanes import bounded_suite

    checkout = tmp_path / "checkout-root"
    checkout.mkdir()
    scratch = tmp_path / ".cache" / "caller"
    scratch.mkdir(parents=True)
    kept = scratch / "ge-bounded-suite-kept"
    kept.mkdir()
    (kept / OWNER_FILE).write_text("999999999\n")
    lane = tmp_path / "lane-sleeper"
    lane.write_text("#!/usr/bin/env python3\nimport sys\n\nsys.exit(0)\n")
    lane.chmod(0o755)
    monkeypatch.delenv("GATE_TEMP_ROOT", raising=False)
    monkeypatch.setattr(bounded_suite, "gate_root", lambda *_: checkout)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(scratch))

    code = bounded_suite.run(
        [["test_a.py"]], bounded_suite.Budget("t", 1, 512, 1), [], python=str(lane)
    )

    assert code == 0
    assert kept.is_dir(), "a caller's scratch is not the suite's to prune"
    assert [path.name for path in scratch.glob("ge-bounded-suite-*")] == [kept.name]


def test_the_suite_takes_the_recorded_root_then_the_callers_own(
    tmp_path, monkeypatch
) -> None:
    """A gate's recorded root wins; outside a gate the caller's own scratch does, and
    the OS temp folder is never chosen."""
    from scripts.lanes import bounded_suite

    recorded = tmp_path / "recorded"
    monkeypatch.setenv("GATE_TEMP_ROOT", str(recorded))
    assert bounded_suite._suite_root() == recorded

    monkeypatch.delenv("GATE_TEMP_ROOT")
    monkeypatch.setenv("HOME", str(tmp_path))
    caller = tmp_path / ".cache" / "caller"
    assert bounded_suite._suite_root({"TMPDIR": str(caller)}) == caller
    os_temp = tmp_path / "var" / "folders" / "t"
    assert bounded_suite._suite_root({"TMPDIR": str(os_temp)}) == Path(
        bounded_suite.gate_root()
    )


def test_a_suite_inside_a_pushed_tree_vouches_for_that_tree(tmp_path) -> None:
    """The real layout: a lane's pid is recorded against the tree its suite runs in,
    so a prune cannot take that checkout while the lane works."""
    root = _gate_root(tmp_path)
    folder = root / "ge-prepush-tree-run"
    folder.mkdir()
    (folder / OWNER_FILE).write_text("999999999\n")
    tree = folder / "tree"
    tree.mkdir()
    suite = root / "ge-bounded-suite-run"
    suite.mkdir()
    (suite / OWNER_FILE).write_text("999999999\n")

    assert enclosing_gate_folder(suite) is None
    assert enclosing_gate_folder(tree) == folder

    record_lane(folder, os.getpid())
    removed = prune_gate_temp_dirs(root=root)
    # The suite's own scratch may go; the checkout its lane works in may not.
    assert folder not in removed
    assert tree.is_dir()

    forget_lane(folder, os.getpid())
    removed = prune_gate_temp_dirs(root=root)
    assert folder in removed and not folder.exists()


def test_a_staging_folder_killed_before_its_marker_is_pruned(tmp_path) -> None:
    """A SIGKILL between mkdtemp and the marker leaves a hidden folder whose name
    carries the dead pid, and nothing else would ever remove it."""
    root = _gate_root(tmp_path)
    dead = Path(
        tempfile.mkdtemp(
            prefix=".ge-prepush-tree-999999999-deadbeefdeadbeef-", dir=root
        )
    )
    live = Path(
        tempfile.mkdtemp(prefix=gate_temp._staging_prefix("ge-prepush-tree-"), dir=root)
    )

    removed = prune_gate_temp_dirs(root=root)

    assert not dead.exists()
    assert live.is_dir(), "the name parser lost a live builder's folder"
    assert removed == [dead]


def test_the_prune_leaves_a_marker_less_finished_folder_alone(tmp_path) -> None:
    """A gate on the older code has no marker and may still be running: the prune
    cannot tell, so it leaves that folder for an operator."""
    root = _gate_root(tmp_path)
    older = root / "ge-prepush-tree-oldcode"
    older.mkdir()

    assert prune_gate_temp_dirs(root=root) == []
    assert older.is_dir()


def test_the_prune_leaves_a_folder_building_before_its_marker(tmp_path) -> None:
    """Another gate may be between mkdtemp and writing its marker: its hidden name
    carries the pid and identity it started with, so the prune keeps it."""
    root = _gate_root(tmp_path)
    building = Path(
        tempfile.mkdtemp(prefix=gate_temp._staging_prefix("ge-prepush-tree-"), dir=root)
    )

    assert prune_gate_temp_dirs(root=root) == []
    assert building.is_dir()


def test_the_prune_takes_a_staging_folder_whose_builder_reused_its_pid(
    tmp_path,
) -> None:
    """The same pid with a different start identity is another process, so the folder
    a killed builder left is leftover."""
    root = _gate_root(tmp_path)
    stale = Path(
        tempfile.mkdtemp(
            prefix=f".ge-prepush-tree-{os.getpid()}-deadbeefdeadbeef-", dir=root
        )
    )

    removed = prune_gate_temp_dirs(root=root)

    assert stale in removed
    assert not stale.exists()


def test_the_prune_keeps_a_dead_owners_folder_while_its_lane_runs(tmp_path) -> None:
    """A SIGKILLed owner can leave a lane running in its own session; removing that
    lane's scratch would fail a check that is still working."""
    root = _gate_root(tmp_path)
    folder = root / "ge-bounded-suite-orphan"
    folder.mkdir()
    (folder / OWNER_FILE).write_text("999999999\n")
    record_lane(folder, os.getpid())

    assert prune_gate_temp_dirs(root=root) == []
    assert folder.is_dir()

    forget_lane(folder, os.getpid())
    assert prune_gate_temp_dirs(root=root) == [folder]
    assert not folder.exists()


def test_a_folder_is_never_visible_without_its_owner(tmp_path, monkeypatch) -> None:
    """A concurrent gate's prune must never see a gate-named folder with no marker:
    the folder is built under a name the prune ignores and renamed once it has one."""
    root = _gate_root(tmp_path)
    seen: list[list[str]] = []
    real_mkdtemp = tempfile.mkdtemp

    def watch(*args, **kwargs):
        """Record what the root held the moment a folder was created."""
        made = real_mkdtemp(*args, **kwargs)
        seen.append(sorted(path.name for path in root.iterdir()))
        return made

    monkeypatch.setattr(tempfile, "mkdtemp", watch)
    with gate_temp_dir("ge-prepush-tree-", root=root) as folder:
        assert folder.name.startswith("ge-prepush-tree-")
        assert (folder / OWNER_FILE).read_text().split()[0] == str(os.getpid())
    assert all(
        not name.startswith("ge-prepush-tree-") for names in seen for name in names
    ), seen


def test_the_prune_drops_a_stale_tree_of_another_clone(tmp_path) -> None:
    """Two checkouts who share this temp root: a dead folder's tree may belong to the
    other clone, and its registration goes with it."""
    root = _gate_root(tmp_path)
    other = tmp_path / "other-clone"
    other.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=other, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        ],
        cwd=other,
        check=True,
    )
    folder = root / "ge-prepush-tree-foreign"
    folder.mkdir()
    (folder / OWNER_FILE).write_text("999999999\n")
    tree = folder / "tree"
    subprocess.run(
        ["git", "worktree", "add", "--detach", "--quiet", str(tree), "HEAD"],
        cwd=other,
        check=True,
    )

    prune_gate_temp_dirs(root=root)

    assert not folder.exists()
    listed = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=other,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert str(tree) not in listed


def test_the_prune_removes_only_the_gates_own_dead_folders(
    tmp_path, monkeypatch
) -> None:
    """A stale gate folder goes; one whose owner still runs stays, and so does a
    folder the gate never named."""
    root = _gate_root(tmp_path)
    dead = root / "ge-prepush-tree-dead"
    alive = root / "ge-bounded-suite-alive"
    other = root / "some-other-tool"
    for folder in (dead, alive, other):
        folder.mkdir()
    (dead / OWNER_FILE).write_text("999999999\n")
    _claim(alive)
    (other / OWNER_FILE).write_text("999999999\n")

    removed = prune_gate_temp_dirs(root=root)

    assert not dead.exists()
    assert alive.is_dir() and other.is_dir()
    assert removed == [dead]


def test_the_prune_leaves_a_live_gates_folder_alone(tmp_path, monkeypatch) -> None:
    """A folder a running gate owns is never removed under it."""
    root = _gate_root(tmp_path)
    held = root / "ge-prepush-contracts-live"
    held.mkdir()
    _claim(held)
    (held / "temp-guard-passed").write_text("")

    assert prune_gate_temp_dirs(root=root) == []
    assert (held / "temp-guard-passed").is_file()
