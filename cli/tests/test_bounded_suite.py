"""Bounded runs: small chunks on a few lanes, inside one memory and CPU cap."""

import contextlib
import os
import signal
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


def test_each_lane_runs_in_a_scope_of_its_own_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Linux each lane, and everything it starts, is held to its share of the
    budget in a scope of its own, which `supervise` reads back on its exit."""
    monkeypatch.setattr(bounded_suite, "capped", lambda: True)
    record = Path("logs", "ge-lane-1-2.scope")
    prefix = bounded_suite.lane_scope(GATE, record)
    assert prefix[:6] == [
        *("systemd-run", "--user", "--scope", "--quiet", "--collect"),
        "--unit=ge-lane-1-2.scope",
    ]
    limits = {"MemoryMax=1024M", "MemorySwapMax=0", "CPUQuota=100%"}
    assert limits | {"OOMPolicy=continue"} <= set(prefix)
    # The probe asks for every property a lane sets: one refused leaves runs uncapped.
    pairs = zip(prefix, prefix[1:], strict=False)
    named = {arg.split("=")[0] for flag, arg in pairs if flag == "-p"}
    assert named == {arg.split("=")[0] for arg in bounded_suite.PROBE_LIMITS[1::2]}
    assert prefix[-3:] == ["lane", str(record), "--"]
    monkeypatch.setattr(bounded_suite, "capped", lambda: False)
    assert bounded_suite.lane_scope(GATE, record) == []


def test_a_scope_s_events_are_read_from_the_process_s_own_cgroup(
    tmp_path: Path,
) -> None:
    """The folder is the one `/proc/self/cgroup` names, and its `memory.events` holds
    the limit's own OOM count apart from every OOM killer's kills."""
    (tmp_path / "cgroup").write_text("1:net_cls:/\n0::/app.slice/ge-lane-1-2.scope\n")
    scope = tmp_path / "fs/app.slice/ge-lane-1-2.scope"
    scope.mkdir(parents=True)
    (scope / "memory.events").write_text("low 0\nmax 87\noom 3\noom_kill 2\n")
    found = bounded_suite.own_cgroup((str(tmp_path / "cgroup"), str(tmp_path / "fs")))
    assert found == scope
    assert bounded_suite.memory_events(found) == {
        "low": 0,
        "max": 87,
        "oom": 3,
        "oom_kill": 2,
    }


@pytest.mark.parametrize(
    ("events", "code", "said"),
    [
        ({}, 3, ""),
        ({"oom": 1, "oom_kill": 1}, bounded_suite.OVER_BUDGET, "passed its share"),
        ({"oom": 0, "oom_kill": 1}, 3, "host ran out of memory"),
    ],
)
def test_a_supervised_lane_is_over_budget_only_when_its_own_limit_ran_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    events: dict[str, int],
    code: int,
    said: str,
) -> None:
    """A kill under the scope's own limit reads as over budget; one the host's OOM
    killer made below the share keeps pytest's own result and says so."""
    scope = tmp_path / "ge-lane-1-2.scope"
    monkeypatch.setattr(bounded_suite, "own_cgroup", lambda: scope)
    monkeypatch.setattr(bounded_suite, "memory_events", lambda scope: events)
    # This process is no lane's main process: its parent's death must not end it.
    monkeypatch.setattr(bounded_suite, "on_parent_death", lambda signum: None)
    monkeypatch.delenv(bounded_suite.RUNNER, raising=False)
    exits = [sys.executable, "-c", "raise SystemExit(3)"]
    record = tmp_path / scope.name
    handler = signal.getsignal(bounded_suite.ORPHANED)
    try:
        assert bounded_suite.supervise(record, exits) == code
    finally:
        signal.signal(bounded_suite.ORPHANED, handler)
    assert said in capsys.readouterr().err
    assert record.read_text() == str(scope)


def test_a_lane_whose_memory_events_cannot_be_read_keeps_pytest_s_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Without its scope's `memory.events` a lane still exits as pytest did, and says
    why it could not tell an OOM."""
    scope = tmp_path / "ge-lane-1-2.scope"
    scope.mkdir()
    monkeypatch.setattr(bounded_suite, "own_cgroup", lambda: scope)
    monkeypatch.setattr(bounded_suite, "on_parent_death", lambda signum: None)
    monkeypatch.delenv(bounded_suite.RUNNER, raising=False)
    exits = [sys.executable, "-c", "raise SystemExit(1)"]
    record = tmp_path / "records" / scope.name
    record.parent.mkdir()
    handler = signal.getsignal(bounded_suite.ORPHANED)
    try:
        assert bounded_suite.supervise(record, exits) == 1
    finally:
        signal.signal(bounded_suite.ORPHANED, handler)
    assert "could not read this lane's memory events" in capsys.readouterr().err
    assert [path.name for path in record.parent.iterdir()] == [scope.name]


def _scope(
    tmp_path: Path, unit: str, members: list[int], kill: bool, named: str = ""
) -> Path:
    """A stand-in for the scope folder *unit* and a record, named *named* or as the
    scope, that holds the folder."""
    scope = tmp_path / unit
    scope.mkdir()
    (scope / "cgroup.procs").write_text("".join(f"{pid}\n" for pid in members))
    if kill:
        (scope / "cgroup.kill").write_text("")
    record = tmp_path / "records" / (named or unit)
    record.parent.mkdir()
    record.write_text(f"{scope}\n")
    return record


def test_a_lane_s_scope_is_ended_through_cgroup_kill(tmp_path: Path) -> None:
    """Where the kernel has `cgroup.kill`, one write ends every member at once."""
    record = _scope(tmp_path, "ge-lane-1-2.scope", [], kill=True)
    bounded_suite.end_scope(record)
    assert (tmp_path / "ge-lane-1-2.scope/cgroup.kill").read_text() == "1"


def test_without_cgroup_kill_a_scope_s_members_are_killed_one_by_one(
    tmp_path: Path,
) -> None:
    """An older kernel's scope is ended by SIGKILL to each member it lists."""
    child = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        record = _scope(tmp_path, "ge-lane-1-2.scope", [child.pid], kill=False)
        bounded_suite.end_scope(record)
        assert child.wait(timeout=5) == -signal.SIGKILL
    finally:
        child.kill()
        child.wait()


def test_only_the_lane_s_own_scope_is_ever_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lane outside the scope its record names neither runs nor writes the record,
    and a record holding another cgroup, or none at all, ends nothing."""
    record = _scope(tmp_path, "run-p1.scope", [], kill=True, named="ge-lane-1-2.scope")
    bounded_suite.end_scope(record)
    assert (tmp_path / "run-p1.scope/cgroup.kill").read_text() == ""
    bounded_suite.end_scope(tmp_path / "records/ge-lane-1-3.scope")
    monkeypatch.setattr(bounded_suite, "own_cgroup", lambda: tmp_path / "run-p1.scope")
    ran = tmp_path / "ran"
    elsewhere = tmp_path / "records/ge-lane-1-4.scope"
    assert bounded_suite.supervise(elsewhere, ["touch", str(ran)]) == 2
    assert not elsewhere.exists() and not ran.exists()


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
    record: Path,
    before: str = "",
    then: str = "    time.sleep(60)\n",
    detached: bool = False,
) -> str:
    """A test that runs *before*, starts a long child (in a session of its own when
    *detached*), writes `lane child` ids to *record*, then runs *then*."""
    return (
        "import os, pathlib, signal, subprocess, time\n\n\ndef test_child():\n"
        + before
        + "    child = subprocess.Popen(\n"
        + f"        ['sleep', '60'], start_new_session={detached}\n    )\n"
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
    tmp_path: Path, hup: str = "SIG_DFL", detached: bool = False
) -> tuple[subprocess.Popen[bytes], int, int]:
    """A runner with SIGHUP at *hup* whose one test started a child (in a session of
    its own when *detached*), and the lane's and the child's ids once recorded."""
    record = tmp_path / "pids"
    _write(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "test_a.py": _starts_a_child(record, detached=detached),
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


@pytest.fixture
def capped_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip where no user scope holds a lane to its share, as on macOS."""
    if not bounded_suite.capped():
        pytest.skip("needs a Linux user scope that holds memory limits")
    monkeypatch.delenv(bounded_suite.SHARE, raising=False)


def _one_lane(tmp_path: Path, files: dict[str, str], share_mb: int) -> int:
    """Run *files* through the runner on one lane whose share is *share_mb*."""
    _write(tmp_path, {"pyproject.toml": "[tool.pytest.ini_options]\n", **files})
    planned = [[str(tmp_path / name)] for name in sorted(files)]
    budget = bounded_suite.Budget("t", 1, share_mb, 1, background=False)
    return bounded_suite.run(planned, budget, [], cwd=tmp_path)


@pytest.mark.usefixtures("capped_host")
def test_a_lane_past_its_share_is_stopped_by_its_own_scope(tmp_path: Path) -> None:
    """The kernel holds a lane to its share, and the lane reports that as over budget
    rather than as a crash."""
    hog = "def test_hog():\n    assert bytearray(400 * 1024 * 1024)\n"
    assert _one_lane(tmp_path, {"test_a.py": hog}, 256) == bounded_suite.OVER_BUDGET


@pytest.mark.usefixtures("capped_host")
def test_children_that_together_pass_the_share_are_caught(tmp_path: Path) -> None:
    """Two children that each fit the share but not together still end the lane: the
    scope counts the whole tree at every moment, not one sample a second."""
    both = "import subprocess, sys\n\n\ndef test_children():\n"
    both += "    hold = 'import time; x = bytearray(160 << 20); time.sleep(3)'\n"
    both += "    children = [subprocess.Popen([sys.executable, '-c', hold])"
    both += " for _ in range(2)]\n"
    both += "    assert [child.wait() for child in children] == [0, 0]\n"
    assert _one_lane(tmp_path, {"test_a.py": both}, 256) == bounded_suite.OVER_BUDGET


@pytest.mark.usefixtures("capped_host")
def test_a_child_that_left_its_session_ends_with_its_lane(tmp_path: Path) -> None:
    """A test's child in a session of its own is still in the lane's scope, so it
    ends with the lane even though the lane's process group never reaches it."""
    record = tmp_path / "pids"
    child = _starts_a_child(record, then="    pass\n", detached=True)
    assert _one_lane(tmp_path, {"test_a.py": child}, 512) == 0
    (_, detached) = _recorded(record)
    assert _ends(detached), "the detached child outlived its lane"


@pytest.mark.usefixtures("capped_host")
def test_a_stopped_run_ends_a_child_that_left_its_lane_s_session(
    tmp_path: Path,
) -> None:
    """A stop reaches a detached child through its lane's scope, which the lane's
    main process ends before it stops."""
    runner, _, child = _stoppable(tmp_path, detached=True)
    try:
        runner.send_signal(signal.SIGTERM)
        assert runner.wait(timeout=30) != 0
        assert _ends(child), "the detached child outlived the stopped run"
    finally:
        runner.kill()
        runner.wait()


@pytest.mark.usefixtures("capped_host")
def test_a_runner_killed_outright_takes_its_lanes_with_it(tmp_path: Path) -> None:
    """A runner SIGKILL ends cannot end its lanes, so each lane's main process ends its
    own scope when the runner dies: the lane and a detached child it started."""
    runner, lane, child = _stoppable(tmp_path, detached=True)
    try:
        runner.kill()
        runner.wait()
        assert _ends(lane, seconds=10), "the lane outlived its killed runner"
        assert _ends(child, seconds=10), "the detached child outlived its runner"
    finally:
        for pid in (lane, child):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)


@pytest.mark.usefixtures("capped_host")
def test_a_lane_whose_runner_died_before_it_started_ends_at_once(
    tmp_path: Path,
) -> None:
    """A lane whose runner died before it could ask the kernel to say so finds a
    stranger for a parent and ends its scope before running anything."""
    started = tmp_path / "started"
    record = tmp_path / f"ge-lane-orphan-{os.getpid()}-{os.urandom(3).hex()}.scope"
    budget = bounded_suite.Budget("t", 1, 256, 1, background=False)
    prefix = bounded_suite.lane_scope(budget, record)
    lane = subprocess.run(
        [*prefix, "touch", str(started)],
        env=os.environ | {bounded_suite.RUNNER: "1"},
        timeout=30,
        check=False,
    )
    assert lane.returncode == -signal.SIGKILL
    assert not started.exists()


@pytest.mark.usefixtures("capped_host")
def test_a_fatal_chunk_ends_the_other_lane_s_detached_child(tmp_path: Path) -> None:
    """When one chunk is killed, a detached child in the other lane ends with it."""
    first = tmp_path / "first"
    wait = "    for _ in range(1200):\n"
    wait += f"        if pathlib.Path({str(first)!r}).exists():\n            break\n"
    wait += "        time.sleep(0.05)\n"
    files = {
        "test_a.py": _starts_a_child(first, detached=True),
        "test_b.py": "import os, pathlib, signal, time\n\n\ndef test_kill():\n"
        + wait
        + "    os.kill(os.getpid(), signal.SIGKILL)\n",
    }
    assert _run(tmp_path, files, lanes=2) == 128 + 9
    (_, detached) = _recorded(first)
    assert _ends(detached), "the other lane's detached child outlived the run"


def _empties(scope: Path, seconds: float = 10) -> bool:
    """Whether cgroup *scope* holds no process within *seconds*, or is gone."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if not (scope / "cgroup.procs").read_text().split():
                return True
        except FileNotFoundError:
            return True
        time.sleep(0.05)
    return False


#: Writes its cgroup to `sys.argv[1]`, then runs chains of processes each forking its
#: successor into a session of its own and exiting, so any list of their ids, or
#: signal to their group, is already behind; only their cgroup knows them all.
HOPPING = """import os, sys
with open(sys.argv[1], "w") as where:
    where.write(open("/proc/self/cgroup").read().split("::")[-1].strip())
for _ in range(3):
    if os.fork() == 0:
        break
while True:
    if os.fork():
        os._exit(0)
    os.setsid()
"""


@pytest.mark.usefixtures("capped_host")
def test_a_child_that_keeps_forking_ends_with_its_lane(tmp_path: Path) -> None:
    """Processes that keep forking new ones in sessions of their own all end with
    their lane, since its scope is killed at once rather than member by member."""
    where = tmp_path / "cgroup"
    test = "import subprocess, sys, time\n\n\ndef test_forks():\n"
    test += f"    hop = [sys.executable, '-c', {HOPPING!r}, {str(where)!r}]\n"
    test += "    subprocess.Popen(hop, start_new_session=True)\n    time.sleep(1)\n"
    try:
        assert _one_lane(tmp_path, {"test_a.py": test}, 512) == 0
        scope = Path("/sys/fs/cgroup" + where.read_text())
        assert scope.name.startswith("ge-lane-"), scope
        assert _empties(scope), "a forking process outlived its lane"
    finally:
        with contextlib.suppress(OSError):
            scope = Path("/sys/fs/cgroup" + where.read_text())
            if scope.name.startswith("ge-lane-"):  # never this test's own cgroup
                (scope / "cgroup.kill").write_text("1")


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
    """A lane killed by a signal stops the run: nothing runs after it and it fails."""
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
