"""The coverage map names, per source file, the test files that called its code."""

import json
import os
import subprocess
import sys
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


def test_a_map_from_an_unknown_format_is_not_read(tmp_path: Path) -> None:
    """The hook falls back to owning suites rather than misreading another format."""
    recorded = tmp_path / coverage_map.MAP_NAME
    recorded.write_text('{"version": 3, "files": {}}\n')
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
        "acquire_slots",
        lambda count: SimpleNamespace(
            indexes=list(range(count)), inherited=(), close=lambda: None
        ),
    )


@pytest.mark.parametrize(("limit", "lanes"), [(None, 2), ("1", 1), ("99", 2)])
def test_a_recording_runs_within_the_recording_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str | None, lanes: int
) -> None:
    """Recording dispatch keeps its lane slots and resource share when the cap drops."""
    if limit is None:
        monkeypatch.delenv("GE_TEST_MAX_LANES", raising=False)
    else:
        monkeypatch.setenv("GE_TEST_MAX_LANES", limit)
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
        "recording", lanes=lanes, memory_mb=1024 * lanes, cpus=lanes, background=True
    )
    assert call["args"] == ["-p", "coverage_calls"]
    # Listed from the recorded tree, not from this process's working directory.
    ((test,),) = call["planned"]
    assert test == str(call["cwd"] / "cli/tests/test_x.py")
    assert call["workers"] == list(range(lanes))
    assert coverage_map.load(destination) is not None


@pytest.mark.parametrize(("limit", "code"), [("1", 0), ("0", 2)])
def test_record_cli_applies_lane_cap_before_recording(
    monkeypatch: pytest.MonkeyPatch, limit: str, code: int
) -> None:
    """A serial recording enters the smaller budget; an invalid cap starts nothing."""
    monkeypatch.setenv("GE_TEST_MAX_LANES", limit)
    monkeypatch.setattr(sys, "argv", ["coverage_map.py", "record"])
    entered: list[bounded_suite.Budget] = []
    recorded: list[str] = []

    def enter(budget: bounded_suite.Budget) -> None:
        """Capture the recording boundary without re-executing the process."""
        entered.append(budget)

    def record(ref: str) -> int:
        """Capture admission without running a coverage recording."""
        recorded.append(ref)
        return 0

    monkeypatch.setattr(bounded_suite, "enter", enter)
    monkeypatch.setattr(coverage_map, "record", record)
    assert coverage_map.main() == code
    if code == 0:
        assert entered == [bounded_suite.Budget("recording", 1, 1024, 1, True)]
        assert recorded == ["origin/main"]
    else:
        assert entered == [] and recorded == []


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
