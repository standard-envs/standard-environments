"""Bounded runs: small chunks on a few lanes, inside one memory and CPU cap."""

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from scripts import suite_lock
from scripts.lanes import bounded_suite

REPO = Path(__file__).resolve().parents[2]

GATE = bounded_suite.BUDGETS["gate"]


@pytest.mark.parametrize(
    ("name", "limit", "lanes"),
    [
        ("gate", None, 4),
        ("gate", "1", 1),
        ("gate", "2", 2),
        ("gate", "99", 4),
        ("recording", None, 2),
        ("recording", "1", 1),
        ("recording", "2", 2),
        ("recording", "99", 2),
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
        planned: list[list[str]], budget: bounded_suite.Budget, args: list[str]
    ) -> int:
        """Check the lane cap reaches execution without losing targets or limits."""
        assert planned == [["test_one.py"]] and args == []
        assert entered == [budget]
        assert budget.lanes == lanes
        assert budget.memory_mb == 1024 * lanes and budget.cpus == lanes
        return 0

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
    """Linux holds the whole run to the budget; only a recording yields its cores."""
    monkeypatch.setattr(bounded_suite, "capped", lambda: True)
    monkeypatch.setattr(bounded_suite.platform, "system", lambda: "Linux")
    scope = [
        *("systemd-run", "--user", "--scope", "--quiet", "--collect"),
        *("-p", "MemoryMax=2048M", "-p", "MemorySwapMax=0", "-p", "CPUQuota=200%"),
        "--",
    ]
    recording = bounded_suite.wrapper(bounded_suite.BUDGETS["recording"])
    assert recording[: len(scope)] == scope
    assert recording[len(scope) : len(scope) + 3] == ["nice", "-n", "19"]
    gate = bounded_suite.wrapper(GATE)
    assert "MemoryMax=4096M" in gate and "CPUQuota=400%" in gate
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


def test_macos_bounds_a_recording_by_lanes_priority_and_shares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no cgroup, two lanes at background priority each get half the budget."""
    monkeypatch.setattr(bounded_suite, "capped", lambda: False)
    monkeypatch.setattr(bounded_suite.platform, "system", lambda: "Darwin")
    budget = bounded_suite.BUDGETS["recording"]
    assert bounded_suite.wrapper(budget) == ["nice", "-n", "19", "taskpolicy", "-b"]
    started: list[list[str]] = []
    monkeypatch.setattr(bounded_suite.os, "execvp", lambda f, a: started.append(a))
    for name in (bounded_suite.INSIDE, bounded_suite.SHARE, *bounded_suite.POOLS):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    bounded_suite.enter(budget)
    assert os.environ[bounded_suite.SHARE] == "1024"
    assert started[0][:6] == ["nice", "-n", "19", "taskpolicy", "-b", sys.executable]
    bounded_suite.enter(budget)
    assert len(started) == 1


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
    "budget = bounded_suite.Budget('t', 1, 512, 1, background=False)\n"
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
    "budget = bounded_suite.Budget('t', 1, 512, 1, background=False)\n"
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
    lock: bounded_suite.Lock | None = None,
) -> int:
    """Run *files* as tests through the bounded runner, a file to each chunk."""
    _write(tmp_path, {"pyproject.toml": "[tool.pytest.ini_options]\n", **files})
    planned = bounded_suite.chunks(sorted(str(tmp_path / name) for name in files), 1)
    budget = bounded_suite.Budget("t", lanes, 512, 1, background=False)
    return bounded_suite.run(planned, budget, [], cwd=tmp_path, lock=lock)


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


class _Queue:
    """A lock one run starts waiting for once the first chunk has run, recording
    when it was handed over."""

    def __init__(self, tmp_path: Path) -> None:
        """Nothing handed over yet."""
        self.handed: list[set[str]] = []
        self.tmp_path = tmp_path

    def queued(self) -> bool:
        """Wanted from the first chunk's end until it has been handed over once."""
        return not self.handed and (self.tmp_path / "ran_0").exists()

    def step_aside(self) -> None:
        """Note which chunks had finished when the lock changed hands."""
        self.handed.append({path.name for path in self.tmp_path.glob("ran_*")})


def test_a_waiting_run_gets_the_lock_between_chunks(tmp_path: Path) -> None:
    """A recording hands the suite lock to a queued gate before its next chunk."""
    ran = "import pathlib\npathlib.Path({!r}, 'ran_{}').write_text('')\n"
    ran += "\n\ndef test_ran():\n    pass\n"
    files = {f"test_{n}.py": ran.format(str(tmp_path), n) for n in range(2)}
    lock = _Queue(tmp_path)
    assert _run(tmp_path, files, lock=lock) == 0
    assert lock.handed == [{"ran_0"}]
    assert {path.name for path in tmp_path.glob("ran_*")} == {"ran_0", "ran_1"}


def test_each_admitted_turn_runs_a_chunk_before_honoring_another_waiter(
    tmp_path: Path,
) -> None:
    """A previous holder immediately requeues, so every new turn must make progress."""
    handed: list[set[str]] = []

    class Requeued:
        """Keep the previous holder queued during every admitted turn."""

        def queued(self) -> bool:
            """The previous holder wants the lock back immediately."""
            return True

        def step_aside(self) -> None:
            """Reject a handoff that did not complete new chunk work this turn."""
            finished = {path.name for path in tmp_path.glob("ran_*")}
            assert len(finished) == len(handed) + 1
            handed.append(finished)

    ran = "import pathlib\npathlib.Path({!r}, 'ran_{}').write_text('')\n"
    ran += "\n\ndef test_ran():\n    pass\n"
    files = {f"test_{n}.py": ran.format(str(tmp_path), n) for n in range(3)}
    assert _run(tmp_path, files, lock=Requeued()) == 0
    assert handed == [{"ran_0"}, {"ran_0", "ran_1"}]
    assert {path.name for path in tmp_path.glob("ran_*")} == {"ran_0", "ran_1", "ran_2"}


def test_the_suite_lock_holder_sees_a_queued_run_and_lets_it_go_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run waiting on the lock holds the turn lock; stepping aside lets it run,
    then takes the lock back once it ends."""
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(tmp_path / "locks"))
    marker = tmp_path / "gate-ran"
    holder = suite_lock.SuiteLock()
    holder.acquire()
    script = REPO / "scripts/suite_lock.py"
    code = f"import pathlib; pathlib.Path({str(marker)!r}).write_text('')"
    waiter = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import runpy, sys, suite_lock as s; "
            f"s.LOCK_DIRECTORY = {str(tmp_path / 'locks')!r}; "
            f"sys.argv = ['suite_lock.py', '--', {sys.executable!r}, '-c', {code!r}]; "
            "raise SystemExit(s.main())",
        ],
        cwd=script.parent,
        env=os.environ | {"PYTHONPATH": str(script.parent)},
    )
    try:
        deadline = time.monotonic() + 30
        while not holder.queued():
            assert time.monotonic() < deadline, "the waiting run never queued"
            time.sleep(0.05)
        assert not marker.exists()
        holder.step_aside()
        assert marker.exists()
        assert waiter.wait(timeout=30) == 0
        assert not holder.queued()
    finally:
        waiter.kill()
        holder.close()


def test_a_chunk_over_its_share_runs_again_a_file_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two files that each fit a lane's share but not together still run, rather than
    ending a recording that one larger chunk outgrew."""
    monkeypatch.setenv(bounded_suite.SHARE, "400")
    hold = "HELD = b'x' * (250 * 1024 * 1024)\n\n\ndef test_held():\n    assert HELD\n"
    _write(tmp_path, {"pyproject.toml": "[tool.pytest.ini_options]\n"})
    _write(tmp_path, {"test_a.py": hold, "test_b.py": hold})
    planned = [[str(tmp_path / "test_a.py"), str(tmp_path / "test_b.py")]]
    budget = bounded_suite.Budget("t", 1, 512, 1, background=False)
    assert bounded_suite.run(planned, budget, [], cwd=tmp_path) == 0


def test_a_run_that_collects_nothing_says_so_as_pytest_does(tmp_path: Path) -> None:
    """A chunk whose tests markers deselect is fine; a run where none collected one
    exits 5, as the single session it replaces did."""
    files = {"test_a.py": "import pytest\n\n\n@pytest.mark.skip\ndef test_a(): pass\n"}
    empty = {"test_a.py": "X = 1\n", "test_b.py": "Y = 1\n"}
    assert _run(tmp_path / "some", {**files, "test_b.py": "Y = 1\n"}) == 0
    assert _run(tmp_path / "none", empty) == 5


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


def test_a_caller_s_environment_is_the_whole_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recording drops `VIRTUAL_ENV` so its tree's venv is the one in use, so a key
    the caller left out must not come back from this process's own environment."""
    monkeypatch.setenv("GE_LEFT_OUT", "1")
    check = "import os\n\n\ndef test_left_out():\n"
    check += "    assert 'GE_LEFT_OUT' not in os.environ\n"
    _write(
        tmp_path, {"pyproject.toml": "[tool.pytest.ini_options]\n", "test_a.py": check}
    )
    environment = {k: v for k, v in os.environ.items() if k != "GE_LEFT_OUT"}
    planned = [[str(tmp_path / "test_a.py")]]
    budget = bounded_suite.Budget("t", 1, 512, 1, background=False)
    assert (
        bounded_suite.run(planned, budget, [], cwd=tmp_path, environment=environment)
        == 0
    )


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

suite_lock._open = opened
suite_lock.fcntl.flock = flock
bounded_suite.enter = enter
bounded_suite.chunks = lambda targets: [[target] for target in targets]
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
            assert waiter.wait(timeout=30) == status, waiter.stderr.read().decode()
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
        assert holder.wait(timeout=30) == 0, holder.stderr.read().decode()
    finally:
        for descriptor in releases.values():
            os.write(descriptor, b"x")
            os.close(descriptor)
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=30)
            if process.stderr is not None:
                process.stderr.close()
        parent.close()
        child.close()
