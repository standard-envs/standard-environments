"""Bounded runs: small chunks on a few lanes, inside one memory and CPU cap."""

import os
import resource
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.lanes import bounded_suite

REPO = Path(__file__).resolve().parents[2]

GATE = bounded_suite.BUDGETS["gate"]


@pytest.mark.parametrize(
    ("name", "limit", "lanes"),
    [
        ("gate", None, 1),
        ("gate", "1", 1),
        ("gate", "2", 1),
        ("gate", "99", 1),
    ],
)
def test_main_caps_lanes_without_increasing_each_lanes_resources(
    monkeypatch: pytest.MonkeyPatch, name: str, limit: str | None, lanes: int
) -> None:
    """The CLI dispatches the selected targets with the requested concurrency cap."""
    if limit is None:
        monkeypatch.delenv("GE_TEST_MAX_LANES", raising=False)
    else:
        monkeypatch.setenv("GE_TEST_MAX_LANES", limit)
    monkeypatch.setattr(sys, "argv", ["bounded_suite.py", name, "test_one.py"])
    entered: list[bounded_suite.Budget] = []

    def enter(budget: bounded_suite.Budget) -> None:
        """Record the resource boundary without re-executing this test process."""
        entered.append(budget)

    def chunks(targets: list[str]) -> list[list[str]]:
        """Keep the original requested test target in the dispatch contract."""
        assert targets == ["test_one.py"]
        return [targets]

    def run(
        planned: list[list[str]],
        budget: bounded_suite.Budget,
        args: list[str],
        **_k: object,
    ) -> int:
        """Check the lane cap reaches execution without losing targets or limits."""
        assert planned == [["test_one.py"]] and args == []
        assert entered == [budget]
        assert budget.lanes == lanes
        assert budget.memory_mb == 1536 * lanes and budget.cpus == lanes
        return 0

    class _Slots:
        """A lane slot that does not touch the machine pool."""

        def __init__(self, count: int, *, up_to: int = 0) -> None:
            """Remember how many slots the run asked for."""
            self.indexes = list(range(max(count, up_to)))
            self.inherited: tuple[int, ...] = ()

        def close(self) -> None:
            """Release nothing; the test never locked a slot."""

    monkeypatch.setattr(bounded_suite, "acquire_slots", _Slots)
    monkeypatch.setattr(bounded_suite, "enter", enter)
    monkeypatch.setattr(bounded_suite, "chunks", chunks)
    monkeypatch.setattr(bounded_suite, "run", run)
    assert bounded_suite.main() == 0


@pytest.mark.parametrize("limit", ["0", "-1", "invalid", ""])
def test_invalid_lane_cap_refuses_execution(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], limit: str
) -> None:
    """An invalid cap cannot silently run the default parallel gate."""
    monkeypatch.setenv("GE_TEST_MAX_LANES", limit)
    monkeypatch.setattr(sys, "argv", ["bounded_suite.py", "gate", "test_one.py"])

    def enter(budget: bounded_suite.Budget) -> None:
        """Reject any resource entry after invalid configuration."""
        pytest.fail(f"entered budget {budget}")

    monkeypatch.setattr(bounded_suite, "enter", enter)
    assert bounded_suite.main() == 2
    assert "GE_TEST_MAX_LANES must be a positive integer" in capsys.readouterr().err


def _write(root: Path, files: dict[str, str]) -> None:
    """Write *files* under *root*."""
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def test_targets_split_into_chunks_of_five_files(tmp_path: Path) -> None:
    """A process's memory grows with each test it runs, so none runs more than five
    files, and a folder becomes its test files, skipping what pytest skips."""
    _write(tmp_path, {f"tests/test_{n}.py": "" for n in range(7)})
    _write(tmp_path, {"tests/.cache/test_x.py": "", "tests/node_modules/test_y.py": ""})
    planned = bounded_suite.chunks([str(tmp_path / "tests")])
    assert [len(chunk) for chunk in planned] == [5, 2]
    folders = {Path(f).parent.name for chunk in planned for f in chunk}
    assert folders == {"tests"}


def test_files_sharing_a_module_name_never_share_a_chunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pytest refuses two package-less `test_compare.py` files in one session, a pair
    `packages/ge-criteria` and the run-analysis plugin both carry."""
    monkeypatch.chdir(tmp_path)
    for package in ("core/tests", "core/tests/unit"):
        _write(tmp_path, {f"{package}/__init__.py": ""})
    targets = ["criteria/tests/test_compare.py", "plugin/tests/test_compare.py"]
    _write(
        tmp_path, {path: "" for path in [*targets, "core/tests/unit/test_compare.py"]}
    )
    assert bounded_suite.chunks([*targets, "core/tests"]) == [
        ["criteria/tests/test_compare.py", "core/tests/unit/test_compare.py"],
        ["plugin/tests/test_compare.py"],
    ]


def test_a_capped_machine_runs_inside_a_scope_without_swap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Linux holds the whole run to the budget, a share for each of its lanes."""
    monkeypatch.setattr(bounded_suite, "capped", lambda: True)
    monkeypatch.setattr(bounded_suite.platform, "system", lambda: "Linux")
    scope = [
        *("systemd-run", "--user", "--scope", "--quiet", "--collect"),
        *("-p", "MemoryMax=3072M", "-p", "MemorySwapMax=0", "-p", "CPUQuota=200%"),
        "--",
    ]
    assert bounded_suite.wrapper(bounded_suite.sized_budget(GATE, 26)) == scope
    gate = bounded_suite.wrapper(GATE)
    assert "MemoryMax=1536M" in gate and "CPUQuota=100%" in gate
    assert "nice" not in gate


def test_a_hung_user_bus_leaves_the_run_uncapped_rather_than_stuck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `systemd-run` that never answers falls back to the per-lane share."""
    (tmp_path / "systemd-run").write_text("#!/bin/sh\nexec sleep 30\n")
    (tmp_path / "systemd-run").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(bounded_suite.platform, "system", lambda: "Linux")
    monkeypatch.setattr(bounded_suite, "PROBE_SECONDS", 0.5)
    bounded_suite.capped.cache_clear()
    started = time.monotonic()
    try:
        assert not bounded_suite.capped()
    finally:
        bounded_suite.capped.cache_clear()
    assert time.monotonic() - started < 10


@pytest.mark.parametrize(
    ("shows", "holds"),
    [("67108864 50000 100000 0", True), ("max 50000 100000 0", False), ("", False)],
)
def test_a_scope_counts_as_a_cap_only_when_its_cgroup_shows_the_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shows: str, holds: bool
) -> None:
    """A user manager without the memory controller still starts a scope asked for
    `MemoryMax`, so only the scope's own cgroup files say the limit holds."""
    (tmp_path / "systemd-run").write_text(f"#!/bin/sh\necho '{shows}'\n")
    (tmp_path / "systemd-run").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(bounded_suite.platform, "system", lambda: "Linux")
    bounded_suite.capped.cache_clear()
    try:
        assert bounded_suite.capped() is holds
    finally:
        bounded_suite.capped.cache_clear()


@pytest.mark.parametrize(
    ("files", "lanes"),
    [(1, 1), (25, 1), (26, 2), (50, 2), (51, 3), (75, 3), (76, 4), (700, 4)],
)
def test_a_gate_takes_a_lane_per_25_test_files_up_to_four(
    files: int, lanes: int
) -> None:
    """698 files on one lane ran six hours; each lane keeps its own 1.5 GB and core."""
    sized = bounded_suite.sized_budget(GATE, files)
    assert (sized.lanes, sized.memory_mb, sized.cpus) == (lanes, 1536 * lanes, lanes)


def test_only_the_lanes_free_now_are_used_and_the_run_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A gate asking for three lanes with one free runs on that one, without waiting."""
    monkeypatch.delenv("GE_TEST_MAX_LANES", raising=False)
    monkeypatch.setattr(sys, "argv", ["bounded_suite.py", "gate", "x.py"])
    planned = [[f"test_{index}.py"] for index in range(60)]

    class Slots:
        """One free slot of the three the run asks for."""

        indexes = [7]
        inherited: tuple[int, ...] = ()

        def __init__(self, count: int, *, up_to: int = 0) -> None:
            """Check the run waits for one lane at most."""
            assert (count, up_to) == (1, 3)

        def close(self) -> None:
            """Release nothing; the test never locked a slot."""

    workers: list[list[int]] = []
    monkeypatch.setattr(bounded_suite, "acquire_slots", Slots)
    monkeypatch.setattr(bounded_suite, "enter", lambda budget: None)
    monkeypatch.setattr(bounded_suite, "chunks", lambda targets: planned)

    def run(chunked, budget, args, **kwargs):
        """Record which lanes the run was given."""
        workers.append(kwargs["workers"])
        return 0

    monkeypatch.setattr(bounded_suite, "run", run)
    assert bounded_suite.main() == 0
    assert workers == [[7]]
    assert "1 of 3 lanes free" in capsys.readouterr().out


def test_a_capped_scope_holds_only_the_lanes_free_when_it_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gate sized for four lanes with one free gets one lane's memory and core."""
    monkeypatch.setattr(bounded_suite, "capped", lambda: True)
    monkeypatch.setattr(bounded_suite, "free_slots", lambda: 1, raising=False)
    started: list[list[str]] = []
    monkeypatch.setattr(bounded_suite.os, "execvp", lambda f, a: started.append(a))
    for name in (bounded_suite.INSIDE, "GE_TEST_MAX_LANES"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    bounded_suite.enter(bounded_suite.sized_budget(GATE, 100))
    assert {"MemoryMax=1536M", "CPUQuota=100%"} <= set(started[0])
    assert os.environ["GE_TEST_MAX_LANES"] == "1"


def test_an_uncapped_gate_runs_at_a_lower_priority_with_pools_held_to_a_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a cgroup nothing bounds the tree's cores, so the gate takes `nice 10`
    and its thread pools take one lane's share of them."""
    monkeypatch.setattr(bounded_suite, "capped", lambda: False)
    monkeypatch.setattr(bounded_suite.platform, "system", lambda: "Linux")
    assert bounded_suite.wrapper(GATE) == ["nice", "-n", "10"]
    monkeypatch.setattr(bounded_suite.os, "execvp", lambda f, a: None)
    for name in (bounded_suite.INSIDE, bounded_suite.SHARE, *bounded_suite.POOLS):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    bounded_suite.enter(GATE)
    assert {os.environ[pool] for pool in bounded_suite.POOLS} == {"1"}
    assert os.environ[bounded_suite.SHARE] == "1536"


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("-n auto -x", "-x"),
        ("-nauto --dist worksteal", "--dist worksteal"),
        ("--numprocesses=4 -q", "-q"),
        ("-n=auto -x", "-x"),
        ("-n=8 -q", "-q"),
        ("--numprocesses 4 -k 'a b'", "-k 'a b'"),
        ("-x -p no:cacheprovider", "-x -p no:cacheprovider"),
    ],
)
def test_serial_options_drops_only_the_worker_count(given: str, kept: str) -> None:
    """A lane is one process, so a pool of workers in `PYTEST_ADDOPTS` is removed."""
    assert bounded_suite.serial_options(given) == kept


def test_a_worker_pool_in_the_callers_options_never_reaches_a_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`PYTEST_ADDOPTS="-n auto"` would start a pool in each lane."""
    monkeypatch.setenv("PYTEST_ADDOPTS", "-n auto -x")
    check = "import os\n\n\ndef test_options():\n"
    check += "    assert os.environ['PYTEST_ADDOPTS'] == '-x'\n"
    assert _run(tmp_path, {"test_a.py": check}) == 0


def test_the_guard_kills_the_tree_of_a_lane_past_its_share_and_only_that_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lane 10 and its child hold 300 MB, over 250; lane 20 holds 100 MB."""
    monkeypatch.setattr(bounded_suite, "INTERVAL", 0.01)
    killed: list[int] = []
    monkeypatch.setattr(bounded_suite.os, "kill", lambda pid, sig: killed.append(pid))
    table = "10 1 102400\n11 10 204800\n20 1 102400\n"
    over: set[int] = set()
    stop = threading.Event()
    reads: list[int] = []

    def read_once() -> str:
        """The table, ending the guard on its second read."""
        reads.append(1)
        if len(reads) == 2:
            stop.set()
        return table

    bounded_suite.guard(250, lambda: [10, 20], over, stop, read_once)
    assert over == {10} and sorted(set(killed)) == [10, 11]


def test_the_gate_share_holds_the_measured_worker_and_temporal_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """test_worker_queue_idle.py's tree as measured on 2026-11-14 (1159 MB) is kept."""
    monkeypatch.setattr(bounded_suite, "INTERVAL", 0.01)
    killed: list[int] = []
    monkeypatch.setattr(bounded_suite.os, "kill", lambda pid, sig: killed.append(pid))
    sizes = (482, 367, 214, 45, 32, 19)
    assert sum(sizes) == 1159
    table = f"10 1 {sizes[0] * 1024}\n" + "".join(
        f"{11 + i} 10 {mb * 1024}\n" for i, mb in enumerate(sizes[1:])
    )
    over: set[int] = set()
    stop = threading.Event()

    def read_once() -> str:
        """The table, ending the guard on its first read."""
        stop.set()
        return table

    share = bounded_suite.BUDGETS["gate"].memory_mb
    bounded_suite.guard(share, lambda: [10], over, stop, read_once)
    assert over == set() and killed == []


def test_the_guard_keeps_reading_after_the_table_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed read is logged once and the next still ends an over-share lane."""
    monkeypatch.setattr(bounded_suite, "INTERVAL", 0.01)
    monkeypatch.setattr(bounded_suite.os, "kill", lambda pid, sig: None)
    calls: list[int] = []
    over: set[int] = set()
    stop = threading.Event()

    def read() -> str:
        """Fail twice, then show a lane at 300 MB."""
        calls.append(1)
        if len(calls) < 3:
            raise OSError("ps stalled")
        stop.set()
        return "10 1 307200\n"

    bounded_suite.guard(250, lambda: [10], over, stop, read)
    assert len(calls) == 3 and over == {10}


@pytest.mark.parametrize(
    "platform",
    [
        pytest.param(
            "linux",
            marks=pytest.mark.skipif(sys.platform != "linux", reason="reads /proc"),
        ),
        "darwin",
    ],
)
def test_the_table_is_still_read_when_a_test_patches_subprocess(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """The guard shares the process with tests that replace `subprocess.run`."""
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("patched"))
    monkeypatch.setattr(bounded_suite.sys, "platform", platform)
    assert str(os.getpid()) in bounded_suite.process_table()


def test_a_process_name_that_is_not_utf8_cannot_crash_the_scan(tmp_path: Path) -> None:
    """A truncated multibyte `comm` in any process is read with replacement."""
    entry = tmp_path / "123"
    entry.mkdir()
    (entry / "stat").write_bytes(b"123 (caf\xc3) S 1 0 0\n")
    (entry / "statm").write_bytes(b"10 20 5\n")
    (tmp_path / "self").mkdir()
    page_kb = os.sysconf("SC_PAGE_SIZE") // 1024
    assert bounded_suite.proc_rows(str(tmp_path)) == f"123 1 {20 * page_kb}"


def test_a_tree_is_the_process_and_its_descendants() -> None:
    """Siblings and unrelated processes do not count."""
    table = "10 1 100\n11 10 200\n12 11 300\n13 1 400\n"
    assert bounded_suite.tree_pids(table, 10) == {10: 100, 11: 200, 12: 300}


def test_a_lane_past_its_share_mid_test_ends_the_run_as_over_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single test that grows past the share is stopped while it runs."""
    monkeypatch.setenv(bounded_suite.SHARE, "150")
    monkeypatch.setattr(bounded_suite, "INTERVAL", 0.2)
    hog = "import time\n\n\ndef test_hog():\n    x = bytearray(300 * 1024 * 1024)\n"
    hog += "    time.sleep(30)\n    assert x\n"
    started = time.monotonic()
    assert _run(tmp_path, {"test_a.py": hog}) == bounded_suite.OVER_BUDGET
    assert time.monotonic() - started < 25


def test_a_suite_that_never_needed_a_database_runs_on_a_lane_without_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lane's worker identity must not make the root conftest connect to Postgres:
    `make test-okf` ran with none before the runner."""
    monkeypatch.setenv(
        "GE_API_TEST_DATABASE_URL", "postgresql+asyncpg://nobody@127.0.0.1:1/none"
    )
    done = subprocess.run(
        [sys.executable, "scripts/lanes/bounded_suite.py", "gate"]
        + ["packages/ge-okf/tests/test_models.py"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert done.returncode == 0, done.stdout[-2000:]


def test_ending_a_lane_takes_its_children_and_leaves_the_reaping_to_the_runner() -> (
    None
):
    """A child a test started must not outlive the run, and `os.wait` must still see
    the lane: `Popen.terminate` would reap it first."""
    lane = subprocess.Popen(
        ["sh", "-c", "sleep 60 & echo $!; wait"],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert lane.stdout is not None
    child = int(lane.stdout.readline())
    bounded_suite.end_lanes([lane.pid])
    pid, _ = os.wait()
    assert pid == lane.pid and lane.returncode is None
    assert _ends(child), "the lane's child is still running"


def _ends(pid: int, seconds: float = 5) -> bool:
    """Whether process *pid* is gone within *seconds*."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def _recorded(record: Path, seconds: float = 60) -> list[int]:
    """The process ids a test wrote to *record*, once it has."""
    deadline = time.monotonic() + seconds
    while not record.exists():
        assert time.monotonic() < deadline, f"no {record.name} recorded"
        time.sleep(0.05)
    return [int(pid) for pid in record.read_text().split()]


def _starts_a_child(
    record: Path, before: str = "", then: str = "    time.sleep(60)\n"
) -> str:
    """A test that runs *before*, starts a long child, writes `lane child` ids to
    *record*, then runs *then*."""
    return (
        "import os, pathlib, signal, subprocess, time\n\n\ndef test_child():\n"
        + before
        + "    child = subprocess.Popen(['sleep', '60'])\n"
        f"    part = pathlib.Path({str(record)!r} + '.part')\n"
        "    part.write_text(f'{os.getpid()} {child.pid}')\n"
        f"    part.rename({str(record)!r})\n" + then
    )


#: Runs `HUP RUN_DIR TEST_FILE` on one lane as a process a terminal started: SIGINT
#: and SIGTERM at their defaults, SIGHUP at `signal.HUP`, whatever this run inherited.
STOPPABLE = (
    "import signal, sys\n"
    "from scripts.lanes import bounded_suite\n"
    "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
    "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
    "signal.signal(signal.SIGHUP, getattr(signal, sys.argv[1]))\n"
    "budget = bounded_suite.Budget('t', 1, 512, 1)\n"
    "sys.exit(bounded_suite.run([sys.argv[3:]], budget, [], cwd=sys.argv[2]))\n"
)


def _stoppable(
    tmp_path: Path, hup: str = "SIG_DFL"
) -> tuple[subprocess.Popen[bytes], int, int]:
    """A runner with SIGHUP at *hup* whose one test started a child, and the lane's
    and the child's ids once the test recorded them."""
    record = tmp_path / "pids"
    _write(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "test_a.py": _starts_a_child(record),
        },
    )
    runner = subprocess.Popen(
        [
            sys.executable,
            "-c",
            STOPPABLE,
            hup,
            str(tmp_path),
            str(tmp_path / "test_a.py"),
        ],
        cwd=REPO,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        lane, child = _recorded(record)
    except BaseException:
        runner.kill()
        runner.wait()
        raise
    return runner, lane, child


@pytest.mark.parametrize("stop", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_a_stopped_run_ends_its_lanes_and_what_their_tests_started(
    tmp_path: Path, stop: str
) -> None:
    """Interrupting or stopping the runner alone must not leave a lane, or a child a
    test started, running on after it."""
    runner, lane, child = _stoppable(tmp_path)
    try:
        runner.send_signal(getattr(signal, stop))
        assert runner.wait(timeout=30) != 0
        assert _ends(lane), "the lane is still running"
        assert _ends(child), "the child its test started is still running"
    finally:
        runner.kill()
        runner.wait()


def test_a_run_whose_caller_ignores_hangups_keeps_going_through_one(
    tmp_path: Path,
) -> None:
    """A run started under `nohup` survives SIGHUP, and still ends its lanes when a
    signal it does not ignore stops it."""
    runner, lane, child = _stoppable(tmp_path, hup="SIG_IGN")
    try:
        runner.send_signal(signal.SIGHUP)
        with pytest.raises(subprocess.TimeoutExpired):
            runner.wait(timeout=2)
        assert not _ends(lane, seconds=0.1), "the hangup ended the lane"
        runner.send_signal(signal.SIGTERM)
        assert runner.wait(timeout=30) != 0
        assert _ends(child), "the child its test started is still running"
    finally:
        runner.kill()
        runner.wait()


#: Runs `PID_FILE RUN_DIR TEST_FILE` on one lane, sending itself SIGTERM just after
#: the lane's process exists and before `run` can record it, then writing its id.
STOPPED_AT_START = (
    "import os, signal, subprocess, sys\n"
    "from scripts.lanes import bounded_suite\n"
    "start = subprocess.Popen\n"
    "def started(*args, **kwargs):\n"
    "    lane = start(*args, **kwargs)\n"
    "    open(sys.argv[1], 'w').write(str(lane.pid))\n"
    "    os.kill(os.getpid(), signal.SIGTERM)\n"
    "    return lane\n"
    "subprocess.Popen = started\n"
    "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
    "budget = bounded_suite.Budget('t', 1, 512, 1)\n"
    "sys.exit(bounded_suite.run([sys.argv[3:]], budget, [], cwd=sys.argv[2]))\n"
)


def test_a_stop_while_a_lane_starts_still_ends_that_lane(tmp_path: Path) -> None:
    """A stop that lands once a lane's process exists, but before the runner records
    it, waits until it is recorded, so the cleanup ends that lane too."""
    _write(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "test_a.py": _starts_a_child(tmp_path / "pids"),
        },
    )
    record = tmp_path / "lane"
    runner = subprocess.run(
        [sys.executable, "-c", STOPPED_AT_START, str(record), str(tmp_path)]
        + [str(tmp_path / "test_a.py")],
        cwd=REPO,
        capture_output=True,
        timeout=60,
    )
    assert runner.returncode == 128 + signal.SIGTERM, runner.stderr[-2000:]
    (lane,) = _recorded(record)
    assert _ends(lane), "the lane started as the stop landed is still running"


def test_a_fatal_chunk_ends_every_lane_s_children_and_its_own(tmp_path: Path) -> None:
    """When one chunk is killed, the run stops at once, and neither the other lane's
    test children nor the ones the killed chunk left behind keep running."""
    first, second = tmp_path / "first", tmp_path / "second"
    wait = "    for _ in range(1200):\n"
    wait += f"        if pathlib.Path({str(first)!r}).exists():\n            break\n"
    wait += "        time.sleep(0.05)\n"
    kill = "    os.kill(os.getpid(), signal.SIGKILL)\n"
    files = {
        "test_a.py": _starts_a_child(first),
        "test_b.py": _starts_a_child(second, before=wait, then=kill),
    }
    started = time.monotonic()
    assert _run(tmp_path, files, lanes=2) == 128 + 9
    assert time.monotonic() - started < 45
    (lane, first_child), (_, second_child) = _recorded(first), _recorded(second)
    assert _ends(lane), "the other lane is still running"
    assert _ends(first_child), "the other lane's test child is still running"
    assert _ends(second_child), "the killed chunk's test child is still running"


def test_a_reused_process_id_does_not_inherit_an_earlier_over_budget_mark() -> None:
    """Once a killed lane is reaped, a later process with its id exits as it did."""
    over = {4242}
    assert bounded_suite.exit_code(4242, 9, over) == bounded_suite.OVER_BUDGET
    assert over == set()
    assert bounded_suite.exit_code(4242, 0, over) == 0


def _run(
    tmp_path: Path,
    files: dict[str, str],
    lanes: int = 1,
    workers: list[int] | None = None,
) -> int:
    """Run *files* as tests through the bounded runner, a file to each chunk."""
    _write(tmp_path, {"pyproject.toml": "[tool.pytest.ini_options]\n", **files})
    planned = bounded_suite.chunks(sorted(str(tmp_path / name) for name in files), 1)
    budget = bounded_suite.Budget("t", lanes, 512, 1)
    return bounded_suite.run(planned, budget, [], cwd=tmp_path, workers=workers)


def test_lanes_run_on_their_own_worker_databases(tmp_path: Path) -> None:
    """Each lane takes an xdist worker identity, and with it the fresh database
    `ge_api.testing.worker_database_url` derives for that worker."""
    record = (
        "import os, pathlib\n\n\ndef test_lane():\n"
        f"    pathlib.Path({str(tmp_path)!r}, os.environ['PYTEST_XDIST_WORKER'])"
        ".write_text('')\n"
    )
    files = {f"test_{n}.py": record for n in range(4)}
    assert _run(tmp_path, files, lanes=2) == 0
    assert {"gw0", "gw1"} <= {path.name for path in tmp_path.iterdir()}


def test_a_failing_test_fails_the_run_after_every_chunk_ran(tmp_path: Path) -> None:
    """Failures are results: the run goes on and reports them all."""
    ran = f"import pathlib\npathlib.Path({str(tmp_path)!r}, __name__).write_text('')\n"
    files = {
        "test_a.py": ran + "def test_a():\n    assert False\n",
        "test_b.py": ran + "def test_b():\n    pass\n",
    }
    assert _run(tmp_path, files) == 1
    assert (tmp_path / "test_b").exists()


def test_a_killed_chunk_stops_the_run_loudly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The memory cap kills a process; nothing runs after it and the run fails."""
    files = {
        "test_a.py": "import os, signal\n\n\ndef test_a():\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n",
        "test_b.py": f"import pathlib\npathlib.Path({str(tmp_path)!r}, 'b')"
        ".write_text('')\n",
    }
    assert _run(tmp_path, files) == 128 + 9
    assert not (tmp_path / "b").exists()
    assert "killed by signal 9" in capsys.readouterr().err


def test_a_process_over_its_share_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a cap, `rss_budget` ends a lane whose peak passes its share."""
    monkeypatch.setenv(bounded_suite.SHARE, "1")
    files = {"test_a.py": "def test_a():\n    pass\n"}
    assert _run(tmp_path, files) == bounded_suite.OVER_BUDGET


def test_a_slot_index_is_the_worker_identity(tmp_path: Path) -> None:
    """The lane's database follows the slot it holds, not its place in the run."""
    record = (
        "import os, pathlib\n\n\ndef test_lane():\n"
        f"    pathlib.Path({str(tmp_path)!r}, os.environ['PYTEST_XDIST_WORKER'])"
        ".write_text('')\n"
    )
    files = {f"test_{n}.py": record for n in range(2)}
    assert _run(tmp_path, files, lanes=2, workers=[4, 7]) == 0
    assert {"gw4", "gw7"} <= {path.name for path in tmp_path.iterdir()}


def test_a_chunk_over_its_share_runs_again_a_file_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two files that each fit a lane's share but not together still run, rather than
    ending a run that one larger chunk outgrew."""
    monkeypatch.setenv(bounded_suite.SHARE, "400")
    hold = "HELD = b'x' * (250 * 1024 * 1024)\n\n\ndef test_held():\n    assert HELD\n"
    _write(tmp_path, {"pyproject.toml": "[tool.pytest.ini_options]\n"})
    _write(tmp_path, {"test_a.py": hold, "test_b.py": hold})
    planned = [[str(tmp_path / "test_a.py"), str(tmp_path / "test_b.py")]]
    budget = bounded_suite.Budget("t", 1, 512, 1)
    assert bounded_suite.run(planned, budget, [], cwd=tmp_path) == 0


def test_a_run_that_collects_nothing_says_so_as_pytest_does(tmp_path: Path) -> None:
    """A chunk whose tests markers deselect is fine; a run where none collected one
    exits 5, as the single session it replaces did."""
    files = {"test_a.py": "import pytest\n\n\n@pytest.mark.skip\ndef test_a(): pass\n"}
    empty = {"test_a.py": "X = 1\n", "test_b.py": "Y = 1\n"}
    assert _run(tmp_path / "some", {**files, "test_b.py": "Y = 1\n"}) == 0
    assert _run(tmp_path / "none", empty) == 5


def _skips(*reasons: str) -> str:
    """A test file whose tests each skip, one for every one of *reasons*."""
    tests = "".join(
        f"\n\ndef test_{n}():\n    pytest.skip({reason!r})\n"
        for n, reason in enumerate(reasons)
    )
    return "import pytest\n" + tests


def test_a_skipped_test_is_named_with_its_file_and_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A skip exits 0 as a pass does, so the run ends by naming each skipped file."""
    reason = "`temporal` is not on PATH"
    files = {
        "test_tool.py": _skips(reason, reason),
        "test_ok.py": "def test_ok():\n    pass\n",
    }
    assert _run(tmp_path, files) == 0
    out = capsys.readouterr().out.rstrip()
    assert out.endswith(
        "bounded-suite: 2 skipped (not run), by file:\n"
        f"bounded-suite: skipped 2 in test_tool.py: {reason}"
    )


def test_a_skip_raised_in_a_helper_is_named_under_the_selected_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pytest's own summary names the helper that called `pytest.skip`; the gate's
    record names the file the push selected."""
    helper = "import pytest\n\n\ndef need(tool):\n    pytest.skip(f'{tool} missing')\n"
    test = "import tools\n\n\ndef test_uses():\n    tools.need('node')\n"
    _write(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "tools.py": helper,
            "test_uses.py": test,
        },
    )
    budget = bounded_suite.Budget("t", 1, 512, 1)
    planned = [[str(tmp_path / "test_uses.py")]]
    assert bounded_suite.run(planned, budget, [], cwd=tmp_path) == 0
    assert "bounded-suite: skipped 1 in test_uses.py: node missing" in (
        capsys.readouterr().out
    )


def test_a_module_that_skips_at_import_is_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file skipped whole, as `importorskip` does, is counted like a skipped test."""
    gone = "import pytest\n\npytest.importorskip('no_such_module_for_the_gate')\n"
    files = {"test_gone.py": gone, "test_ok.py": "def test_ok():\n    pass\n"}
    assert _run(tmp_path, files) == 0
    assert "bounded-suite: skipped 1 in test_gone.py: " in capsys.readouterr().out


def test_every_lane_names_the_skips_it_saw(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two lanes each skip one file; the recap lists both, in file order."""
    files = {
        "test_a.py": _skips("node is missing"),
        "test_b.py": _skips("mise is missing"),
    }
    assert _run(tmp_path, files, lanes=2) == 0
    out = capsys.readouterr().out.rstrip()
    assert out.endswith(
        "bounded-suite: 2 skipped (not run), by file:\n"
        "bounded-suite: skipped 1 in test_a.py: node is missing\n"
        "bounded-suite: skipped 1 in test_b.py: mise is missing"
    )


def test_a_skip_whose_report_is_not_the_usual_tuple_is_still_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A hook may leave a skipped report's text as a plain string; naming it must not
    turn the run into an internal error."""
    hook = (
        "import pytest\n\n\n@pytest.hookimpl(hookwrapper=True)\n"
        "def pytest_runtest_makereport(item, call):\n"
        "    report = (yield).get_result()\n"
        "    if report.skipped:\n        report.longrepr = 'plain reason'\n"
    )
    _write(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "conftest.py": hook,
            "test_tool.py": _skips("ignored"),
        },
    )
    budget = bounded_suite.Budget("t", 1, 512, 1)
    planned = [[str(tmp_path / "test_tool.py")]]
    assert bounded_suite.run(planned, budget, [], cwd=tmp_path) == 0
    assert "bounded-suite: skipped 1 in test_tool.py: plain reason" in (
        capsys.readouterr().out
    )


def test_a_test_printing_a_skip_line_is_not_counted_as_a_skip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failing test's output reaches the log, as a nested run's record does; only the
    skips the lane's own plugin reports count."""
    noisy = (
        "def test_noisy():\n"
        "    print('bounded-suite: skipped 9 in ghost.py: not skipped')\n"
        "    print('bounded-suite: skipped-x')\n"
        "    assert False\n"
    )
    assert _run(tmp_path, {"test_noisy.py": noisy}) == 1
    out = capsys.readouterr().out
    assert "in ghost.py: not skipped" in out
    assert "skipped (not run)" not in out


def test_a_run_with_nothing_skipped_prints_no_skip_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An expected failure is not a skip, and a clean run adds nothing to its record."""
    xfail = "import pytest\n\n\n@pytest.mark.xfail\ndef test_x():\n    assert False\n"
    files = {"test_x.py": xfail, "test_ok.py": "def test_ok():\n    pass\n"}
    assert _run(tmp_path, files) == 0
    assert "skipped" not in capsys.readouterr().out


def test_a_child_process_counts_against_its_lanes_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where no cap holds the lane's whole process tree, a child a test starts and
    waits for counts too, so a child-heavy test cannot pass its share unseen."""
    monkeypatch.setenv(bounded_suite.SHARE, "250")
    child = "import subprocess, sys\n\n\ndef test_child():\n    subprocess.run(\n"
    child += "        [sys.executable, '-c', 'x = b\"x\" * (300 * 1024 * 1024)'],\n"
    child += "        check=True,\n    )\n"
    assert _run(tmp_path, {"test_a.py": child}) == bounded_suite.OVER_BUDGET


# A launcher that has peaked at 300 MB before it starts a lane, as the gate's own pytest
# process has after its first files.
PEAKED_LAUNCHER = """\
import sys
from pathlib import Path

from scripts.lanes import bounded_suite

held = bytearray(300 * 1024 * 1024)
held[::4096] = b"x" * len(held[::4096])
del held
root = Path(sys.argv[1])
budget = bounded_suite.Budget("t", 1, 512, 1)
sys.exit(bounded_suite.run([[str(root / "test_a.py")]], budget, [], cwd=root))
"""


@pytest.mark.skipif(
    not Path("/proc/self/status").exists(),
    reason="the lane's own peak comes from /proc",
)
def test_a_lane_does_not_inherit_the_peak_of_the_process_that_launched_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lane's peak is its own, however much memory its launcher once used."""
    monkeypatch.setenv(bounded_suite.SHARE, "200")
    _write(tmp_path, {"pyproject.toml": "[tool.pytest.ini_options]\n"})
    _write(tmp_path, {"test_a.py": "def test_a():\n    pass\n"})
    done = subprocess.run(
        [sys.executable, "-c", PEAKED_LAUNCHER, str(tmp_path)],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_peak_without_proc_is_the_rusage_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where /proc is missing, as on macOS, a process's own peak is its `ru_maxrss`."""
    monkeypatch.syspath_prepend(str(REPO / "scripts" / "lanes" / "lane_plugin"))
    # By package, as `bounded_suite` is: a lane preloads `-p rss_budget` from its
    # runner's checkout, which under an absolute core.hooksPath is the root.
    from scripts.lanes.lane_plugin import rss_budget

    def no_proc(_: str) -> SimpleNamespace:
        """Stand in for `Path` where nothing answers under /proc."""
        raise FileNotFoundError

    monkeypatch.setattr(rss_budget, "Path", no_proc)
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak = rss_budget.own_peak()
    assert before <= peak <= resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def test_a_lane_imports_none_of_its_runners_modules(tmp_path: Path) -> None:
    """The memory plugin a lane preloads brings no module of the checkout its runner
    came from, so the tested tree's own `scripts.suite_lock` is the one it imports."""
    scripts = (REPO / "scripts").resolve()
    plugin = scripts / "lanes" / "lane_plugin"
    lane = f"""\
import sys
from pathlib import Path

SCRIPTS = Path({str(scripts)!r})
PLUGIN = Path({str(plugin)!r})


def test_lane():
    \"\"\"Fail on a runner module or folder in this lane but the plugin's.\"\"\"
    loaded = {{
        name
        for name, module in sys.modules.items()
        if (file := getattr(module, "__file__", None))
        and Path(file).resolve().is_relative_to(SCRIPTS)
        and not Path(file).resolve().is_relative_to(PLUGIN)
    }}
    assert not loaded
    paths = {{Path(entry).resolve() for entry in sys.path if entry}}
    assert not {{p for p in paths if p.is_relative_to(SCRIPTS) and p != PLUGIN}}
"""
    assert _run(tmp_path, {"test_lane.py": lane}) == 0


def test_a_finished_child_does_not_count_its_lanes_peak_a_second_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child starts with its launcher's peak, so the lane's peak is the larger of
    the two, not their sum."""
    monkeypatch.setenv(bounded_suite.SHARE, "250")
    lane = """\
import subprocess
import sys

HELD = b"x" * (100 * 1024 * 1024)


def test_lane():
    subprocess.run([sys.executable, "-c", "pass"], check=True)
    assert HELD
"""
    assert _run(tmp_path, {"test_a.py": lane}) == 0


def test_a_caller_s_environment_is_the_whole_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run drops `VIRTUAL_ENV` so its tree's venv is the one in use, so a key
    the caller left out must not come back from this process's own environment."""
    monkeypatch.setenv("GE_LEFT_OUT", "1")
    check = "import os\n\n\ndef test_left_out():\n"
    check += "    assert 'GE_LEFT_OUT' not in os.environ\n"
    _write(
        tmp_path, {"pyproject.toml": "[tool.pytest.ini_options]\n", "test_a.py": check}
    )
    environment = {k: v for k, v in os.environ.items() if k != "GE_LEFT_OUT"}
    planned = [[str(tmp_path / "test_a.py")]]
    budget = bounded_suite.Budget("t", 1, 512, 1)
    assert (
        bounded_suite.run(planned, budget, [], cwd=tmp_path, environment=environment)
        == 0
    )


def test_each_ended_chunk_reports_its_files_and_code_to_the_callback(
    tmp_path: Path,
) -> None:
    """The recorder saves a passed chunk from this call, so it must see every end."""
    ok, bad = (str(tmp_path / name) for name in ("test_ok.py", "test_bad.py"))
    _write(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "test_ok.py": "def test_ok():\n    assert True\n",
            "test_bad.py": "def test_bad():\n    assert False\n",
        },
    )
    ended: dict[tuple[str, ...], int] = {}

    def record(chunk: list[str], code: int) -> None:
        """Note the code a chunk of files ended with."""
        ended[tuple(chunk)] = code

    budget = bounded_suite.Budget("t", 1, 512, 1)
    planned = bounded_suite.chunks([ok, bad], 1)
    result = bounded_suite.run(planned, budget, [], cwd=tmp_path, on_chunk_exit=record)
    assert (result, ended) == (1, {(ok,): 0, (bad,): 1})
