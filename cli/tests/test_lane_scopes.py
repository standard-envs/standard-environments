"""Each lane in a cgroup scope of its own: its share, its end, and its OOMs."""

import contextlib
import os
import platform
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from bounded_suite_support import (
    child_test,
    ends_within,
    recorded_pids,
    run_chunks,
    stoppable_runner,
    write_tree,
)

from scripts.lanes import bounded_suite

GATE = bounded_suite.BUDGETS["gate"]


def test_each_lane_runs_in_a_scope_of_its_own_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Linux each lane, and everything it starts, is held to its share of the
    budget in a scope of its own, which `supervise` reads back on its exit."""
    monkeypatch.setattr(bounded_suite, "lane_scopes", lambda: True)
    record = Path("logs", "ge-lane-1-2.scope")
    prefix = bounded_suite.lane_scope(GATE, record)
    assert prefix[:6] == [
        *("systemd-run", "--user", "--scope", "--quiet", "--collect"),
        "--unit=ge-lane-1-2.scope",
    ]
    limits = {"MemoryMax=1024M", "MemorySwapMax=0", "CPUQuota=100%"}
    assert limits | {"OOMPolicy=continue"} <= set(prefix)
    # The two probes ask for every property a lane sets, so none is refused unseen.
    pairs = zip(prefix, prefix[1:], strict=False)
    named = {arg.split("=")[0] for flag, arg in pairs if flag == "-p"}
    probed = (*bounded_suite.PROBE_LIMITS, *bounded_suite.LANE_POLICY)
    assert named == {arg.split("=")[0] for arg in probed[1::2]}
    assert prefix[-3:] == ["lane", str(record), "--"]
    monkeypatch.setattr(bounded_suite, "lane_scopes", lambda: False)
    assert bounded_suite.lane_scope(GATE, record) == []


@pytest.mark.parametrize("refused", [True, False], ids=["systemd-249", "systemd-253"])
def test_a_systemd_refusing_the_lane_policy_keeps_the_cap_and_samples_each_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    """Before systemd 253 a scope refuses `OOMPolicy`: the run keeps its own cap and
    samples each lane inside it; from 253 each lane gets a scope and no sampling."""
    refuse = (
        '  *OOMPolicy=*) echo "Unknown assignment" >&2; exit 1 ;;\n' if refused else ""
    )
    shows = " ".join(bounded_suite.PROBE_SHOWS)
    fake = f'#!/bin/sh\ncase "$*" in\n{refuse}esac\necho "{shows}"\n'
    (tmp_path / "systemd-run").write_text(fake)
    (tmp_path / "systemd-run").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(bounded_suite.platform, "system", lambda: "Linux")
    monkeypatch.setattr(bounded_suite, "capped", lambda: True)
    # This kernel's own `cgroup.kill` must not decide what the OOMPolicy probe does.
    (tmp_path / "cgroup").mkdir()
    (tmp_path / "cgroup" / "cgroup.kill").write_text("")
    monkeypatch.setattr(bounded_suite, "own_cgroup", lambda: tmp_path / "cgroup")
    pinned: list[bounded_suite.Budget] = []

    def pin(budget: bounded_suite.Budget) -> str:
        """Note the budget the run's slice is to hold."""
        pinned.append(budget)
        return "app-ge_bounded_1_abcdef.slice"

    monkeypatch.setattr(bounded_suite, "pin", pin)
    monkeypatch.setattr(bounded_suite.os, "execvp", lambda f, a: None)
    for name in (bounded_suite.INSIDE, bounded_suite.SHARE, bounded_suite.SLICE):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    for pool in bounded_suite.POOLS:
        monkeypatch.delenv(pool, raising=False)
    bounded_suite.lane_scopes.cache_clear()
    try:
        assert bounded_suite.lane_scopes() is not refused
        record = Path("logs", "ge-lane-1-2.scope")
        assert bool(bounded_suite.lane_scope(GATE, record)) is not refused
        bounded_suite.enter(GATE)
        assert pinned == [GATE]
        assert (os.environ.get(bounded_suite.SHARE) == "1024") is refused
    finally:
        bounded_suite.lane_scopes.cache_clear()


def _bare_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear what a run sets, so this test's `enter` starts as a fresh run would."""
    for name in (bounded_suite.INSIDE, bounded_suite.SHARE, bounded_suite.SLICE):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    for pool in bounded_suite.POOLS:
        monkeypatch.delenv(pool, raising=False)


def test_the_share_is_decided_by_the_process_that_runs_the_lanes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner execs itself into its slice; the process after the exec probes for
    lane scopes once, and that answer gives both each lane's scope and the share."""
    monkeypatch.setattr(bounded_suite, "capped", lambda: True)
    monkeypatch.setattr(bounded_suite, "pin", lambda _: "app-ge_bounded_1_abcdef.slice")
    started: list[list[str]] = []
    monkeypatch.setattr(bounded_suite.os, "execvp", lambda f, a: started.append(a))
    _bare_environment(monkeypatch)
    recording = bounded_suite.BUDGETS["recording"]
    monkeypatch.setattr(bounded_suite, "lane_scopes", lambda: True)
    bounded_suite.enter(recording)
    assert started, "the run starts again in its slice"
    # The process after the exec probes afresh, and here its probe fails.
    monkeypatch.delenv(bounded_suite.SHARE, raising=False)
    monkeypatch.setattr(bounded_suite, "lane_scopes", lambda: False)
    bounded_suite.enter(recording)
    assert len(started) == 1
    assert os.environ[bounded_suite.SHARE] == "1024"
    assert bounded_suite.lane_scope(recording, Path("logs", "ge-lane-1-2.scope")) == []


@pytest.mark.parametrize("answer", ["took", "refused", "silent"])
def test_the_run_s_slice_is_asked_for_with_its_budget_and_a_pinning_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: str,
) -> None:
    """`pin` asks the user manager, in one call, for a scope holding this process in a
    new slice capped at the budget and stopped once unneeded; refused or mute, none."""
    asked = tmp_path / "asked"
    does = {"took": "", "refused": "exit 1\n", "silent": "exec sleep 30\n"}[answer]
    busctl = tmp_path / "busctl"
    busctl.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{asked}'\n{does}")
    busctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(bounded_suite, "PROBE_SECONDS", 0.5)
    held = bounded_suite.pin(GATE)
    said = capsys.readouterr().err
    if answer != "took":
        assert held is None and "the user bus did not start the units" in said
        return
    assert held is not None
    token = held.removeprefix("app-ge_bounded_").removesuffix(".slice")
    assert token.startswith(f"{os.getpid()}_")
    assert asked.read_text().splitlines() == [
        *bounded_suite.START_UNITS[1:],
        *(
            f"ge-bounded-{token}.scope",
            "fail",
            "3",
            "PIDs",
            "au",
            "1",
            str(os.getpid()),
        ),
        *("Slice", "s", held, "CollectMode", "s", "inactive-or-failed", "1", held, "4"),
        *("MemoryMax", "t", str(4096 << 20), "MemorySwapMax", "t", "0"),
        *("CPUQuotaPerSecUSec", "t", "4000000", "StopWhenUnneeded", "b", "true"),
    ]


def test_a_run_whose_slice_systemd_did_not_take_stops_before_any_lane(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Once the probe found a slice holds its limits, a run whose own slice the user
    manager refused ends with 2 rather than running its lanes outside one."""
    monkeypatch.setattr(bounded_suite, "capped", lambda: True)
    monkeypatch.setattr(bounded_suite, "pin", lambda _: None)
    monkeypatch.setattr(bounded_suite.os, "execvp", lambda f, a: pytest.fail("ran"))
    _bare_environment(monkeypatch)
    with pytest.raises(SystemExit) as stopped:
        bounded_suite.enter(GATE)
    assert stopped.value.code == 2
    assert "did not start the run's slice" in capsys.readouterr().err
    assert bounded_suite.SLICE not in os.environ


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
        ({"oom": 0, "oom_kill": 1}, 3, "at the run's total or the host's"),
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
    """A kill under the scope's own limit reads as over budget; one made below the
    share, at the run's slice or the host's, keeps pytest's own result and says so."""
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


def test_a_scope_that_cannot_be_ended_says_so_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `cgroup.kill` write that fails is said once, nothing read again in a loop; a
    scope systemd already removed has nothing left to end."""
    record = _scope(tmp_path, "ge-lane-1-2.scope", [], kill=False)
    (tmp_path / "ge-lane-1-2.scope" / "cgroup.kill").mkdir()
    bounded_suite.end_scope(record)
    assert "could not end ge-lane-1-2.scope" in capsys.readouterr().err
    bounded_suite.end_cgroup(tmp_path / "ge-lane-1-3.scope")
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("kills", [True, False], ids=["linux-5.14", "older"])
def test_a_kernel_without_cgroup_kill_gets_no_lane_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kills: bool
) -> None:
    """Before Linux 5.14 nothing ends a scope at once, so lanes get no scopes there and
    the run samples each inside its slice, rather than reading a scope until empty."""
    if kills:
        (tmp_path / "cgroup.kill").write_text("")
    monkeypatch.setattr(bounded_suite, "capped", lambda: True)
    monkeypatch.setattr(bounded_suite, "_probe", lambda limits: True)
    monkeypatch.setattr(bounded_suite, "own_cgroup", lambda: tmp_path)
    bounded_suite.lane_scopes.cache_clear()
    try:
        assert bounded_suite.lane_scopes() is kills
    finally:
        bounded_suite.lane_scopes.cache_clear()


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


@pytest.fixture
def capped_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip where no user scope holds a lane to its share, as on macOS."""
    if not bounded_suite.lane_scopes():
        pytest.skip("needs a Linux user scope that holds memory limits")
    monkeypatch.delenv(bounded_suite.SHARE, raising=False)


def _one_lane(tmp_path: Path, files: dict[str, str], share_mb: int) -> int:
    """Run *files* through the runner on one lane whose share is *share_mb*."""
    write_tree(tmp_path, {"pyproject.toml": "[tool.pytest.ini_options]\n", **files})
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
    child = child_test(record, then="    pass\n", detached=True)
    assert _one_lane(tmp_path, {"test_a.py": child}, 512) == 0
    (_, detached) = recorded_pids(record)
    assert ends_within(detached), "the detached child outlived its lane"


@pytest.mark.usefixtures("capped_host")
def test_a_stopped_run_ends_a_child_that_left_its_lane_s_session(
    tmp_path: Path,
) -> None:
    """A stop reaches a detached child through its lane's scope, which the lane's
    main process ends before it stops."""
    runner, _, child = stoppable_runner(tmp_path, detached=True)
    try:
        runner.send_signal(signal.SIGTERM)
        assert runner.wait(timeout=30) != 0
        assert ends_within(child), "the detached child outlived the stopped run"
    finally:
        runner.kill()
        runner.wait()


@pytest.mark.usefixtures("capped_host")
def test_a_runner_killed_outright_takes_its_lanes_with_it(tmp_path: Path) -> None:
    """A runner SIGKILL ends cannot end its lanes, so each lane's main process ends its
    own scope when the runner dies: the lane and a detached child it started."""
    runner, lane, child = stoppable_runner(tmp_path, detached=True)
    try:
        runner.kill()
        runner.wait()
        assert ends_within(lane, seconds=10), "the lane outlived its killed runner"
        assert ends_within(child, seconds=10), "the detached child outlived its runner"
    finally:
        for pid in (lane, child):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)


@pytest.mark.skipif(platform.system() != "Linux", reason="the kernel says on Linux")
def test_a_runner_killed_outright_takes_its_unscoped_lanes_with_it(
    tmp_path: Path,
) -> None:
    """Where lanes get no scope (systemd before 253), each lane's main process still has
    the kernel say when its runner dies, and ends its process group: lane and child."""
    runner, lane, child = stoppable_runner(tmp_path, scoped=False)
    try:
        runner.kill()
        runner.wait()
        assert ends_within(lane, seconds=10), "the lane outlived its killed runner"
        assert ends_within(child, seconds=10), "its child outlived the runner"
    finally:
        for pid in (lane, child):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)


@pytest.mark.usefixtures("capped_host")
def test_a_scoped_lane_s_parent_is_its_runner(tmp_path: Path) -> None:
    """`systemd-run --scope` becomes the lane's main process instead of staying as its
    parent, so the runner check finds the runner and the lane runs."""
    record = tmp_path / f"ge-lane-parent-{os.getpid()}-{os.urandom(3).hex()}.scope"
    budget = bounded_suite.Budget("t", 1, 256, 1, background=False)
    prefix = bounded_suite.lane_scope(budget, record)
    lane = subprocess.Popen(
        [*prefix, sys.executable, "-c", "import os; print(os.getppid())"],
        env=os.environ | {bounded_suite.RUNNER: str(os.getpid())},
        stdout=subprocess.PIPE,
        text=True,
    )
    printed, _ = lane.communicate(timeout=30)
    assert lane.returncode == 0, "the runner check ended a lane whose runner lives"
    # The command's parent is the main process this test started: no wrapper between.
    assert int(printed) == lane.pid


#: Enters a 64 MB budget, which execs it into its slice, then prints that slice, the one
#: it names, its `memory.max`, systemd's view of it, and a 512 MB lane's status.
ENTERED = """import os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import bounded_suite as b
b.enter(b.Budget("t", 1, 64, 1, background=False))
held = b.own_cgroup().parent
show = ["systemctl", "--user", "show", "--value", "-p", "StopWhenUnneeded,MemoryMax"]
unit = subprocess.run([*show, held.name], capture_output=True, text=True).stdout.split()
print(held.name, os.environ[b.SLICE], (held / "memory.max").read_text().strip(), *unit)
lane = b.lane_scope(b.Budget("t", 1, 512, 1, background=False), Path(sys.argv[2]))
print(subprocess.run([*lane, sys.executable, "-c", "bytearray(200 << 20)"]).returncode)
"""


@pytest.mark.usefixtures("capped_host")
def test_the_runner_and_its_lanes_share_one_slice_of_the_budget(
    tmp_path: Path,
) -> None:
    """The run and each lane's scope sit in one slice capped at the whole budget, so a
    lane within its share still ends at the run's total; systemd stops it after them."""
    script = tmp_path / "entered.py"
    script.write_text(ENTERED)
    record = tmp_path / f"ge-lane-slice-{os.getpid()}-{os.urandom(3).hex()}.scope"
    unset = (bounded_suite.INSIDE, bounded_suite.SLICE, bounded_suite.RUNNER)
    environment = {k: v for k, v in os.environ.items() if k not in unset}
    lanes = Path(bounded_suite.__file__).parent
    done = subprocess.run(
        [sys.executable, str(script), str(lanes), str(record)],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    held, named, memory, *unit, code = done.stdout.split()
    assert held == named and held.startswith("app-ge_bounded_"), done.stdout
    # The slice systemd-run started in is the capped one asked for, not a default one.
    assert memory == str(64 << 20) and sorted(unit) == sorted([str(64 << 20), "yes"])
    assert int(code) == -signal.SIGKILL, done.stderr
    assert "at the run's total" in done.stderr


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
        "test_a.py": child_test(first, detached=True),
        "test_b.py": "import os, pathlib, signal, time\n\n\ndef test_kill():\n"
        + wait
        + "    os.kill(os.getpid(), signal.SIGKILL)\n",
    }
    assert run_chunks(tmp_path, files, lanes=2) == 128 + 9
    (_, detached) = recorded_pids(first)
    assert ends_within(detached), "the other lane's detached child outlived the run"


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


#: Writes its cgroup to `sys.argv[1]`, then chains processes that each fork a successor
#: into a new session and exit, so only their cgroup ever lists them all.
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
