"""Check the coverage map's config, redundancy analysis and per-area report."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "coverage_map", ROOT / "scripts/coverage_map.py"
)
assert SPEC and SPEC.loader
coverage_map = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(coverage_map)


def test_a_test_whose_lines_others_also_cover_has_no_unique_line() -> None:
    """Only a test that alone reaches some line is kept off the list."""
    found = coverage_map.redundancy(
        {
            "t.a": {(1, 1), (1, 2)},
            "t.b": {(1, 2), (1, 3)},
            "t.c": {(1, 1), (1, 2)},
            "t.d": {(2, 9)},
        }
    )
    assert found["no_unique_lines"] == ["t.a", "t.c"]
    assert found["identical_footprints"] == [["t.a", "t.c"]]
    assert found["covered_lines"] == 4


def test_source_dirs_finds_python_trees_and_skips_typescript_ones(
    tmp_path: Path,
) -> None:
    """Packages, plugins and the CLI are measured; a tree with no module is not."""
    for rel in (
        "packages/demo/src/demo/__init__.py",
        "packages/plugins/tool/src/tool.py",
        "cli/src/ge_cli/main.py",
        "services/zero/src/server.ts",
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    assert [p.relative_to(tmp_path) for p in coverage_map.source_dirs(tmp_path)] == [
        Path("cli/src"),
        Path("packages/demo/src"),
        Path("packages/plugins/tool/src"),
    ]


def test_report_names_the_duplicate_test_from_combined_parallel_files(
    tmp_path: Path,
) -> None:
    """Two lanes' parallel data files combine into per-test lines and area totals."""
    from coverage import CoverageData

    src = tmp_path / "packages/demo/src"
    tests = tmp_path / "packages/demo/tests"
    src.mkdir(parents=True)
    tests.mkdir(parents=True)
    demo = src / "demo.py"
    demo.write_text(
        "def double(n):\n    return n * 2\n\n\ndef negate(n):\n    return -n\n"
    )
    for name in ("test_double.py", "test_negate.py"):
        (tests / name).write_text("")
    out = tmp_path / "out"
    coverage_map.write_rc(tmp_path, out)
    (out / "py").mkdir(parents=True, exist_ok=True)
    lanes = {
        "a": {
            "": [1, 5],
            "test_double.test_double": [2],
            "test_double.test_double_again": [2],
        },
        "b": {"": [1, 5], "test_negate.test_negate": [6]},
    }
    for suffix, contexts in lanes.items():
        data = CoverageData(str(out / "py" / ".coverage"), suffix=suffix)
        for context, lines in contexts.items():
            data.set_context(context)
            data.add_lines({str(demo): lines})
        data.write()

    python = coverage_map.report(tmp_path, out)["python"]

    assert python["areas"] == {
        "packages/demo": {"statements": 4, "missing": 0, "covered_pct": 100.0}
    }
    assert python["no_unique_lines"] == [
        "test_double.test_double",
        "test_double.test_double_again",
    ]
    assert python["no_unique_by_file"] == {"packages/demo/tests/test_double.py": 2}
    assert json.loads((out / "report.json").read_text())["python"]["tests"] == 3


def test_lcov_lines_sums_every_files_found_and_hit_lines() -> None:
    """Zero's lcov file reports per file; the map adds them up."""
    text = "SF:a.ts\nLF:10\nLH:9\nend_of_record\nSF:b.ts\nLF:30\nLH:15\nend_of_record\n"
    assert coverage_map.lcov_lines(text) == {"lines": 40, "covered": 24, "pct": 60.0}


def test_pytest_times_sums_each_tests_phases_and_ranks_files() -> None:
    """A test's setup, call and teardown add up, a rerun file keeps its last times,
    and other log lines are ignored."""
    log = "\n".join(
        [
            "== slowest durations ==",
            "4.00s call     a/test_x.py::test_one",
            "1.50s setup    a/test_x.py::test_one",
            "9.00s call     b/test_y.py::test_two[case 1]",
            "bounded-suite: chunk exited 1: b/test_y.py",
            "2.00s call     b/test_y.py::test_two[case 1]",
            "0.25s teardown b/test_y.py::test_two[case 1]",
            "(3 durations < 0.005s hidden.)",
        ]
    )
    times = coverage_map.pytest_times(log)
    assert times["test_seconds"] == 7.75
    assert times["files"] == [
        {"file": "a/test_x.py", "seconds": 5.5, "tests": 1},
        {"file": "b/test_y.py", "seconds": 2.25, "tests": 1},
    ]
    assert times["slowest_tests"][0] == {
        "test": "a/test_x.py::test_one",
        "seconds": 5.5,
    }


def test_vitest_times_keys_tests_by_their_file_under_web(tmp_path: Path) -> None:
    """Milliseconds become seconds, a missing duration counts zero, and paths are
    relative to the web folder."""
    results = {
        "testResults": [
            {
                "name": str(tmp_path / "src" / "a.test.ts"),
                "assertionResults": [
                    {"fullName": "a works", "duration": 1500},
                    {"fullName": "a skipped", "duration": None},
                ],
            },
            {
                "name": str(tmp_path / "src" / "b.test.ts"),
                "assertionResults": [{"fullName": "b works", "duration": 3000}],
            },
        ]
    }
    times = coverage_map.vitest_times(results, tmp_path)
    assert times["test_seconds"] == 4.5
    assert times["files"] == [
        {"file": "src/b.test.ts", "seconds": 3.0, "tests": 1},
        {"file": "src/a.test.ts", "seconds": 1.5, "tests": 2},
    ]


def test_a_context_names_its_test_file_through_packages_and_classes(
    tmp_path: Path,
) -> None:
    """Fails if a packaged or class-held test reads as ambiguous, or a source function
    named `test_*` counts as a test."""
    for rel in ("packages/a/tests/test_x.py", "packages/b/tests/test_y.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    counts = coverage_map.by_test_file(
        tmp_path,
        [
            "tests.test_x.test_one",
            "test_y.TestThing.test_two",
            "ge_api.testing.test_url",
        ],
    )
    assert counts == {"packages/a/tests/test_x.py": 1, "packages/b/tests/test_y.py": 1}


def test_report_without_a_python_run_still_writes_the_zero_section(
    tmp_path: Path,
) -> None:
    """Fails if `coverage-map` needs Python data to summarize the Zero suite alone."""
    (tmp_path / "zero").mkdir()
    (tmp_path / "zero/lcov.info").write_text("LF:4\nLH:3\n")
    result = coverage_map.report(tmp_path, tmp_path)
    assert result == {
        "zero": {"lines": 4, "covered": 3, "pct": 75.0, "wall_seconds": None}
    }


def test_saved_times_keep_every_test_not_only_the_slowest_fifty() -> None:
    """Fails if report.json drops any test's seconds."""
    times = coverage_map.ranked({f"a/test_x.py::t{n}": float(n) for n in range(60)})
    assert len(times["slowest_tests"]) == 60
    assert times["slowest_tests"][0] == {"test": "a/test_x.py::t59", "seconds": 59.0}


def test_make_reports_after_every_suite_into_one_absolute_folder() -> None:
    """Fails if `make -j coverage` can run the report beside the suites, or a relative
    folder splits between the repo root and `web/`."""
    make = (ROOT / "Makefile").read_text()
    assert (
        "coverage: coverage-py coverage-web coverage-zero\n\t$(MAKE) coverage-map\n"
        in make
    )
    dry = subprocess.run(
        ["make", "-n", "coverage-map", "COVERAGE_DIR=relative-out"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"--out {ROOT / 'relative-out'}" in dry.stdout


def test_each_suite_recipe_clears_its_last_output_and_worktrees_differ() -> None:
    """Fails if a failed run can leave the last run's reports, or two worktrees share
    one coverage folder."""
    make = (ROOT / "Makefile").read_text()
    assert "COVERAGE_DIR ?= $(HOME)/.cache/ge-coverage/$(notdir $(CURDIR))" in make
    for suite in ("py", "web", "zero"):
        assert f"rm -rf $(COVERAGE_DIR)/{suite}\n" in make
