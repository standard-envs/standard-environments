"""Lane slots: one gate holds one, and the pool is what a later run waits on."""

import contextlib
import errno
import fcntl
import os
import select
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from textwrap import dedent

import pytest
from sqlalchemy.engine import make_url

from scripts import suite_lock
from scripts.lanes import bounded_suite

GATE = bounded_suite.BUDGETS["gate"]


@pytest.mark.parametrize("outcome", [0, 1, RuntimeError("lane failed")])
def test_main_holds_one_lane_slot_for_the_whole_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: int | Exception
) -> None:
    """The CLI takes its slot after expansion and releases it on every outcome."""
    events: list[str] = []
    monkeypatch.delenv("GE_TEST_MAX_LANES", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["bounded_suite.py", "gate", "--suite-lock", "test_one.py"]
    )

    class Slots:
        """A slot double that records ownership and never locks the machine."""

        def __init__(self, count: int, *, up_to: int = 0) -> None:
            """One gate asks for one slot, after the temp directory exists."""
            assert (count, up_to) == (1, 1)
            assert os.environ["TMPDIR"] == str(tmp_path)
            self.indexes = [3]
            self.inherited: tuple[int, ...] = ()
            events.append("acquire")

        def close(self) -> None:
            """Record release on either return or exception."""
            events.append("close")

    def enter(budget: bounded_suite.Budget) -> None:
        """Keep the one-lane gate budget and resource-entry order."""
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
        workers: list[int],
        slot_fds: tuple[int, ...] = (),
        holders: dict[int, int] | None = None,
    ) -> int:
        """The scheduler receives the slot's worker id and the descriptors to keep."""
        assert planned == [["test_one.py"]] and budget == GATE and args == []
        assert workers == [3] and slot_fds == ()
        events.append("run")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(bounded_suite, "acquire_slots", Slots)
    monkeypatch.setattr(bounded_suite, "_suite_root", lambda *_: temp(), raising=False)
    monkeypatch.setattr(bounded_suite, "enter", enter)
    monkeypatch.setattr(bounded_suite, "chunks", chunks)
    monkeypatch.setattr(bounded_suite, "run", run)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "old"))
    if isinstance(outcome, Exception):
        with pytest.raises(RuntimeError, match="lane failed"):
            bounded_suite.main()
    else:
        assert bounded_suite.main() == outcome
    assert events == ["chunks", "enter", "temp", "acquire", "run", "close"]


def test_extra_lanes_come_only_from_free_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run asking for one slot and up to three more takes what is free now."""
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(tmp_path / "locks"))
    held = [suite_lock.acquire_slots(1) for _ in range(suite_lock.SLOT_COUNT - 2)]
    slots = suite_lock.acquire_slots(1, up_to=4)
    assert len(slots.indexes) == 2
    slots.close()
    roomy = suite_lock.acquire_slots(1, up_to=2)
    assert len(roomy.indexes) == 2
    roomy.close()
    for taken in held:
        taken.close()


@pytest.mark.parametrize("mode", ["free", "queued"])
def test_acquiring_slots_preserves_the_callers_child_signal_handler(
    tmp_path: Path,
    mode: str,
) -> None:
    """Child signals reach the caller on both the free-slot and queued paths."""
    program = dedent('''
        import contextlib
        import fcntl
        import signal
        import sys
        from pathlib import Path

        import suite_lock

        locks, mode = sys.argv[1:]
        suite_lock.LOCK_DIRECTORY = locks
        suite_lock.SLOT_COUNT = 1
        delivered = []
        checked = []
        signal.signal(signal.SIGCHLD, lambda signum, _: delivered.append(signum))

        def assert_child_signal_delivered():
            """Deliver one child signal and verify it reaches the caller."""
            delivered.clear()
            signal.raise_signal(signal.SIGCHLD)
            assert delivered == [signal.SIGCHLD], (mode, delivered)
            checked.append(mode)

        claim = suite_lock._claim
        block = suite_lock._ReleaseWatch.block

        def claim_during_child_exit(fd):
            """Check signal delivery while the free slot is claimed."""
            assert_child_signal_delivered()
            return claim(fd)

        with (Path(locks) / "ge-lane-0.lock").open("w") as holder:
            def block_during_child_exit(watch):
                """Check delivery with the queued watch armed, then release the slot."""
                assert_child_signal_delivered()
                fcntl.flock(holder, fcntl.LOCK_UN)
                return block(watch)

            if mode == "queued":
                fcntl.flock(holder, fcntl.LOCK_EX)
                suite_lock._ReleaseWatch.block = block_during_child_exit
            else:
                suite_lock._claim = claim_during_child_exit
            with contextlib.closing(suite_lock.acquire_slots(1)) as slots:
                assert slots.indexes == [0]
                assert mode in checked
    ''')
    run = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path), mode],
        cwd=Path(suite_lock.__file__).parent,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert run.returncode == 0, run.stderr


def test_free_slots_counts_what_nobody_holds_and_keeps_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Looking takes no slot, so a second look and the next run find the same ones."""
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(tmp_path / "locks"))
    held = suite_lock.acquire_slots(1, up_to=3)
    assert suite_lock.free_slots() == suite_lock.SLOT_COUNT - 3
    assert suite_lock.free_slots() == suite_lock.SLOT_COUNT - 3
    held.close()
    assert suite_lock.free_slots() == suite_lock.SLOT_COUNT


def test_two_runs_take_different_slots_and_a_full_pool_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ten runs fill the pool. The next one blocks until a slot is released."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    held = [suite_lock.acquire_slots(1) for _ in range(suite_lock.SLOT_COUNT)]
    assert len({index for slots in held for index in slots.indexes}) == 10
    code = (
        "import os, suite_lock\n"
        "suite_lock.LOCK_DIRECTORY = os.environ['LOCKS']\n"
        "slots = suite_lock.acquire_slots(1)\n"
        "print(slots.indexes[0], flush=True)\n"
        "slots.close()\n"
    )
    waiter = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=Path(suite_lock.__file__).parent,
        env=os.environ
        | {"PYTHONPATH": str(Path(suite_lock.__file__).parent), "LOCKS": str(locks)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert waiter.stderr is not None and waiter.stdout is not None
        line = _line(waiter.stderr)
        assert "lane-slot: waiting" in line, line
        released = held[0].indexes[0]
        held[0].close()
        assert waiter.wait(timeout=30) == 0
        assert int(_line(waiter.stdout)) == released
    finally:
        if waiter.poll() is None:
            waiter.kill()
            waiter.wait()
        for slots in held[1:]:
            slots.close()


def _slot_child(
    locks: Path, count: int, *, ignore_hup: bool = False
) -> subprocess.Popen[str]:
    """A process that takes `count` slots in `locks` and prints `got`."""
    code = (
        "import os, signal, suite_lock\n"
        "if os.environ.get('IGNORE_HUP'):\n"
        "    signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
        "suite_lock.LOCK_DIRECTORY = os.environ['LOCKS']\n"
        "slots = suite_lock.acquire_slots(int(os.environ['N']))\n"
        "print('got', flush=True)\n"
        "slots.close()\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=Path(suite_lock.__file__).parent,
        env=os.environ
        | {
            "PYTHONPATH": str(Path(suite_lock.__file__).parent),
            "LOCKS": str(locks),
            "N": str(count),
        }
        | ({"IGNORE_HUP": "1"} if ignore_hup else {}),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _stop(process: subprocess.Popen[str]) -> None:
    """Kill a slot child that is still blocked and wait for it."""
    if process.poll() is None:
        process.kill()
    process.wait()


def _line(stream, seconds: float = 5) -> str:
    """One line from a child, failing if it stays silent past `seconds`."""
    assert select.select([stream], [], [], seconds)[0], "child was silent"
    return stream.readline()


def _signaled(watch: suite_lock._ReleaseWatch, seconds: float) -> bool:
    """Whether `watch` fires within `seconds`. False means the deadline passed."""
    if watch.kqueue is not None:
        while True:
            try:
                return bool(watch.kqueue.control(None, 1, seconds))
            except InterruptedError:
                continue
    poller = select.poll()
    assert watch.inotify is not None
    poller.register(watch.inotify, select.POLLIN)
    for fd in watch.pidfds:
        poller.register(fd, select.POLLIN)
    while True:
        try:
            return bool(poller.poll(seconds * 1000))
        except InterruptedError:
            continue


def _holder_after(path: Path, old: int, runner: subprocess.Popen[str]) -> int:
    """Block until `path` names a new holder, the runner exits, or 5s pass."""
    fd = os.open(path, os.O_RDWR)
    watch = suite_lock._arm_release(fd, str(path), [runner.pid])
    try:
        if watch is None:
            raise AssertionError("runner exited before it recorded the child")
        deadline = time.monotonic() + 5
        while True:
            raw = os.pread(fd, 64, 0).strip()
            if raw.isdigit() and int(raw) != old:
                return int(raw)
            if runner.poll() is not None:
                raise AssertionError("runner exited before it recorded the child")
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not _signaled(watch, remaining):
                raise AssertionError("runner did not record the child")
    finally:
        if watch is not None:
            watch.close()
        os.close(fd)


def _exited(pid: int) -> None:
    """Block until `pid` exits. An already-gone pid returns at once."""
    if sys.platform == "linux":
        try:
            handle = bounded_suite._open_pidfd(pid)
        except OSError as exc:
            if exc.errno == errno.ESRCH:
                return
            raise
        try:
            poller = select.poll()
            poller.register(handle, select.POLLIN)
            while True:
                try:
                    poller.poll()
                    return
                except InterruptedError:
                    continue
        finally:
            os.close(handle)
    kq = select.kqueue()
    try:
        try:
            kq.control(
                [
                    select.kevent(
                        pid,
                        filter=select.KQ_FILTER_PROC,
                        flags=select.KQ_EV_ADD
                        | select.KQ_EV_ENABLE
                        | select.KQ_EV_ONESHOT,
                        fflags=select.KQ_NOTE_EXIT,
                    )
                ],
                0,
            )
        except OSError as exc:
            if exc.errno == errno.ESRCH:
                return
            raise
        while True:
            try:
                kq.control(None, 1, None)
                return
            except InterruptedError:
                continue
    finally:
        kq.close()


def test_a_one_slot_run_is_not_left_asleep_by_a_two_slot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Releasing one slot wakes the run that can use it, not only a larger one."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    held = [suite_lock.acquire_slots(1) for _ in range(suite_lock.SLOT_COUNT)]
    larger = _slot_child(locks, 2)
    smaller = _slot_child(locks, 1)
    try:
        assert larger.stderr is not None and smaller.stderr is not None
        assert "lane-slot: waiting" in _line(larger.stderr)
        assert "lane-slot: waiting" in _line(smaller.stderr)
        held[0].close()
        assert smaller.wait(timeout=5) == 0
        assert larger.poll() is None
    finally:
        _stop(larger)
        _stop(smaller)
        for slots in held[1:]:
            slots.close()


class _StopScan(Exception):
    """Ends a scan once the test has looked at the slot."""


def test_a_scan_stops_a_slot_helper_before_it_unlocks_that_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late helper must not relock a slot the scan took and gave back (STA-412)."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    monkeypatch.setattr(suite_lock, "SLOT_COUNT", 2)
    held = [suite_lock.acquire_slots(1) for _ in range(2)]
    sleeps: list[None] = []
    free: list[bool] = []

    class Helper:
        """A helper on the slot's file description that locks it as it is stopped."""

        def __init__(self, fd: int) -> None:
            """Share the slot's description, as the real helper's descriptor does."""
            self.fd = os.dup(fd)
            read, self.write = os.pipe()
            self.stdout = os.fdopen(read, "rb")
            self.stopped = False

        def poll(self) -> int | None:
            """Report the helper as running until it is stopped."""
            return 0 if self.stopped else None

        def kill(self) -> None:
            """Reach `flock` just before dying: a free slot ends up locked for good."""
            with contextlib.suppress(BlockingIOError):
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.stopped = True

        def wait(self) -> int:
            """Return at once."""
            return 0

        def __enter__(self) -> "Helper":
            """Let `_reap` use the helper as a context."""
            return self

        def __exit__(self, *_exc: object) -> None:
            """Close what the helper holds, which drops any lock only it kept."""
            self.stdout.close()
            os.close(self.write)
            os.close(self.fd)

    class Watch:
        """The first wait ends at once, after the test frees slot 0."""

        def block(self) -> set[int]:
            """Free slot 0 as the run goes to sleep, and wake with no closed pipe."""
            held[0].close()
            return set()

        def close(self) -> None:
            """Hold nothing."""

    def arm(*_args: object) -> Watch:
        """Wake once, then probe slot 0 from a new description at the next sleep."""
        sleeps.append(None)
        if len(sleeps) == 1:
            return Watch()
        probe = os.open(locks / "ge-lane-0.lock", os.O_RDWR)
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            free.append(True)
        except BlockingIOError:
            free.append(False)
        finally:
            os.close(probe)
        raise _StopScan

    monkeypatch.setattr(suite_lock, "_lock_waiter", Helper)
    monkeypatch.setattr(suite_lock, "_arm_release", arm)
    try:
        with pytest.raises(_StopScan):
            suite_lock.acquire_slots(2)
        assert free == [True]
    finally:
        held[1].close()


def test_a_two_slot_run_starts_only_after_two_slots_are_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A two-slot run stays blocked after one release and takes both ids after two."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    held = [suite_lock.acquire_slots(1) for _ in range(suite_lock.SLOT_COUNT)]
    code = (
        "import os, suite_lock\n"
        "suite_lock.LOCK_DIRECTORY = os.environ['LOCKS']\n"
        "slots = suite_lock.acquire_slots(2)\n"
        "print(*slots.indexes, flush=True)\n"
        "slots.close()\n"
    )
    waiter = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=Path(suite_lock.__file__).parent,
        env=os.environ
        | {"PYTHONPATH": str(Path(suite_lock.__file__).parent), "LOCKS": str(locks)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    first, second = held[0].indexes[0], held[1].indexes[0]
    closed: set[int] = set()
    try:
        assert waiter.stderr is not None and waiter.stdout is not None
        assert "lane-slot: waiting" in _line(waiter.stderr)
        held[0].close()
        closed.add(0)
        assert not select.select([waiter.stdout], [], [], 1)[0]
        assert waiter.poll() is None
        held[1].close()
        closed.add(1)
        assert waiter.wait(timeout=5) == 0
        assert {int(part) for part in _line(waiter.stdout).split()} == {first, second}
    finally:
        _stop(waiter)
        for index, slots in enumerate(held):
            if index not in closed:
                slots.close()


def test_a_killed_holder_wakes_a_waiting_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slot owner that is killed still frees its lane for the next run."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    holder_code = (
        "import os, time, suite_lock\n"
        "suite_lock.LOCK_DIRECTORY = os.environ['LOCKS']\n"
        "held = [suite_lock.acquire_slots(1) for _ in range(suite_lock.SLOT_COUNT)]\n"
        "print('held', flush=True)\n"
        "time.sleep(120)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code],
        cwd=Path(suite_lock.__file__).parent,
        env=os.environ
        | {
            "PYTHONPATH": str(Path(suite_lock.__file__).parent),
            "LOCKS": str(locks),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    waiter = None
    try:
        assert holder.stdout is not None and _line(holder.stdout) == "held\n"
        waiter = _slot_child(locks, 1)
        assert waiter.stderr is not None
        assert "lane-slot: waiting" in _line(waiter.stderr)
        holder.kill()
        holder.wait()
        assert waiter.wait(timeout=5) == 0
    finally:
        _stop(holder)
        if waiter is not None:
            _stop(waiter)


def test_an_older_exclusive_suite_lock_blocks_a_new_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A legacy exclusive lock and a lane slot never use one worker database."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    os.makedirs(locks, mode=0o700)
    legacy = os.open(suite_lock.lock_path(), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(legacy, fcntl.LOCK_EX)
    waiter = _slot_child(locks, 1)
    try:
        assert waiter.stderr is not None
        assert "legacy suite lock" in _line(waiter.stderr)
        assert waiter.poll() is None
        fcntl.flock(legacy, fcntl.LOCK_UN)
        assert waiter.wait(timeout=5) == 0
    finally:
        _stop(waiter)
        os.close(legacy)
    slots = suite_lock.acquire_slots(1)
    shared = os.open(suite_lock.lock_path(), os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(shared, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        slots.close()
        os.close(shared)


def test_a_child_keeps_the_slot_after_the_parent_fd_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A killed runner's child still holds the slot until that child exits."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    slots = suite_lock.acquire_slots(1)
    path = locks / f"ge-lane-{slots.indexes[0]}.lock"
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        pass_fds=slots.inherited,
    )
    os.close(slots.inherited[0])
    probe = os.open(path, os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        child.kill()
        child.wait()
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(probe, fcntl.LOCK_UN)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        os.close(probe)
        slots._fds.clear()
        slots.close()


def test_a_bounded_run_child_keeps_the_slot_after_the_runner_dies(
    tmp_path: Path,
) -> None:
    """Killing the bounded runner leaves its slot held until that pytest exits."""
    locks = tmp_path / "locks"
    work = tmp_path / "work"
    work.mkdir()
    (work / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    (work / "test_hold.py").write_text(
        "import time\n\ndef test_hold():\n    time.sleep(60)\n"
    )
    script = (
        "import os, sys\n"
        "from scripts import suite_lock\n"
        "from scripts.lanes import bounded_suite\n"
        "suite_lock.LOCK_DIRECTORY = os.environ['LOCKS']\n"
        "slots = suite_lock.acquire_slots(1)\n"
        "print(slots.indexes[0], flush=True)\n"
        "budget = bounded_suite.Budget('t', 1, 512, 1)\n"
        "bounded_suite.run([sys.argv[2:]], budget, [], cwd=sys.argv[1],\n"
        "    workers=slots.indexes, slot_fds=slots.inherited,\n"
        "    holders=dict(zip(slots.indexes, slots.inherited, strict=False)))\n"
    )
    root = Path(suite_lock.__file__).resolve().parents[1]
    err = tmp_path / "runner.err"
    err_fh = err.open("w")
    runner = subprocess.Popen(
        [sys.executable, "-c", script, str(work), str(work / "test_hold.py")],
        cwd=root,
        env=os.environ | {"LOCKS": str(locks), "PYTHONPATH": str(root)},
        stdout=subprocess.PIPE,
        stderr=err_fh,
        text=True,
    )
    probe = None
    child = None
    try:
        assert runner.stdout is not None
        index = int(_line(runner.stdout, 10))
        slot = locks / f"ge-lane-{index}.lock"
        try:
            child = _holder_after(slot, runner.pid, runner)
        except AssertionError:
            err_fh.flush()
            raise AssertionError(err.read_text()[-2000:]) from None
        runner.kill()
        runner.wait()
        probe = os.open(slot, os.O_RDWR)
        with pytest.raises(BlockingIOError):
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child, 9)
        # The group's exit frees the lock. A child waiting on it is that event.
        with suite_lock._lock_waiter(probe) as freed:
            _exited(freed.pid)
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(probe, fcntl.LOCK_UN)
    finally:
        if runner.poll() is None:
            runner.kill()
            runner.wait()
        if child is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, 9)
        if probe is not None:
            os.close(probe)
        err_fh.close()


def test_the_wrapper_strips_xdist_behind_uv_run() -> None:
    """`uv run pytest -n` still keeps one worker on the one slot."""
    cases = {
        ("uv", "run", "pytest", "-n", "auto", "t.py"): (
            "uv",
            "run",
            "pytest",
            "t.py",
        ),
        ("uv", "run", "--frozen", "pytest", "-n", "auto", "t.py"): (
            "uv",
            "run",
            "--frozen",
            "pytest",
            "t.py",
        ),
        ("uv", "run", "--with", "plugin", "pytest", "-n", "4", "t.py"): (
            "uv",
            "run",
            "--with",
            "plugin",
            "pytest",
            "t.py",
        ),
        ("uv", "run", "--project", "x", "python", "-m", "pytest", "-n", "2", "t.py"): (
            "uv",
            "run",
            "--project",
            "x",
            "python",
            "-m",
            "pytest",
            "t.py",
        ),
        ("uv", "run", "--", "pytest", "-n", "auto", "t.py"): (
            "uv",
            "run",
            "--",
            "pytest",
            "t.py",
        ),
        ("uv", "run", "-p", "3.12", "pytest", "-n", "auto", "t.py"): (
            "uv",
            "run",
            "-p",
            "3.12",
            "pytest",
            "t.py",
        ),
        ("uv", "run", "--env-file", ".env", "pytest", "-n", "4", "t.py"): (
            "uv",
            "run",
            "--env-file",
            ".env",
            "pytest",
            "t.py",
        ),
        ("uv", "run", "-n", "pytest", "-n", "auto", "t.py"): (
            "uv",
            "run",
            "-n",
            "pytest",
            "t.py",
        ),
    }
    for given, kept in cases.items():
        assert suite_lock._one_worker(list(given)) == list(kept)


@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGHUP])
def test_a_stop_signal_reaps_the_lock_helpers(
    stop: signal.Signals, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SIGTERM or SIGHUP to a queued run stops the helpers blocked on its busy slots."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    held = [suite_lock.acquire_slots(1) for _ in range(suite_lock.SLOT_COUNT)]
    waiter = _slot_child(locks, 1)
    helpers: list[int] = []
    try:
        assert waiter.stderr is not None
        assert "lane-slot: waiting" in _line(waiter.stderr)
        listed = subprocess.run(
            ["pgrep", "-P", str(waiter.pid)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.split()
        helpers = [int(pid) for pid in listed]
        assert helpers
        waiter.send_signal(stop)
        waiter.wait(timeout=5)
        for pid in helpers:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        if waiter.poll() is None:
            waiter.kill()
            waiter.wait()
        for pid in helpers:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, 9)
        for slots in held:
            slots.close()


def test_an_ignored_sighup_stays_ignored_while_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queued run started under `nohup` keeps waiting through a hangup."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    held = [suite_lock.acquire_slots(1) for _ in range(suite_lock.SLOT_COUNT)]
    waiter = _slot_child(locks, 1, ignore_hup=True)
    try:
        assert waiter.stderr is not None and waiter.stdout is not None
        assert "lane-slot: waiting" in _line(waiter.stderr)
        waiter.send_signal(signal.SIGHUP)
        held.pop().close()
        assert "got" in _line(waiter.stdout)
        assert waiter.wait(timeout=5) == 0
    finally:
        if waiter.poll() is None:
            waiter.kill()
            waiter.wait()
        for slots in held:
            slots.close()


def test_the_wrapper_strips_xdist_and_passes_the_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One slot stays one worker, and the command inherits the slot descriptor."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    monkeypatch.setattr(suite_lock, "make_gate_temp_dir", lambda: str(tmp_path))
    monkeypatch.setenv("PYTEST_ADDOPTS", "-n 4 -x")
    seen: dict[str, object] = {}

    def fake_run(argv, *, env, pass_fds=()):
        """Record the launch without starting pytest."""
        seen["argv"] = argv
        seen["addopts"] = env.get("PYTEST_ADDOPTS")
        seen["worker"] = env.get("PYTEST_XDIST_WORKER")
        seen["fds"] = pass_fds
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(suite_lock.subprocess, "run", fake_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "suite_lock.py",
            "--",
            sys.executable,
            "-m",
            "pytest",
            "-n",
            "2",
            "t.py",
        ],
    )
    assert suite_lock.main() == 0
    assert seen["argv"] == [sys.executable, "-m", "pytest", "t.py"]
    assert seen["addopts"] == "-x"
    assert seen["worker"] == "gw0"
    assert seen["fds"]


def test_a_release_wakes_a_waiter_blocked_on_another_dead_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One dead holder does not hide a different slot that just became free."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    held = [suite_lock.acquire_slots(1) for _ in range(suite_lock.SLOT_COUNT)]
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    dead = gone.pid
    gone.wait()
    suite_lock.note_holder(held[0].inherited[0], dead)
    waiter = _slot_child(locks, 1)
    try:
        assert waiter.stderr is not None
        assert "lane-slot: waiting" in _line(waiter.stderr)
        held[1].close()
        assert waiter.wait(timeout=5) == 0
    finally:
        _stop(waiter)
        for slots in held:
            with contextlib.suppress(OSError):
                slots.close()


def test_a_taken_slot_stays_locked_when_the_dead_holder_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slot this waiter took stays locked after the inherited holder exits."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    held = [suite_lock.acquire_slots(1) for _ in range(suite_lock.SLOT_COUNT)]
    fd = held[0].inherited[0]
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], pass_fds=(fd,)
    )
    reaped = subprocess.Popen([sys.executable, "-c", "pass"])
    dead = reaped.pid
    reaped.wait()
    suite_lock.note_holder(fd, dead)
    os.close(fd)
    held[0]._fds.clear()
    code = (
        "import os, time, suite_lock\n"
        "suite_lock.LOCK_DIRECTORY = os.environ['LOCKS']\n"
        "slots = suite_lock.acquire_slots(1)\n"
        "print(slots.indexes[0], flush=True)\n"
        "time.sleep(30)\n"
    )
    waiter = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=Path(suite_lock.__file__).parent,
        env=os.environ
        | {"PYTHONPATH": str(Path(suite_lock.__file__).parent), "LOCKS": str(locks)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    probe = None
    try:
        assert waiter.stderr is not None and waiter.stdout is not None
        assert "lane-slot: waiting" in _line(waiter.stderr)
        child.kill()
        child.wait()
        index = int(_line(waiter.stdout, 10))
        probe = os.open(locks / f"ge-lane-{index}.lock", os.O_RDWR)
        with pytest.raises(BlockingIOError):
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        _stop(waiter)
        if probe is not None:
            os.close(probe)
        for slots in held:
            with contextlib.suppress(OSError):
                slots.close()


def test_a_recycled_holder_pid_still_wakes_when_the_lock_frees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An alive pid that does not hold the slot still wakes when the lock frees."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    held = [suite_lock.acquire_slots(1) for _ in range(suite_lock.SLOT_COUNT)]
    fd = held[0].inherited[0]
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], pass_fds=(fd,)
    )
    suite_lock.note_holder(fd, os.getpid())
    os.close(fd)
    held[0]._fds.clear()
    waiter = _slot_child(locks, 1)
    try:
        assert waiter.stderr is not None
        assert "lane-slot: waiting" in _line(waiter.stderr)
        child.kill()
        child.wait()
        assert waiter.wait(timeout=5) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        _stop(waiter)
        for slots in held:
            with contextlib.suppress(OSError):
                slots.close()


def test_an_exited_lock_helper_makes_the_scan_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A helper that already took the slot and exited is scanned again."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    held = [suite_lock.acquire_slots(1) for _ in range(suite_lock.SLOT_COUNT)]
    fd = held[0].inherited[0]
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], pass_fds=(fd,)
    )
    reaped = subprocess.Popen([sys.executable, "-c", "pass"])
    dead = reaped.pid
    reaped.wait()
    suite_lock.note_holder(fd, dead)
    wanted = held[0].indexes[0]
    os.close(fd)
    held[0]._fds.clear()
    code = (
        "import os, subprocess, suite_lock\n"
        "real = suite_lock._lock_waiter\n"
        "def already_done(fd):\n"
        "    try:\n"
        "        os.kill(int(os.environ['RELEASE_PID']), 9)\n"
        "    except ProcessLookupError:\n"
        "        pass\n"
        "    proc = real(fd)\n"
        "    try:\n"
        "        proc.wait(timeout=0.2)\n"
        "    except subprocess.TimeoutExpired:\n"
        "        return proc\n"
        "    return proc\n"
        "suite_lock._lock_waiter = already_done\n"
        "suite_lock.LOCK_DIRECTORY = os.environ['LOCKS']\n"
        "slots = suite_lock.acquire_slots(1)\n"
        "print(slots.indexes[0], flush=True)\n"
        "slots.close()\n"
    )
    waiter = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=Path(suite_lock.__file__).parent,
        env=os.environ
        | {
            "PYTHONPATH": str(Path(suite_lock.__file__).parent),
            "LOCKS": str(locks),
            "RELEASE_PID": str(child.pid),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert waiter.stdout is not None
        assert int(_line(waiter.stdout, 15)) == wanted
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        _stop(waiter)
        for slots in held:
            with contextlib.suppress(OSError):
                slots.close()


def test_a_holder_update_keeps_a_readable_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rewriting the holder never leaves the slot file blank for a waiter."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    slots = suite_lock.acquire_slots(1)
    fd = slots.inherited[0]
    blanks: list[bytes] = []

    def read_pid() -> None:
        """Sample the pid while it is being rewritten."""
        for _ in range(400):
            raw = os.pread(fd, 64, 0).strip()
            if not raw:
                blanks.append(raw)

    reader = threading.Thread(target=read_pid)
    reader.start()
    try:
        for _ in range(400):
            suite_lock.note_holder(fd, os.getpid())
        reader.join()
        assert blanks == []
    finally:
        slots.close()


def test_a_dead_owner_pid_blocks_instead_of_spinning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A killed runner's child keeps the slot, and the waiter sleeps until it exits."""
    locks = tmp_path / "locks"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(locks))
    held = [suite_lock.acquire_slots(1) for _ in range(suite_lock.SLOT_COUNT)]
    slots = held[0]
    fd = slots.inherited[0]
    script = (
        "import os, sys, time, subprocess\n"
        "fd = int(sys.argv[1])\n"
        "gone = subprocess.Popen([sys.executable, '-c', 'pass'])\n"
        "pid = gone.pid\n"
        "gone.wait()\n"
        "os.lseek(fd, 0, os.SEEK_SET)\n"
        "os.ftruncate(fd, 0)\n"
        "os.write(fd, str(pid).encode())\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(fd)],
        pass_fds=(fd,),
        stdout=subprocess.PIPE,
        text=True,
    )
    waiter = None
    try:
        assert child.stdout is not None and _line(child.stdout) == "ready\n"
        os.close(fd)
        slots._fds.clear()
        waiter = _slot_child(locks, 1)
        assert waiter.stderr is not None and waiter.stdout is not None
        assert "lane-slot: waiting" in _line(waiter.stderr)
        assert not select.select([waiter.stdout], [], [], 0.8)[0]
        cpu = subprocess.run(
            ["ps", "-o", "%cpu=", "-p", str(waiter.pid)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert float(cpu.strip() or "0") < 30
        child.kill()
        child.wait()
        assert waiter.wait(timeout=5) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        if waiter is not None:
            _stop(waiter)
        for other in held[1:]:
            other.close()
        slots._fds.clear()
        slots.close()


def test_linux_wait_arms_inotify_through_libc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Python has no os.inotify_init; a Linux wait watches the stamp through libc."""
    stamp = tmp_path / "stamp"
    stamp.write_bytes(b"x")
    notify = os.open(stamp, os.O_RDONLY)
    holder = os.open(stamp, os.O_RDONLY)

    class Call:
        """A ctypes stand-in that records one libc call."""

        def __init__(self, result: int) -> None:
            """Return `result` from every call."""
            self.result = result
            self.argtypes = None
            self.restype = None
            self.seen: tuple[object, ...] = ()

        def __call__(self, *args: object) -> int:
            """Record the arguments and return the canned descriptor."""
            self.seen = args
            return self.result

    init, add = Call(notify), Call(1)

    class Library:
        """The libc symbols the Linux wait uses."""

        def __init__(self) -> None:
            """Expose inotify_init1 and inotify_add_watch."""
            self.inotify_init1 = init
            self.inotify_add_watch = add

    monkeypatch.setattr(suite_lock.ctypes, "CDLL", lambda *_a, **_k: Library())
    monkeypatch.setattr(suite_lock.os, "pidfd_open", lambda _pid: holder, raising=False)
    watch = None
    try:
        watch = suite_lock._arm_linux(str(stamp), [os.getpid()])
        assert watch is not None and watch.inotify == notify
        assert init.seen == (os.O_CLOEXEC,)
        assert add.seen[2] == 2
        assert os.fsdecode(add.seen[1]) == str(stamp)
        assert watch.pidfds == [holder]
    finally:
        if watch is not None:
            watch.close()
        else:
            os.close(notify)
            os.close(holder)


def test_linux_wait_watches_proc_when_pidfd_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without pidfd, the inotify descriptor becoming readable wakes the waiter."""
    stamp = tmp_path / "stamp"
    stamp.write_bytes(b"x")
    notify, poke = os.pipe()
    calls: list[tuple[object, ...]] = []

    class Init:
        """A stand-in that returns the inotify descriptor."""

        argtypes = None
        restype = None

        def __call__(self, *_args: object) -> int:
            """Return the real descriptor the test will close."""
            return notify

    class Add:
        """A stand-in that records every inotify_add_watch."""

        argtypes = None
        restype = None

        def __call__(self, *args: object) -> int:
            """Record the watch and report success."""
            calls.append(args)
            return 1

    class Library:
        """libc with inotify and no other symbols."""

        def __init__(self) -> None:
            """Expose the two inotify calls."""
            self.inotify_init1 = Init()
            self.inotify_add_watch = Add()

    def missing(_pid: int) -> int:
        """The kernel has no pidfd."""
        raise OSError(errno.ENOSYS, "enosys")

    monkeypatch.setattr(suite_lock.ctypes, "CDLL", lambda *_a, **_k: Library())
    monkeypatch.setattr(suite_lock.os, "pidfd_open", missing, raising=False)
    watch = None
    try:
        watch = suite_lock._arm_linux(str(stamp), [4321])
        assert watch is not None and watch.pidfds == []
        assert ("/proc/4321", 0x400) in {
            (os.fsdecode(path), mask) for _fd, path, mask in calls
        }
        woke = threading.Event()

        def wait() -> None:
            """Block on the proc watch until its descriptor is readable."""
            assert watch is not None
            watch.block()
            woke.set()

        threading.Thread(target=wait).start()
        assert not woke.wait(0.2)
        os.write(poke, b"x")
        assert woke.wait(2)
    finally:
        if watch is not None:
            watch.close()
        else:
            os.close(notify)
        os.close(poke)


def test_a_lock_helpers_exit_wakes_a_linux_wait_without_pidfds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A real helper wakes the Linux wait before its process is reaped."""
    quiet_read, quiet_write = os.pipe()
    monkeypatch.setattr(suite_lock, "_linux_inotify", lambda _path: quiet_read)
    lock = tmp_path / "held.lock"
    try:
        with lock.open("w") as holder, lock.open("r") as waiter:
            fcntl.flock(holder, fcntl.LOCK_EX)
            with suite_lock._lock_waiter(waiter.fileno()) as helper:
                assert helper.stdout is not None
                fd = helper.stdout.fileno()
                watch = suite_lock._arm_linux(str(lock), [], (fd,))
                assert watch is not None
                woke = threading.Event()
                closed: set[int] = set()

                def wait() -> None:
                    """Record the closed descriptor reported by the kernel."""
                    closed.update(watch.block())
                    woke.set()

                try:
                    try:
                        threading.Thread(target=wait, daemon=True).start()
                        assert not woke.wait(0.2)
                    finally:
                        fcntl.flock(holder, fcntl.LOCK_UN)
                    assert woke.wait(2)
                    assert closed == {fd}
                    assert helper.returncode is None
                    assert helper.wait() == 0
                finally:
                    watch.close()
    finally:
        os.close(quiet_write)


def test_a_python_without_pidfd_open_watches_proc_instead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """uv's Linux Python lacks `os.pidfd_open`, which counts as a missing syscall."""
    added: list[str] = []
    monkeypatch.delattr(suite_lock.os, "pidfd_open", raising=False)
    monkeypatch.setattr(suite_lock, "_linux_inotify", lambda _path: 99)

    def add(_fd: int, path: str, _mask: int) -> bool:
        """Record the path instead of watching it."""
        added.append(path)
        return True

    monkeypatch.setattr(suite_lock, "_inotify_add", add)
    assert suite_lock._arm_linux("/stamp", [123]) is not None
    assert added == ["/proc/123"]


OWNED = f"ge_test_slot_u{os.geteuid()}"
SLOT_DATABASE = f"postgresql+asyncpg://ge:ge@localhost:5432/{OWNED}"
CALLER_DATABASE = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_2339_x"
OTHER_SERVER = "postgresql+asyncpg://ge:ge@127.0.0.1:62754/ge_test_rampup_t123"
OTHER_SERVER_SLOT = f"postgresql+asyncpg://ge:ge@127.0.0.1:62754/{OWNED}"
CALLERS = [
    (CALLER_DATABASE, SLOT_DATABASE),
    (None, SLOT_DATABASE),
    (OTHER_SERVER, OTHER_SERVER_SLOT),
]
PROBE = (
    "import os\n\n\ndef test_probe():\n"
    '    """Write the database URL and worker id this test saw."""\n'
    "    with open(os.environ['PROBE_LOG'], 'w') as log:\n"
    "        log.write(os.environ.get('GE_API_TEST_DATABASE_URL', 'unset')\n"
    "                  + '\\n' + os.environ['PYTEST_XDIST_WORKER'])\n"
)
LANE_PROBE = (
    "import os\n\n\ndef test_probe():\n"
    '    """Write the database URL this lane saw, under its worker id."""\n'
    "    name = os.environ['PYTEST_XDIST_WORKER']\n"
    "    with open(os.path.join(os.environ['PROBE_DIR'], name), 'w') as log:\n"
    "        log.write(os.environ['GE_API_TEST_DATABASE_URL'])\n"
)


@pytest.mark.parametrize("taken", [0, 1])
@pytest.mark.parametrize(("caller", "slot"), CALLERS)
def test_a_gate_lane_runs_on_the_slot_database_whatever_the_caller_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caller: str | None,
    slot: str,
    taken: int,
) -> None:
    """The gate's real lane process sees the slot database and the id of the slot it
    holds, after another run already holds the first `taken` slots."""
    probe, log = tmp_path / "test_probe.py", tmp_path / "probe.log"
    probe.write_text(PROBE)
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(tmp_path / "locks"))
    monkeypatch.setattr(bounded_suite, "_suite_root", lambda *_: str(tmp_path))
    monkeypatch.setattr(bounded_suite, "enter", lambda _budget: None)
    monkeypatch.setattr(
        sys, "argv", ["bounded_suite.py", "gate", "--suite-lock", str(probe)]
    )
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("PROBE_LOG", str(log))
    monkeypatch.delenv("GE_TEST_MAX_LANES", raising=False)
    if caller is None:
        monkeypatch.delenv("GE_API_TEST_DATABASE_URL", raising=False)
    else:
        monkeypatch.setenv("GE_API_TEST_DATABASE_URL", caller)
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    others = [suite_lock.acquire_slots(1) for _ in range(taken)]
    try:
        assert bounded_suite.main() == 0
    finally:
        for slots in others:
            slots.close()
    assert log.read_text().split("\n") == [slot, f"gw{taken}"]


def test_two_held_lanes_each_run_on_the_slot_database_under_their_own_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lanes on slots 0 and 2, with another run on slot 1, run at once and each sees
    the slot database and its own worker id, the caller's server kept."""
    logs = tmp_path / "logs"
    logs.mkdir()
    files = [tmp_path / "test_a.py", tmp_path / "test_b.py"]
    for file in files:
        file.write_text(LANE_PROBE)
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(tmp_path / "locks"))
    monkeypatch.setenv("PROBE_DIR", str(logs))
    monkeypatch.setenv("GE_API_TEST_DATABASE_URL", OTHER_SERVER)
    first, middle = suite_lock.acquire_slots(1), suite_lock.acquire_slots(1)
    first.close()
    slots = suite_lock.acquire_slots(1, up_to=2)
    middle.close()
    try:
        assert slots.indexes == [0, 2]
        holders = dict(zip(slots.indexes, slots.inherited, strict=False))
        code = bounded_suite.run(
            [[str(file)] for file in files],
            bounded_suite.Budget("t", 2, 512, 1),
            [],
            cwd=tmp_path,
            workers=slots.indexes,
            slot_fds=slots.inherited,
            holders=holders,
        )
    finally:
        slots.close()
    assert code == 0
    seen = {path.name: path.read_text() for path in logs.iterdir()}
    assert seen == {"gw0": OTHER_SERVER_SLOT, "gw2": OTHER_SERVER_SLOT}


@pytest.mark.parametrize(("caller", "slot"), CALLERS[::2])
def test_the_wrapper_gives_its_command_the_slot_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    caller: str,
    slot: str,
) -> None:
    """`suite_lock.py --` runs its command on the slot database and worker id."""
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(tmp_path / "locks"))
    monkeypatch.setattr(suite_lock, "make_gate_temp_dir", lambda: str(tmp_path))
    monkeypatch.setenv("GE_API_TEST_DATABASE_URL", caller)
    names = "os.environ['GE_API_TEST_DATABASE_URL'], os.environ['PYTEST_XDIST_WORKER']"
    show = f"import os; print({names})"
    monkeypatch.setattr(
        sys, "argv", ["suite_lock.py", "--", sys.executable, "-c", show]
    )
    assert suite_lock.main() == 0
    assert capfd.readouterr().out.split() == [slot, "gw0"]


@pytest.mark.parametrize(
    ("caller", "slot"),
    [
        (
            "postgresql+asyncpg:///ge_test_x?host=/var/run/postgresql",
            "postgresql+asyncpg:///ge_test_slot_u501?host=/var/run/postgresql",
        ),
        (
            "postgresql+asyncpg://ge:ge@db:5544/ge_test_x?ssl=disable",
            "postgresql+asyncpg://ge:ge@db:5544/ge_test_slot_u501?ssl=disable",
        ),
        (
            "postgresql+asyncpg://u:p%40w@h:5432/ge_test_x",
            "postgresql+asyncpg://u:p%40w@h:5432/ge_test_slot_u501",
        ),
        (
            "postgresql+asyncpg://ge:p#w@localhost:5432/ge_test_x",
            "postgresql+asyncpg://ge:p#w@localhost:5432/ge_test_slot_u501",
        ),
        (
            "postgresql+asyncpg://ge:p?w@localhost:5432/ge_test_x?ssl=disable",
            "postgresql+asyncpg://ge:p?w@localhost:5432/ge_test_slot_u501?ssl=disable",
        ),
        (
            "postgresql+asyncpg://ge:p#ss?w@db.internal:5544/ge_test_x?ssl=disable",
            "postgresql+asyncpg://ge:p#ss?w@db.internal:5544/ge_test_slot_u501?ssl=disable",
        ),
        (
            "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_x?Database=x&ssl=disable",
            "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_slot_u501?Database=x&ssl=disable",
        ),
    ],
)
def test_the_slot_database_keeps_everything_but_the_database_name(
    caller: str, slot: str
) -> None:
    """A socket host, a query and an escaped or raw `#`/`?` password all carry over."""
    environment = suite_lock.slot_environment(0, caller, uid=501)
    assert environment["GE_API_TEST_DATABASE_URL"] == slot


@pytest.mark.parametrize(
    ("query", "ssl"),
    [
        ("database=ge_test_agent&ssl=disable", "disable"),
        ("ssl=disable&database=ge_test_agent", "disable"),
        ("database=ge_test_agent", None),
        ("%64atabase=ge_test_agent&ssl=disable", "disable"),
    ],
)
def test_a_database_query_key_cannot_move_a_slot_holder_to_another_database(
    query: str, ssl: str | None
) -> None:
    """asyncpg applies the query after the path, so the slot URL carries no `database`
    key and the dialect still connects to the slot database, with the other keys."""
    caller = f"postgresql+asyncpg://ge:ge@localhost:5432/ge_test_agent?{query}"
    slot = suite_lock.slot_environment(0, caller, uid=501)["GE_API_TEST_DATABASE_URL"]
    url = make_url(slot)
    options = url.get_dialect()().create_connect_args(url)[1]
    assert options["database"] == "ge_test_slot_u501"
    assert options.get("ssl") == ssl


@pytest.mark.parametrize(
    "query",
    [
        "dbname=ge_test_agent&sslmode=disable",
        "sslmode=disable&dbname=ge_test_agent",
        "%64bname=ge_test_agent&sslmode=disable",
        "database=ge_test_agent&dbname=ge_test_agent&sslmode=disable",
    ],
)
def test_a_dbname_query_key_cannot_move_a_psycopg_slot_holder_to_another_database(
    query: str,
) -> None:
    """The psycopg dialect applies the query after the path, as sync setup uses it, so
    the slot URL carries no `dbname` and still connects to the slot database."""
    caller = f"postgresql+psycopg://ge:ge@localhost:5432/ge_test_agent?{query}"
    slot = suite_lock.slot_environment(0, caller, uid=501)["GE_API_TEST_DATABASE_URL"]
    url = make_url(slot)
    options = url.get_dialect()().create_connect_args(url)[1]
    assert options["dbname"] == "ge_test_slot_u501"
    assert options.get("sslmode") == "disable"


def test_two_accounts_on_one_server_get_two_slot_databases() -> None:
    """The slot database follows the lock's owner, so accounts sharing a server never
    share a slot's `_gw<n>` database."""
    caller = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_x"
    urls = [
        suite_lock.slot_environment(0, caller, uid=uid)["GE_API_TEST_DATABASE_URL"]
        for uid in (501, 502)
    ]
    assert urls == [
        "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_slot_u501",
        "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_slot_u502",
    ]


def test_the_default_server_is_the_one_the_test_helpers_default_to() -> None:
    """A caller naming no test database gets the server `ge_api.testing` defaults to."""
    from ge_api import testing

    assert suite_lock.DEFAULT_TEST_URL == testing.DEFAULT_TEST_DSN


def test_an_empty_database_url_is_refused_not_replaced_by_the_default() -> None:
    """A set but empty `GE_API_TEST_DATABASE_URL` fails like `ge_api.testing` reads it,
    never naming the default server."""
    with pytest.raises(ValueError, match="not a database URL"):
        suite_lock.slot_environment(0, "", uid=501)


def test_a_run_holding_no_slot_keeps_the_callers_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker id the run does not hold stays off the slot database, so no holder's
    database is reachable without its slot."""
    probe, log = tmp_path / "test_probe.py", tmp_path / "probe.log"
    probe.write_text(PROBE)
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    monkeypatch.setenv("PROBE_LOG", str(log))
    monkeypatch.setenv("GE_API_TEST_DATABASE_URL", CALLER_DATABASE)
    budget = bounded_suite.Budget("t", 1, 512, 1)
    planned = [[str(probe)]]
    assert bounded_suite.run(planned, budget, [], cwd=tmp_path, workers=[4]) == 0
    assert log.read_text().split("\n") == [CALLER_DATABASE, "gw4"]
