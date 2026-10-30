"""The coverage map names, per source file, the test files that called its code."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import coverage_map

REPO = Path(__file__).resolve().parents[2]


def _recorded_map(tmp_path: Path, tests: dict[str, str]) -> dict[str, list[str]]:
    """Run *tests* beside two small source modules under the plugin on two workers."""
    files = {
        "pyproject.toml": "[tool.pytest.ini_options]\n",
        "src/calc.py": "def add(a, b):\n    return a + b\n",
        "src/table.py": "ROWS = {'a': 1}\n\n\ndef rows():\n    return ROWS\n",
        "tests/test_other.py": "def test_other():\n    assert True\n",
        **tests,
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    data = tmp_path / "data"
    data.mkdir()
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-n",
            "2",
            "-p",
            "scripts.coverage_contexts",
        ],
        cwd=tmp_path,
        env=os.environ
        | {"PYTHONPATH": str(REPO), "GE_COVERAGE_MAP_DATA": str(data / ".coverage")},
        check=True,
        capture_output=True,
    )
    return coverage_map.build(data, tmp_path)


def test_the_map_names_the_tests_that_called_each_source_file(tmp_path: Path) -> None:
    """A module only imported inside a test is not credited to that test."""
    test_add = (
        "import sys\n\n\ndef test_add():\n    sys.path.insert(0, 'src')\n"
        "    import calc, table\n    assert calc.add(1, 2) == 3\n"
    )
    assert _recorded_map(tmp_path, {"tests/test_add.py": test_add}) == {
        "src/calc.py": ["tests/test_add.py"]
    }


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


def test_a_recording_maps_main_again_when_main_moved_during_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A merge during a recording exits on the lock, so the running one catches up."""
    heads = iter(["a" * 40, "b" * 40, "b" * 40])
    recorded: list[str] = []
    monkeypatch.setattr(
        coverage_map, "map_path", lambda cwd=None: tmp_path / coverage_map.MAP_NAME
    )
    monkeypatch.setattr(coverage_map, "_git", lambda *args, cwd=None: next(heads))
    monkeypatch.setattr(
        coverage_map,
        "_record_commit",
        lambda commit, destination: recorded.append(commit) or 0,
    )
    assert coverage_map.record("main") == 0
    assert recorded == ["a" * 40, "b" * 40]


def test_a_recording_replaces_the_last_ones_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refresh hook appends to one log, so each recording empties it first."""
    log = tmp_path / "ge-coverage-map.log"
    log.write_text("the last recording's output\n")
    monkeypatch.setattr(
        coverage_map, "map_path", lambda cwd=None: tmp_path / coverage_map.MAP_NAME
    )
    monkeypatch.setattr(coverage_map, "_git", lambda *args, cwd=None: "a" * 40)
    monkeypatch.setattr(coverage_map, "_record_commit", lambda commit, destination: 0)
    with log.open("a") as stream:
        monkeypatch.setattr(sys, "stdout", stream)
        assert coverage_map.record("main") == 0
    assert log.read_text() == ""


def test_a_recording_runs_on_a_quarter_of_the_cpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A background recording leaves three quarters of the machine to its owner."""
    commands: list[list[str]] = []
    monkeypatch.setattr(coverage_map.os, "cpu_count", lambda: 18)
    monkeypatch.setattr(
        coverage_map.subprocess,
        "run",
        lambda command, **kwargs: (
            commands.append(command) or subprocess.CompletedProcess(command, 0)
        ),
    )
    (tmp_path / "cli/tests").mkdir(parents=True)
    assert coverage_map._record_root(tmp_path, tmp_path / "cli/tests", {}) is None
    command = commands[0]
    assert command[command.index("-n") + 1] == "4"
    assert command[command.index("--dist") + 1] == "worksteal"


def test_the_refresh_hook_records_at_the_lowest_priority() -> None:
    """The recording yields the CPU to anything else the machine is doing."""
    hook = (REPO / ".githooks/coverage-map-refresh").read_text()
    assert "nice -n 19 uv run" in hook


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
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-n",
            "2",
            "-p",
            "scripts.coverage_contexts",
        ],
        cwd=tmp_path,
        env=os.environ
        | {"PYTHONPATH": str(REPO), "GE_COVERAGE_MAP_FAILURES": str(failures)},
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
