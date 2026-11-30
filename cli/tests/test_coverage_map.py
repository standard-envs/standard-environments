"""Check the coverage map's config, redundancy analysis and per-area report."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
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


def test_report_names_the_duplicate_test_from_a_real_lane_run(tmp_path: Path) -> None:
    """Two pytest processes write their own data; the report combines them per test."""
    src = tmp_path / "packages/demo/src"
    tests = tmp_path / "packages/demo/tests"
    src.mkdir(parents=True)
    tests.mkdir(parents=True)
    (src / "demo.py").write_text(
        "def double(n):\n    return n * 2\n\n\ndef negate(n):\n    return -n\n"
    )
    (tests / "test_double.py").write_text(
        "from demo import double\n\n\n"
        "def test_double():\n    assert double(2) == 4\n\n\n"
        "def test_double_again():\n    assert double(3) == 6\n"
    )
    (tests / "test_negate.py").write_text(
        "from demo import negate\n\n\ndef test_negate():\n    assert negate(2) == -2\n"
    )
    out = tmp_path / "out"
    rc = coverage_map.write_rc(tmp_path, out)
    env = {**os.environ, "COVERAGE_PROCESS_START": str(rc), "PYTHONPATH": str(src)}
    for test_file in sorted(tests.glob("test_*.py")):
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                str(test_file),
            ],
            cwd=tmp_path,
            env=env,
            check=True,
        )
    assert len(list((out / "py").glob(".coverage.*"))) >= 2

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
