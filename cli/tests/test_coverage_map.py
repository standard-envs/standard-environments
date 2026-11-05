"""The coverage map names, per source file, the test files that called its code."""

import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import coverage_map
from scripts.lanes import bounded_suite

REPO = Path(__file__).resolve().parents[2]


#: Starts pytest in a process whose id is 4242, before any plugin reads it.
SAME_PID = (
    "import os, sys; os.getpid = lambda: 4242; "
    "import pytest; sys.exit(pytest.main(sys.argv[1:]))"
)


def _record(
    tmp_path: Path,
    tests: dict[str, str],
    data: Path | None = None,
    *,
    same_pid: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run *tests* beside two small source modules in one process under the plugin,
    its listing written to *data* (`tmp_path/data` by default), as pid 4242 if asked."""
    data = data or tmp_path / "data"
    files = {
        "pyproject.toml": "[tool.pytest.ini_options]\n",
        "src/calc.py": "def add(a, b):\n    return a + b\n",
        "src/table.py": (
            "ROWS = {'a': 1}\nLABELS = sorted(k for k in ROWS)\n\n\n"
            "def rows():\n    return ROWS\n\n\ndef later(): ...\n"
        ),
        "tests/test_other.py": "def test_other():\n    assert True\n",
        **tests,
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    data.mkdir(exist_ok=True)
    return subprocess.run(
        [
            *(sys.executable, *(["-c", SAME_PID] if same_pid else ["-m", "pytest"])),
            *("-q", "-s", "-p", "coverage_calls"),
        ],
        cwd=tmp_path,
        env=os.environ
        | {
            "PYTHONPATH": str(REPO / "scripts/lanes"),
            "GE_COVERAGE_MAP_DATA": str(data),
        },
        check=True,
        capture_output=True,
        text=True,
    )


def _recorded_map(tmp_path: Path, tests: dict[str, str]) -> dict[str, list[str]]:
    """The map a recording of *tests* builds."""
    _record(tmp_path, tests)
    return coverage_map.build(tmp_path / "data", tmp_path)


def test_the_map_names_the_tests_that_called_each_source_file(tmp_path: Path) -> None:
    """A module only imported inside a test is not credited to that test, though its
    top level runs a generator and defines a one-line stub."""
    test_add = (
        "import sys\n\n\ndef test_add():\n    sys.path.insert(0, 'src')\n"
        "    import calc, table\n    assert calc.add(1, 2) == 3\n"
    )
    assert _recorded_map(tmp_path, {"tests/test_add.py": test_add}) == {
        "src/calc.py": ["tests/test_add.py"]
    }


def test_a_reused_process_id_keeps_every_listing(tmp_path: Path) -> None:
    """macOS hands out PIDs again past 99,999, so a later chunk with an earlier
    chunk's PID must not overwrite that chunk's listing."""
    test_add = (
        "import sys\n\n\ndef test_add():\n    sys.path.insert(0, 'src')\n"
        "    import calc\n    assert calc.add(1, 2) == 3\n"
    )
    for chunk in ("one", "two"):
        _record(
            tmp_path / chunk,
            {"tests/test_add.py": test_add},
            tmp_path / "data",
            same_pid=True,
        )
    # Both chunks label their test from their own folder; give the label a file here.
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_add.py").write_text(test_add)
    mapped = coverage_map.build(tmp_path / "data", tmp_path)
    assert sorted(mapped) == ["one/src/calc.py", "two/src/calc.py"]


def test_a_function_run_while_collecting_is_credited_to_the_collecting_file(
    tmp_path: Path,
) -> None:
    """A body run at import (`GROK = harness_release(...)`) counts the test file whose
    collection ran it as a reader, beside the tests that call it."""
    test_total = (
        "import sys\n\nsys.path.insert(0, 'src')\nimport calc\n\n"
        "TOTAL = calc.add(1, 2)\n\n\ndef test_total():\n    assert TOTAL == 3\n"
    )
    test_add = (
        "import sys\n\n\ndef test_add():\n    sys.path.insert(0, 'src')\n"
        "    import calc\n    assert calc.add(2, 2) == 4\n"
    )
    tests = {"tests/test_total.py": test_total, "tests/test_add.py": test_add}
    assert _recorded_map(tmp_path, tests) == {
        "src/calc.py": ["tests/test_add.py", "tests/test_total.py"]
    }


def test_code_a_greenlet_or_a_thread_runs_is_credited(tmp_path: Path) -> None:
    """SQLAlchemy's async engine runs ORM code in greenlets, and `to_thread` in a pool,
    so the map credits functions whichever stack they start on."""
    test_both = (
        "import sys, threading\n\nimport greenlet\n\n\ndef test_both():\n"
        "    sys.path.insert(0, 'src')\n    import calc, table\n"
        "    assert greenlet.greenlet(calc.add).switch(1, 2) == 3\n"
        "    worker = threading.Thread(target=table.rows)\n"
        "    worker.start()\n    worker.join()\n"
    )
    assert _recorded_map(tmp_path, {"tests/test_both.py": test_both}) == {
        "src/calc.py": ["tests/test_both.py"],
        "src/table.py": ["tests/test_both.py"],
    }


def test_a_recording_holds_no_memory_per_greenlet(tmp_path: Path) -> None:
    """Coverage's greenlet mode kept a stack per greenlet ever made (2 KB at depth 40);
    the API suite makes millions, which is how workers reached 16 GB."""
    test_many = (
        "import resource\n\nimport greenlet\n\n\ndef deep(n):\n"
        "    return 1 if n == 0 else deep(n - 1) + 1\n\n\ndef test_many():\n"
        "    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
        "    for _ in range(300_000):\n        greenlet.greenlet(deep).switch(40)\n"
        "    after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
        "    print(f'GROWTH={after - before}')\n"
    )
    output = _record(tmp_path, {"tests/test_many.py": test_many}).stdout
    growth = int(output.split("GROWTH=", 1)[1].split()[0])
    # ru_maxrss is kilobytes on Linux and bytes on macOS; either way under 100 MB.
    assert growth < (100 * 1024 * 1024 if sys.platform == "darwin" else 100 * 1024)


def test_the_map_skips_a_file_a_test_deleted(tmp_path: Path) -> None:
    """A test that writes, runs and deletes a module left a measured file the map
    could not read, and that ended every recording on the principal's Mac."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src/calc.py").write_text("def add(a, b):\n    return a + b\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_add.py").write_text("")
    (tmp_path / "data").mkdir()
    calls = {
        "tests/test_add.py": [
            str(tmp_path / "src/calc.py"),
            str(tmp_path / "install_agy"),
            "<frozen abc>",
        ]
    }
    (tmp_path / "data/calls.1.json").write_text(json.dumps(calls))
    assert coverage_map.build(tmp_path / "data", tmp_path) == {
        "src/calc.py": ["tests/test_add.py"]
    }


def test_a_label_a_nested_session_wrote_is_not_a_reader(tmp_path: Path) -> None:
    """A test that runs pytest in a folder of its own labels that session's tests from
    that folder; a label naming no file in this tree is dropped from the map."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src/calc.py").write_text("")
    (tmp_path / "cli/tests").mkdir(parents=True)
    (tmp_path / "cli/tests/test_calc.py").write_text("")
    (tmp_path / "data").mkdir()
    calls = {"cli/tests/test_calc.py": [str(tmp_path / "src/calc.py")]}
    calls["tests/test_a.py"] = [str(tmp_path / "src/calc.py")]
    (tmp_path / "data/calls.1.json").write_text(json.dumps(calls))
    assert coverage_map.build(tmp_path / "data", tmp_path) == {
        "src/calc.py": ["cli/tests/test_calc.py"]
    }


def test_this_clone_s_map_drops_a_stray_reader_a_published_one_may_not_have(
    tmp_path: Path,
) -> None:
    """A map recorded before nested labels were dropped still loads here, without
    them; published, the same map is refused whole."""
    files = {
        "src/calc.py": ["cli/tests/test_calc.py"],
        "scripts/coverage_calls.py": ["tests/test_a.py"],
    }
    text = json.dumps(
        {"version": 1, "commit": "a" * 40, "recorded": "2026-11-04T03:00:00+00:00"}
        | {"files": files}
    )
    recorded = tmp_path / coverage_map.MAP_NAME
    recorded.write_text(text)
    loaded = coverage_map.load(recorded)
    assert loaded is not None
    assert loaded.files == {"src/calc.py": ("cli/tests/test_calc.py",)}
    assert coverage_map.parse(text) is None


def test_a_failures_file_must_say_which_recording_came_before(tmp_path: Path) -> None:
    """`previous` is read by every push's note, so a file without it is refused rather
    than failing that note."""
    payload = {"version": 1, "commit": "a" * 40, "failed": ["t.py::x"], "new": []}
    assert coverage_map.parse_failures(json.dumps(payload)) is None
    assert coverage_map.parse_failures(json.dumps(payload | {"previous": None}))


def test_a_map_from_an_unknown_format_is_not_read(tmp_path: Path) -> None:
    """The hook falls back to owning suites rather than misreading another format."""
    recorded = tmp_path / coverage_map.MAP_NAME
    recorded.write_text('{"version": 2, "files": {}}\n')
    assert coverage_map.load(recorded) is None
    assert coverage_map.load(tmp_path / "missing.json") is None


def test_a_damaged_map_is_not_read(tmp_path: Path) -> None:
    """A version-1 map missing its fields falls back to owning suites, not a crash."""
    recorded = tmp_path / coverage_map.MAP_NAME
    recorded.write_text('{"version": 1, "files": []}\n')
    assert coverage_map.load(recorded) is None


def _no_tree(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Stub git, the environment and the lock out of a recording; the worktree it
    adds holds one CLI test."""

    def git(*args: str, cwd: Path | None = None) -> str:
        """Answer every git call with a commit, adding the worktree's one CLI test."""
        if args[:2] == ("worktree", "add"):
            test = Path(args[-2]) / "cli/tests/test_x.py"
            test.parent.mkdir(parents=True)
            test.write_text("def test_x(): pass\n")
        return "a" * 40

    monkeypatch.setattr(coverage_map, "_git", git)
    monkeypatch.setattr(coverage_map.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(coverage_map, "make_gate_temp_dir", lambda name: str(tmp_path))
    monkeypatch.setattr(
        coverage_map,
        "SuiteLock",
        lambda: SimpleNamespace(acquire=lambda: None, close=lambda: None),
    )


def test_a_recording_runs_within_the_recording_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two lanes, 2 GB and two cores, holding the suite lock it hands to any gate."""
    _no_tree(monkeypatch, tmp_path)
    calls: list[dict[str, Any]] = []

    def run(planned, budget, pytest_args, **kwargs):
        """Record the call the recording makes to the bounded runner."""
        calls.append({"planned": planned, "budget": budget, "args": pytest_args})
        calls[-1] |= kwargs
        return 0

    monkeypatch.setattr(coverage_map.bounded_suite, "run", run)
    destination = tmp_path / coverage_map.MAP_NAME
    assert coverage_map._record_commit("a" * 40, destination) == 0
    (call,) = calls
    assert call["budget"] == bounded_suite.Budget(
        "recording", lanes=2, memory_mb=2048, cpus=2, background=True
    )
    assert call["args"] == ["-p", "coverage_calls"]
    # Listed from the recorded tree, not from this process's working directory.
    ((test,),) = call["planned"]
    assert test == str(call["cwd"] / "cli/tests/test_x.py")
    assert call["lock"] is not None
    assert coverage_map.load(destination) is not None


@pytest.mark.parametrize("status", [137, 5])
def test_a_chunk_that_dies_leaves_the_last_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """A recording that cannot fit its budget, or collected nothing, writes no map."""
    _no_tree(monkeypatch, tmp_path)
    monkeypatch.setattr(coverage_map.bounded_suite, "run", lambda *a, **k: status)
    destination = tmp_path / coverage_map.MAP_NAME
    assert coverage_map._record_commit("a" * 40, destination) == status
    assert not destination.exists()


def test_a_recording_with_failing_tests_still_writes_its_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A red test is a result, not a reason to keep the older map."""
    _no_tree(monkeypatch, tmp_path)
    monkeypatch.setattr(coverage_map.bounded_suite, "run", lambda *a, **k: 1)
    destination = tmp_path / coverage_map.MAP_NAME
    coverage_map._record_commit("a" * 40, destination)
    assert coverage_map.load(destination) is not None


def test_only_make_starts_a_recording() -> None:
    """No hook records in the background: `make coverage-map` is the one way in."""
    assert not (REPO / ".githooks/coverage-map-refresh").exists()
    hooks = [path.read_text() for path in (REPO / ".githooks").iterdir()]
    assert not any("coverage_map.py" in hook for hook in hooks)
    makefile = (REPO / "Makefile").read_text()
    assert "coverage-map:\n\tuv run python scripts/coverage_map.py record\n" in makefile


def test_the_recording_plugin_writes_each_failing_test(tmp_path: Path) -> None:
    """Each recording process notes the tests that failed, for the merge's report."""
    tests = (
        "import pytest\n\n\n@pytest.fixture\ndef broken():\n"
        "    raise RuntimeError\n\n\n"
        "def test_red():\n    assert False\n\n\ndef test_ok():\n    assert True\n\n\n"
        "def test_setup_error(broken):\n    pass\n"
    )
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text(tests)
    failures = tmp_path / "failures"
    failures.mkdir()
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "coverage_calls"],
        cwd=tmp_path,
        env=os.environ
        | {
            "PYTHONPATH": str(REPO / "scripts/lanes"),
            "GE_COVERAGE_MAP_FAILURES": str(failures),
        },
        check=False,
        capture_output=True,
    )
    assert coverage_map.failed_tests(failures) == [
        "tests/test_a.py::test_red",
        "tests/test_a.py::test_setup_error",
    ]


def test_a_recording_reports_the_tests_that_newly_fail(tmp_path: Path) -> None:
    """The second recording names only the tests that were not already red."""
    destination = tmp_path / coverage_map.MAP_NAME
    coverage_map.write_failures(destination, "a" * 40, ["t.py::old"])
    coverage_map.write_failures(destination, "b" * 40, ["t.py::old", "t.py::new"])
    assert coverage_map.load_failures(destination) == {
        "version": 1,
        "commit": "b" * 40,
        "failed": ["t.py::new", "t.py::old"],
        "previous": "a" * 40,
        "new": ["t.py::new"],
    }


#: A fixed identity, so the tests commit and publish wherever they run.
IDENTITY = {
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@e.com",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@e.com",
}


def _git(cwd: Path, *args: str, stdin: str | None = None) -> str:
    """Run git in *cwd* as the test identity and return its stripped output."""
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        input=stdin,
        check=True,
        capture_output=True,
        text=True,
        env=os.environ | IDENTITY,
    ).stdout.strip()


def _map_text(commit: str, recorded: str, version: int = 1, test: str = "") -> str:
    """A map at *commit* in which one test ran `src/calc.py`."""
    files = {"src/calc.py": [test or "cli/tests/test_calc.py"]}
    payload = {"version": version, "commit": commit, "recorded": recorded}
    return json.dumps(payload | {"files": files}, indent=1) + "\n"


def _failures_text(commit: str) -> str:
    """A failures file at *commit* naming no failing test."""
    payload = {"version": 1, "commit": commit, "failed": [], "previous": None}
    return json.dumps(payload | {"new": []}, indent=1) + "\n"


@pytest.fixture
def shared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A remote with one commit on main, the clone that publishes from it, and a
    fresh clone of it with no map, the working directory."""
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    source = tmp_path / "source"
    _git(tmp_path, "clone", "-q", str(remote), str(source))
    (source / "README.md").write_text("main\n")
    _git(source, "add", ".")
    _git(source, "commit", "-qm", "main")
    _git(source, "push", "-q", "origin", "HEAD:main")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(remote), str(clone))
    for name, value in IDENTITY.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(clone)
    return SimpleNamespace(
        remote=remote,
        source=source,
        clone=clone,
        commit=_git(source, "rev-parse", "HEAD"),
        published=source / ".git" / coverage_map.MAP_NAME,
        installed=clone / ".git" / coverage_map.MAP_NAME,
    )


def _publish(shared: SimpleNamespace, recorded: str) -> None:
    """Record a map at main's commit in the publishing clone and publish it."""
    shared.published.write_text(_map_text(shared.commit, recorded))
    failures = shared.published.with_name(coverage_map.FAILURES_NAME)
    failures.write_text(_failures_text(shared.commit))
    with pytest.MonkeyPatch.context() as here:
        here.chdir(shared.source)
        assert coverage_map.publish("origin", shared.published) == 0


def _publish_raw(
    shared: SimpleNamespace, map_text: str, failures_text: str = ""
) -> None:
    """Publish *map_text* and *failures_text* (main's by default) as they are, past
    the checks `publish` makes."""
    rows = ""
    for name, text in (
        (coverage_map.MAP_NAME, map_text),
        (coverage_map.FAILURES_NAME, failures_text or _failures_text(shared.commit)),
    ):
        blob = _git(shared.source, "hash-object", "-w", "--stdin", stdin=text)
        rows += f"100644 blob {blob}\t{name}\n"
    tree = _git(shared.source, "mktree", stdin=rows)
    commit = _git(shared.source, "commit-tree", tree, "-m", "raw")
    _git(shared.source, "push", "-qf", "origin", f"{commit}:refs/heads/ge-coverage-map")


def test_a_publish_replaces_the_branch_with_one_orphan_commit(
    shared: SimpleNamespace,
) -> None:
    """Each publish is one parentless commit holding the map and its failures file,
    naming the commit it maps, so the branch never grows and main never moves."""
    main = _git(shared.remote, "rev-parse", "main")
    _publish(shared, "2026-11-04T03:00:00+00:00")
    _publish(shared, "2026-11-05T03:00:00+00:00")
    branch = "refs/heads/ge-coverage-map"
    assert _git(shared.remote, "rev-list", "--count", branch) == "1"
    assert _git(shared.remote, "ls-tree", "--name-only", branch).split() == [
        "ge-coverage-map-failures.json",
        "ge-coverage-map.json",
    ]
    assert shared.commit in _git(shared.remote, "log", "-1", "--format=%s", branch)
    shown = _git(shared.remote, "show", f"{branch}:ge-coverage-map.json")
    assert json.loads(shown)["recorded"] == "2026-11-05T03:00:00+00:00"
    assert _git(shared.remote, "rev-parse", "main") == main


def test_nothing_is_published_without_a_recorded_map(shared: SimpleNamespace) -> None:
    """A clone that never recorded, or recorded no failures file, publishes nothing."""
    assert coverage_map.publish("origin", shared.installed) == 1
    shared.installed.write_text(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    assert coverage_map.publish("origin", shared.installed) == 1
    assert not _git(shared.remote, "branch", "--list", "ge-coverage-map")


def test_a_clone_without_a_map_installs_the_published_one(
    shared: SimpleNamespace,
) -> None:
    """A clone that never recorded takes the published map and its failures file as
    they were published, then asks again only after an hour."""
    _publish(shared, "2026-11-04T03:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said
    assert shared.installed.read_text() == shared.published.read_text()
    failures = shared.installed.with_name(coverage_map.FAILURES_NAME)
    assert failures.read_text() == _failures_text(shared.commit)
    _publish(shared, "2026-11-05T03:00:00+00:00")
    assert coverage_map.refresh("origin", shared.installed) is None
    assert "2026-11-04" in shared.installed.read_text()


def test_a_map_older_than_the_published_one_is_replaced_after_an_hour(
    shared: SimpleNamespace,
) -> None:
    """A clone's own map gives way to a newer published one at the next hourly ask,
    and a newer map of its own is kept."""
    shared.installed.write_text(_map_text(shared.commit, "2026-11-03T03:00:00+00:00"))
    shared.installed.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    checked = shared.installed.with_name(coverage_map.CHECKED_NAME)
    checked.touch()
    _publish(shared, "2026-11-04T03:00:00+00:00")
    assert coverage_map.refresh("origin", shared.installed) is None
    assert "2026-11-03" in shared.installed.read_text()
    hours_ago = checked.stat().st_mtime - 2 * 3600
    os.utime(checked, (hours_ago, hours_ago))
    assert coverage_map.refresh("origin", shared.installed)
    assert "2026-11-04" in shared.installed.read_text()
    shared.installed.write_text(_map_text(shared.commit, "2026-11-06T03:00:00+00:00"))
    checked.unlink()
    assert coverage_map.refresh("origin", shared.installed) is None
    assert "2026-11-06" in shared.installed.read_text()


def test_a_map_that_cannot_be_installed_never_stops_the_push(
    shared: SimpleNamespace,
) -> None:
    """A git directory that refuses the files gets a note, not an error that would
    fail the collect step and with it the push."""
    _publish(shared, "2026-11-04T03:00:00+00:00")
    name = f"{coverage_map.FAILURES_NAME}.{os.getpid()}"
    shared.installed.with_name(name).mkdir()
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "could not use the published map" in said
    assert not shared.installed.exists()


def test_an_unreachable_remote_leaves_the_clone_on_its_own_map(
    shared: SimpleNamespace,
) -> None:
    """Offline, the gate says why and goes on with whatever map the clone has."""
    _git(shared.clone, "remote", "set-url", "origin", str(shared.clone / "gone.git"))
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "could not fetch the published map" in said
    assert not shared.installed.exists()


def test_a_remote_that_does_not_answer_is_given_up_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung fetch ends at its timeout rather than holding the push."""

    def hangs(command: list[str], **kwargs: Any) -> None:
        """Stand in for a fetch that never answers."""
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(coverage_map.subprocess, "run", hangs)
    said = coverage_map._fetch("origin")
    assert said == f"origin did not answer within {coverage_map.FETCH_SECONDS} s"


def test_a_remote_that_publishes_no_map_says_nothing(shared: SimpleNamespace) -> None:
    """Before the first publish there is nothing to fetch and nothing to report."""
    assert coverage_map.refresh("origin", shared.installed) is None
    assert not shared.installed.exists()


#: Published pairs the gate must refuse, each as a change to a good map or failures.
UNUSABLE = {
    "version": ({"version": 2}, {}),
    "option": ({"commit": "--output=/x"}, {}),
    "parent": ({"files": {"src/calc.py": ["../outside/test_x.py"]}}, {}),
    "absolute": ({"files": {"src/calc.py": ["/abs/test_x.py"]}}, {}),
    "object": ({"files": {"src/calc.py": {"cli/tests/test_calc.py": 1}}}, {}),
    "not-a-test": ({"files": {"src/calc.py": ["scripts/run.py"]}}, {}),
    "outside-tests": ({"files": {"src/calc.py": ["cli/test_calc.py"]}}, {}),
    "no-readers": ({"files": {"src/calc.py": []}}, {}),
    "empty": ({"files": {}}, {}),
    "naive": ({"recorded": "2026-11-04T03:00:00"}, {}),
    "future": ({"recorded": "2999-01-01T00:00:00+00:00"}, {}),
    "unpaired": ({}, {"commit": "c" * 40}),
    "failures": ({}, {"failed": "t.py::x"}),
    "no-fields": ({}, {"commit": None}),
}


@pytest.mark.parametrize("case", sorted(UNUSABLE))
def test_a_published_map_that_is_not_usable_is_ignored(
    shared: SimpleNamespace, case: str
) -> None:
    """Each pair in `UNUSABLE` (a bad format, commit, path, list, time or failures
    file) is refused, and the clone keeps its own map."""
    in_map, in_failures = UNUSABLE[case]
    good = json.loads(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    failures = json.loads(_failures_text(shared.commit))
    _publish_raw(
        shared,
        json.dumps(good | in_map, indent=1) + "\n",
        json.dumps(failures | in_failures, indent=1) + "\n",
    )
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "is not a usable one; ignored" in said
    assert not shared.installed.exists()


def test_files_that_are_not_utf8_are_no_map_and_never_stop_the_push(
    shared: SimpleNamespace,
) -> None:
    """A damaged local pair reads as none, so the published one replaces it, and a
    damaged published pair is a note rather than an error."""
    shared.installed.write_bytes(b"\xff\xfe{")
    shared.installed.with_name(coverage_map.FAILURES_NAME).write_bytes(b"\xff")
    assert coverage_map.load(shared.installed) is None
    assert coverage_map.load_failures(shared.installed) is None
    _publish(shared, "2026-11-04T03:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said
    bad = shared.source / "bad.json"
    bad.write_bytes(b"\xff\xfe{")
    rows = f"100644 blob {_git(shared.source, 'hash-object', '-w', str(bad))}\t"
    rows += f"{coverage_map.MAP_NAME}\n"
    tree = _git(shared.source, "mktree", stdin=rows)
    commit = _git(shared.source, "commit-tree", tree, "-m", "raw")
    _git(shared.source, "push", "-qf", "origin", f"{commit}:refs/heads/ge-coverage-map")
    shared.installed.with_name(coverage_map.CHECKED_NAME).unlink()
    shared.installed.unlink()
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "is not a usable one; ignored" in said


def test_a_map_that_cannot_go_in_puts_the_old_failures_back(
    shared: SimpleNamespace,
) -> None:
    """When the map cannot replace the clone's, the failures file it came with is
    taken back out, so the clone never holds two recordings' halves."""
    old = _failures_text("d" * 40)
    failures = shared.installed.with_name(coverage_map.FAILURES_NAME)
    failures.write_text(old)
    shared.installed.mkdir()
    _publish(shared, "2026-11-04T03:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "could not use the published map" in said
    assert failures.read_text() == old
    assert not list(failures.parent.glob("ge-coverage-map*.json.*")), "a temporary"


def test_a_publish_waits_for_a_recording_still_running_and_sends_its_map(
    shared: SimpleNamespace,
) -> None:
    """A publish that finds the recording lock held waits, then publishes the map that
    recording wrote, not the one before it."""
    shared.published.write_text(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    failures = shared.published.with_name(coverage_map.FAILURES_NAME)
    failures.write_text(_failures_text(shared.commit))
    lock = os.open(shared.published.with_suffix(".lock"), os.O_CREAT | os.O_RDWR)
    fcntl.flock(lock, fcntl.LOCK_EX)
    codes: list[int] = []
    reached = threading.Event()

    def flock(descriptor: int, operation: int) -> None:
        """Say the publish has reached the lock, then wait for it as `flock` does."""
        reached.set()
        fcntl.flock(descriptor, operation)

    with pytest.MonkeyPatch.context() as here:
        here.chdir(shared.source)
        locks = SimpleNamespace(flock=flock, LOCK_EX=fcntl.LOCK_EX)
        here.setattr(coverage_map, "fcntl", locks)
        publishing = threading.Thread(
            target=lambda: codes.append(
                coverage_map.publish("origin", shared.published)
            )
        )
        publishing.start()
        assert reached.wait(10), "the publish never asked for the lock"
        publishing.join(timeout=0.5)
        assert publishing.is_alive() and not codes, "it published past the lock"
        shared.published.write_text(
            _map_text(shared.commit, "2026-11-05T03:00:00+00:00")
        )
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)
        publishing.join(timeout=30)
    assert codes == [0]
    shown = _git(shared.remote, "show", "ge-coverage-map:ge-coverage-map.json")
    assert "2026-11-05" in shown


def test_a_published_map_too_deep_or_too_heavy_is_ignored(
    shared: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """JSON nested past Python's recursion limit, or a blob over `MAX_BYTES`, is an
    unusable map and a note, never an error that stops the push."""
    deep = "[" * 100_000 + "]" * 100_000
    _publish_raw(shared, deep, deep)
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "is not a usable one; ignored" in said
    _publish(shared, "2026-11-04T03:00:00+00:00")
    monkeypatch.setattr(coverage_map, "MAX_BYTES", 100)
    shared.installed.with_name(coverage_map.CHECKED_NAME).unlink()
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "is not a usable one; ignored" in said
    assert not shared.installed.exists()


def test_a_check_dated_ahead_of_the_clock_does_not_hold_the_next_one_back(
    shared: SimpleNamespace,
) -> None:
    """A mark left in the future, as after the clock is set back, is not taken as a
    recent ask, so the newer published map still comes in."""
    shared.installed.write_text(_map_text(shared.commit, "2026-11-03T03:00:00+00:00"))
    shared.installed.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    checked = shared.installed.with_name(coverage_map.CHECKED_NAME)
    checked.touch()
    tomorrow = time.time() + 86_400
    os.utime(checked, (tomorrow, tomorrow))
    _publish(shared, "2026-11-04T03:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said


def test_a_night_with_main_unchanged_records_and_publishes_nothing(
    shared: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When this clone's map already covers main, `record --if-changed` records
    nothing, and a publish of a map the remote holds pushes nothing."""
    monkeypatch.chdir(shared.source)
    monkeypatch.setattr(coverage_map, "map_path", lambda: shared.published)
    monkeypatch.setattr(coverage_map, "_record_commit", lambda *a: pytest.fail("ran"))
    _publish(shared, "2026-11-04T03:00:00+00:00")
    assert coverage_map.record("HEAD", if_changed=True) == 0
    assert "nothing to record" in capsys.readouterr().out
    before = _git(shared.remote, "rev-parse", "ge-coverage-map")
    assert coverage_map.publish("origin", shared.published) == 0
    assert "already holds this map" in capsys.readouterr().out
    assert _git(shared.remote, "rev-parse", "ge-coverage-map") == before


@pytest.mark.parametrize(
    "left", ["no failures file", "the last recording's failures", "main moved on"]
)
def test_a_night_without_a_publishable_pair_of_main_records_again(
    shared: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    """A recording stopped between its map and its failures file left no pair to
    publish, and neither does a pair of an older main: the next night records main."""
    monkeypatch.chdir(shared.source)
    monkeypatch.setattr(coverage_map, "map_path", lambda: shared.published)
    ran: list[str] = []

    def record_commit(commit: str, destination: Path) -> int:
        """Note which commit the night recorded."""
        ran.append(commit)
        return 0

    monkeypatch.setattr(coverage_map, "_record_commit", record_commit)
    shared.published.write_text(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    failures = shared.published.with_name(coverage_map.FAILURES_NAME)
    if left == "the last recording's failures":
        failures.write_text(_failures_text("a" * 40))
    if left == "main moved on":
        failures.write_text(_failures_text(shared.commit))
        (shared.source / "NEXT.md").write_text("next\n")
        _git(shared.source, "add", ".")
        _git(shared.source, "commit", "-qm", "next")
    assert coverage_map.record("HEAD", if_changed=True) == 0
    assert ran == [_git(shared.source, "rev-parse", "HEAD")]


def _later(**delta: float) -> str:
    """This clock's time plus *delta*, as a map records it."""
    return (datetime.now(UTC) + timedelta(**delta)).isoformat(timespec="seconds")


@pytest.mark.parametrize("remote", ["dated a month ahead", "empty"])
def test_a_remote_map_no_clone_takes_never_holds_a_healthy_one_back(
    shared: SimpleNamespace, remote: str
) -> None:
    """A remote map dated past this clock's skew, or naming no test, is one every
    clone refuses, so tonight's map replaces it rather than waiting behind it."""
    text = _map_text(shared.commit, _later(days=30))
    if remote == "empty":
        text = json.dumps(
            json.loads(_map_text(shared.commit, _later(minutes=1))) | {"files": {}}
        )
    _publish_raw(shared, text)
    _publish(shared, "2026-11-05T03:00:00+00:00")
    there = _git(shared.remote, "show", f"ge-coverage-map:{coverage_map.MAP_NAME}")
    assert json.loads(there)["recorded"] == "2026-11-05T03:00:00+00:00"


def test_a_map_dated_ahead_of_this_clock_is_never_published(
    shared: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every clone would refuse a map dated past this clock's skew, so the night that
    wrote one with its clock ahead sends nothing rather than replace a usable map."""
    shared.published.write_text(_map_text(shared.commit, _later(days=1)))
    failures = shared.published.with_name(coverage_map.FAILURES_NAME)
    failures.write_text(_failures_text(shared.commit))
    monkeypatch.chdir(shared.source)
    assert coverage_map.publish("origin", shared.published) == 1
    assert "dated by this clock" in capsys.readouterr().err
    branches = _git(shared.remote, "branch", "--list", "ge-coverage-map")
    assert branches == ""


def _replace(path: Path, text: str) -> None:
    """Write *text* over *path* in one rename, as the map's writers do."""
    staged = path.with_name(f"{path.name}.new")
    staged.write_text(text)
    staged.replace(path)


def test_a_clone_keeps_the_newest_maps_a_newer_one_replaced(tmp_path: Path) -> None:
    """Each map replaced is kept under its recording time and commit, the newest
    `KEEP` of them, so the oldest go first."""
    destination = tmp_path / coverage_map.MAP_NAME
    for night in range(coverage_map.KEEP + 2):
        recorded = f"2026-10-{night + 1:02d}T03:00:00+00:00"
        _replace(destination, _map_text(f"{night:040x}", recorded))
        coverage_map._retire(destination)
    kept = sorted(path.name for path in (tmp_path / coverage_map.KEPT_NAME).iterdir())
    assert len(kept) == coverage_map.KEEP
    assert kept[0] == f"20261003T030000Z-{2:040x}.json"
    assert kept[-1] == f"20261010T030000Z-{9:040x}.json"


def test_a_branch_selects_through_the_newest_map_in_its_own_history(
    tmp_path: Path,
) -> None:
    """A branch that parted from main before the newest map's commit selects through
    an older kept map it holds, never the newer one; with none in its history, none."""
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    commits = []
    for name in ("first", "second", "third"):
        (repo / name).write_text(f"{name}\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", name)
        commits.append(_git(repo, "rev-parse", "HEAD"))
    destination = repo / ".git" / coverage_map.MAP_NAME
    _replace(destination, _map_text(commits[1], "2026-11-03T03:00:00+00:00"))
    coverage_map._retire(destination)
    _replace(destination, _map_text(commits[2], "2026-11-04T03:00:00+00:00"))
    assert (newest := coverage_map.applicable(destination, repo)) is not None
    assert newest.commit == commits[2]
    for branch, start in (("behind", commits[1]), ("older", commits[0])):
        _git(repo, "checkout", "-q", "-b", branch, start)
        (repo / branch).write_text(f"{branch}\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", branch)
    _git(repo, "checkout", "-q", "behind")
    assert (kept := coverage_map.applicable(destination, repo)) is not None
    assert kept.commit == commits[1]
    _git(repo, "checkout", "-q", "older")
    assert coverage_map.applicable(destination, repo) is None


def test_an_install_keeps_the_map_it_replaces(shared: SimpleNamespace) -> None:
    """The clone's own map stays usable for its older branches after the published
    one replaces it."""
    _replace(shared.installed, _map_text(shared.commit, "2026-11-03T03:00:00+00:00"))
    shared.installed.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    _publish(shared, "2026-11-04T03:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said
    kept = list((shared.clone / ".git" / coverage_map.KEPT_NAME).iterdir())
    assert [path.name for path in kept] == [f"20261103T030000Z-{shared.commit}.json"]
    assert json.loads(kept[0].read_text())["recorded"] == "2026-11-03T03:00:00+00:00"


def test_an_older_or_oversized_map_is_never_published(
    shared: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone whose map is older than the published one leaves it there, and a map
    over `MAX_BYTES`, which every reader would refuse, is not sent."""
    _publish(shared, "2026-11-05T03:00:00+00:00")
    before = _git(shared.remote, "rev-parse", "ge-coverage-map")
    _publish(shared, "2026-11-04T03:00:00+00:00")
    assert _git(shared.remote, "rev-parse", "ge-coverage-map") == before
    monkeypatch.setattr(coverage_map, "MAX_BYTES", 100)
    shared.published.write_text(_map_text(shared.commit, "2026-11-06T03:00:00+00:00"))
    monkeypatch.chdir(shared.source)
    assert coverage_map.publish("origin", shared.published) == 1
    assert _git(shared.remote, "rev-parse", "ge-coverage-map") == before


def test_an_empty_map_never_replaces_the_published_one(
    shared: SimpleNamespace,
) -> None:
    """A recording that mapped nothing publishes nothing, and the branch keeps the
    last map that did."""
    _publish(shared, "2026-11-04T03:00:00+00:00")
    before = _git(shared.remote, "rev-parse", "ge-coverage-map")
    empty = json.loads(_map_text(shared.commit, "2026-11-05T03:00:00+00:00"))
    shared.published.write_text(json.dumps(empty | {"files": {}}))
    with pytest.MonkeyPatch.context() as here:
        here.chdir(shared.source)
        assert coverage_map.publish("origin", shared.published) == 1
    assert _git(shared.remote, "rev-parse", "ge-coverage-map") == before


def test_a_recording_running_here_holds_the_published_map_back(
    shared: SimpleNamespace,
) -> None:
    """While this clone records its own pair, the published one is not swapped in
    beside it, and the next push after the recording takes it."""
    _publish(shared, "2026-11-04T03:00:00+00:00")
    lock = os.open(shared.installed.with_suffix(".lock"), os.O_CREAT | os.O_RDWR)
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        said = coverage_map.refresh("origin", shared.installed)
        assert said and "this clone's map is being written" in said
        assert not shared.installed.exists()
    finally:
        os.close(lock)
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said


def test_a_recording_that_ends_while_a_push_fetches_keeps_its_map(
    shared: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clone's map is read again under the lock, so a recording that finished
    after the first read is not overwritten by an older published one."""
    _publish(shared, "2026-11-04T03:00:00+00:00")
    newer = _map_text(shared.commit, "2026-11-06T03:00:00+00:00")
    reads: list[Path] = []
    real = coverage_map.load

    def load(path: Path) -> coverage_map.CoverageMap | None:
        """Find no map at first, then the one a recording just wrote."""
        reads.append(path)
        if len(reads) == 1:
            return None
        path.write_text(newer)
        return real(path)

    monkeypatch.setattr(coverage_map, "load", load)
    assert coverage_map.refresh("origin", shared.installed) is None
    assert shared.installed.read_text() == newer


def test_a_remote_named_like_an_option_runs_nothing(
    shared: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A remote name git could read as `--upload-pack` reaches it only as a name."""
    marker = tmp_path / "ran"
    said = coverage_map._fetch(f"--upload-pack=touch {marker}")
    assert said and not marker.exists()
    published = tmp_path / "source" / ".git" / coverage_map.MAP_NAME
    published.write_text(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    published.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    remote = f"--receive-pack=touch {marker}"
    assert coverage_map.publish(remote, published) == 1  # its fetch refuses the name
    # Past the fetch, as for a first publish, the push refuses it too.
    monkeypatch.setattr(coverage_map, "_fetch", lambda remote: "")
    with pytest.raises(subprocess.CalledProcessError):
        coverage_map.publish(remote, published)
    assert not marker.exists()


def test_a_publish_that_cannot_read_the_remote_pushes_nothing(
    shared: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unable to see what the remote holds, a publish could overwrite a newer map, so
    it pushes nothing; a remote with no map yet takes the first one."""
    shared.published.write_text(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    shared.published.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    monkeypatch.chdir(shared.source)
    monkeypatch.setattr(coverage_map, "_fetch", lambda remote: "origin did not answer")
    assert coverage_map.publish("origin", shared.published) == 1
    assert not _git(shared.remote, "branch", "--list", "ge-coverage-map")
    monkeypatch.setattr(coverage_map, "_fetch", lambda remote: "")
    assert coverage_map.publish("origin", shared.published) == 0
    assert _git(shared.remote, "branch", "--list", "ge-coverage-map")


def test_a_publish_whose_push_hangs_fails_at_its_timeout(
    shared: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A remote that stalls ends the publish within its bound, not the unit's 8 h."""
    shared.published.write_text(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    shared.published.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    real = subprocess.run

    def stalls(command: list[str], **kwargs: Any) -> Any:
        """Stand in for a push that never finishes; run anything else as it is."""
        if command[:2] == ["git", "push"]:
            assert kwargs["timeout"] == coverage_map.PUSH_SECONDS
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return real(command, **kwargs)

    monkeypatch.setattr(coverage_map.subprocess, "run", stalls)
    monkeypatch.chdir(shared.source)
    assert coverage_map.publish("origin", shared.published) == 1
    assert "took over 300 s" in capsys.readouterr().err


def test_a_clone_that_fetches_main_takes_the_map_at_its_next_push(
    shared: SimpleNamespace,
) -> None:
    """A map of a commit the clone lacks is asked for again at the next push, not an
    hour later, so fetching main is all it takes to use it."""
    shared.installed.write_text(_map_text(shared.commit, "2026-11-03T03:00:00+00:00"))
    shared.installed.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    (shared.source / "NEXT.md").write_text("next\n")
    _git(shared.source, "add", ".")
    _git(shared.source, "commit", "-qm", "next")
    _git(shared.source, "push", "-q", "origin", "HEAD:main")
    shared.commit = _git(shared.source, "rev-parse", "HEAD")
    _publish(shared, "2026-11-04T03:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "which this clone lacks" in said
    _git(shared.clone, "fetch", "-q", "origin", "main")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said


def test_a_published_map_at_a_commit_the_clone_lacks_is_not_installed(
    shared: SimpleNamespace,
) -> None:
    """A map of a commit this clone has not fetched cannot choose its tests, so it
    waits until a fetch of main brings that commit."""
    when = "2026-11-04T03:00:00+00:00"
    _publish_raw(shared, _map_text("b" * 40, when), _failures_text("b" * 40))
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "which this clone lacks" in said
    assert not shared.installed.exists()


@pytest.mark.parametrize(
    ("branch", "parented", "names", "status"),
    [
        ("ge-coverage-map", False, (), 0),
        ("ge-coverage-map", True, (), 1),
        ("ge-coverage-map", False, ("run.py",), 1),
        ("ge-coverage-map", False, ("folders",), 1),
        ("feature", False, (), 1),
    ],
    ids=["map", "map-with-history", "map-with-code", "map-of-folders", "branch"],
)
def test_the_hook_lets_the_published_map_through_unchecked(
    tmp_path: Path,
    branch: str,
    parented: bool,
    names: tuple[str, ...],
    status: int,
) -> None:
    """A parentless commit of the two map files pushed as the map branch, as publish
    makes, skips the receipt, base and tests; anything else on any branch does not."""
    tooling = tmp_path / "tooling"
    (tooling / "scripts").mkdir(parents=True)
    (tooling / ".githooks").mkdir()
    hook = tooling / ".githooks" / "pre-push"
    hook.write_bytes((REPO / ".githooks" / "pre-push").read_bytes())
    hook.chmod(0o755)
    calls = tmp_path / "calls"
    for name in ("review_receipt.py", "run_touched_tests.py"):
        stub = f"import sys\nopen({str(calls)!r}, 'a').write({name!r} + '\\n')\n"
        (tooling / "scripts" / name).write_text(stub + "sys.exit(1)\n")
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", str(repo))
    blob = _git(repo, "hash-object", "-w", "--stdin", stdin="{}\n")
    entry = f"100644 blob {blob}"
    if names == ("folders",):
        # Folders named as the map's two files, each holding anything at all.
        entry = f"040000 tree {_git(repo, 'mktree', stdin=f'{entry}\trun.py\n')}"
        names = ()
    rows = "".join(
        f"{entry}\t{name}\n"
        for name in (coverage_map.MAP_NAME, coverage_map.FAILURES_NAME)
    )
    rows += "".join(f"100644 blob {blob}\t{name}\n" for name in names)
    tree = _git(repo, "mktree", stdin=rows)
    head = _git(repo, "commit-tree", tree, "-m", "map")
    if parented:
        head = _git(repo, "commit-tree", tree, "-p", head, "-m", "again")
    result = subprocess.run(
        [str(hook), "origin", "unused"],
        cwd=repo,
        input=f"refs/heads/{branch} {head} refs/heads/{branch} {'0' * 40}\n",
        capture_output=True,
        text=True,
        env=os.environ | {"GE_PRE_PUSH_FULL": "0"},
    )
    assert result.returncode == status, result.stderr
    called = calls.read_text().split() if calls.exists() else []
    assert ("review_receipt.py" in called) is bool(status)


def test_beast_records_main_s_map_each_night_then_publishes_it() -> None:
    """The nightly service resets its worktree to `origin/main`, records, and only
    then publishes; its timer starts it each night and catches up a missed one."""
    service = (REPO / "infra/beast/ge-coverage-map.service").read_text()
    steps = [line for line in service.splitlines() if line.startswith("Exec")]
    assert steps == [
        "ExecStartPre=/bin/sh -c 'for wait in 0 30 60 120; do sleep $$wait; "
        "timeout -k 10 60 git fetch --quiet origin main && exit 0; done; exit 1'",
        "ExecStartPre=/usr/bin/git checkout --quiet --detach --force origin/main",
        "ExecStart=%h/.local/bin/uv run python scripts/coverage_map.py record "
        "--if-changed",
        "ExecStartPost=%h/.local/bin/uv run python scripts/coverage_map.py publish",
    ]
    timer = (REPO / "infra/beast/ge-coverage-map.timer").read_text().splitlines()
    assert {"Unit=ge-coverage-map.service", "Persistent=true"} <= set(timer)
    assert any(line.startswith("OnCalendar=") for line in timer)
