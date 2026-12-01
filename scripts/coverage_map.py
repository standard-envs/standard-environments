#!/usr/bin/env python3
"""Write the coverage config for a lane run, then map coverage and redundant tests."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Collection
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
#: Folders whose `src/` trees hold the Python the pytest suites import.
PYTHON_ROOTS = ("packages", "services", "cli")
#: A pytest `--durations` row: seconds, phase, node id.
DURATION = re.compile(r"^(\d+(?:\.\d+)?)s (setup|call|teardown) +(\S.*)$")


def source_dirs(root: Path) -> list[Path]:
    """Every `src/` tree under the Python roots that holds a module, found on disk."""
    found = set()
    for top in PYTHON_ROOTS:
        for src in [
            root / top / "src",
            *(root / top).glob("*/src"),
            *(root / top).glob("*/*/src"),
        ]:
            if src.is_dir() and any(src.rglob("*.py")):
                found.add(src.resolve())
    return sorted(found)


def write_rc(root: Path, out: Path) -> Path:
    """Write a config that has every process record per-test data under *out*/py."""
    (out / "py").mkdir(parents=True, exist_ok=True)
    sources = "".join(f"\n    {path}" for path in source_dirs(root))
    rc = out / "coveragerc"
    rc.write_text(
        "[run]\nparallel = true\ndynamic_context = test_function\n"
        f"data_file = {out / 'py' / '.coverage'}\nsource ={sources}\n\n"
        "[report]\nskip_empty = true\n"
    )
    return rc


def area(rel: Path) -> str:
    """The package or service a repo-relative path belongs to."""
    parts = rel.parts
    return "/".join(parts[:3] if parts[:2] == ("packages", "plugins") else parts[:2])


def test_files(root: Path) -> dict[str, list[str]]:
    """Map each test module's stem to the repo paths that carry it."""
    found: dict[str, list[str]] = defaultdict(list)
    for top in PYTHON_ROOTS:
        for path in sorted((root / top).glob("**/tests/**/test_*.py")):
            found[path.stem].append(str(path.relative_to(root)))
    return found


def read_contexts(data_file: Path) -> dict[str, set[tuple[int, int]]]:
    """Each test's covered (file id, line) pairs, from coverage's SQLite store."""
    from coverage.numbits import numbits_to_nums

    with sqlite3.connect(data_file) as con:
        names = dict(con.execute("select id, context from context"))
        lines: dict[str, set[tuple[int, int]]] = defaultdict(set)
        for file_id, context_id, bits in con.execute(
            "select file_id, context_id, numbits from line_bits"
        ):
            # The empty context is import time, before any test ran.
            if names[context_id]:
                lines[names[context_id]].update(
                    (file_id, n) for n in numbits_to_nums(bits)
                )
    return lines


def redundancy(lines: dict[str, set[tuple[int, int]]]) -> dict[str, Any]:
    """Tests covering no line another test misses, and tests sharing one footprint."""
    hits: Counter[tuple[int, int]] = Counter()
    for covered in lines.values():
        hits.update(covered)
    no_unique = sorted(
        t for t, covered in lines.items() if all(hits[x] > 1 for x in covered)
    )
    groups: dict[frozenset[tuple[int, int]], list[str]] = defaultdict(list)
    for test, covered in lines.items():
        groups[frozenset(covered)].append(test)
    identical = sorted(
        (sorted(g) for g in groups.values() if len(g) > 1), key=lambda g: (-len(g), g)
    )
    return {
        "tests": len(lines),
        "covered_lines": len(hits),
        "no_unique_lines": no_unique,
        "identical_footprints": identical,
    }


def python_areas(root: Path, rc: Path, data_file: Path) -> dict[str, dict[str, float]]:
    """Statements and coverage per area, counting files no test imported."""
    from coverage import Coverage

    cov = Coverage(data_file=str(data_file), config_file=str(rc))
    cov.load()
    totals: dict[str, Counter[str]] = defaultdict(Counter)
    for name in cov.get_data().measured_files():
        _, statements, _, missing, _ = cov.analysis2(name)
        totals[area(Path(name).relative_to(root))].update(
            statements=len(statements), missing=len(missing)
        )
    return {
        key: {**c, "covered_pct": round(100 * (1 - c["missing"] / c["statements"]), 1)}
        for key, c in sorted(totals.items())
        if c["statements"]
    }


def test_module(context: str, stems: Collection[str]) -> str | None:
    """The test file stem in a `module.[Class.]function` context, or None when the
    context is a source function whose name only starts with `test`."""
    return next((part for part in context.split(".")[:-1] if part in stems), None)


def by_test_file(root: Path, tests: list[str]) -> dict[str, int]:
    """Count *tests* per test file; a stem two files share is reported as ambiguous."""
    files = test_files(root)
    counts: Counter[str] = Counter()
    for test in tests:
        if (stem := test_module(test, files)) is not None:
            paths = files[stem]
            counts[paths[0] if len(paths) == 1 else f"ambiguous: {stem}"] += 1
    return dict(counts.most_common())


def lcov_lines(text: str) -> dict[str, float]:
    """Line totals from an lcov file's per-file `LF:` and `LH:` records."""
    found = sum(int(line[3:]) for line in text.splitlines() if line.startswith("LF:"))
    hit = sum(int(line[3:]) for line in text.splitlines() if line.startswith("LH:"))
    return {
        "lines": found,
        "covered": hit,
        "pct": round(100 * hit / found, 2) if found else 0.0,
    }


def ranked(tests: dict[str, float]) -> dict[str, Any]:
    """Total, per-file and slowest-test seconds from seconds keyed by `file::test`."""
    files: dict[str, list[float]] = defaultdict(list)
    for test, seconds in tests.items():
        files[test.split("::")[0]].append(seconds)
    by_file = [
        {"file": name, "seconds": round(sum(times), 2), "tests": len(times)}
        for name, times in files.items()
    ]
    slowest = sorted(tests.items(), key=lambda item: -item[1])[:50]
    return {
        "test_seconds": round(sum(tests.values()), 2),
        "files": sorted(by_file, key=lambda row: -row["seconds"]),
        "slowest_tests": [{"test": t, "seconds": round(s, 2)} for t, s in slowest],
    }


def pytest_times(log: str) -> dict[str, Any]:
    """Each test's setup, call and teardown seconds from `--durations=0` rows; a file
    run again keeps its last times."""
    phases = {}
    for line in log.splitlines():
        if found := DURATION.match(line.rstrip()):
            phases[found[3], found[2]] = float(found[1])
    tests: dict[str, float] = defaultdict(float)
    for (node, _), seconds in phases.items():
        tests[node] += seconds
    return ranked(tests)


def vitest_times(results: dict[str, Any], web: Path) -> dict[str, Any]:
    """Each test's seconds from Vitest's JSON reporter, keyed by file under *web*."""
    tests = {}
    for file in results["testResults"]:
        name = Path(file["name"]).resolve().relative_to(web.resolve())
        for test in file["assertionResults"]:
            tests[f"{name}::{test['fullName']}"] = (test.get("duration") or 0) / 1000
    return ranked(tests)


def wall(folder: Path) -> int | None:
    """The suite's wall-clock seconds the Makefile recipe wrote, if it ran."""
    path = folder / "wall_seconds"
    return int(path.read_text()) if path.exists() else None


def report(root: Path, out: Path) -> dict[str, Any]:
    """Combine the Python data under *out* and write report.json with every suite."""
    result: dict[str, Any] = {}
    rc, data_file = out / "coveragerc", out / "py" / ".coverage"
    if rc.exists():
        from coverage import Coverage

        cov = Coverage(data_file=str(data_file), config_file=str(rc))
        cov.combine(keep=False)
        cov.save()
        stems = test_files(root)
        lines = read_contexts(data_file)
        found = redundancy({t: c for t, c in lines.items() if test_module(t, stems)})
        result["python"] = {
            "areas": python_areas(root, rc, data_file),
            **found,
            "no_unique_by_file": by_test_file(root, found["no_unique_lines"]),
        }
        log = out / "py" / "run.log"
        if log.exists():
            result["python"]["times"] = pytest_times(log.read_text())
    web = out / "web" / "coverage-summary.json"
    if web.exists():
        result["web"] = json.loads(web.read_text())["total"]
    results = out / "web" / "results.json"
    if results.exists():
        times = vitest_times(json.loads(results.read_text()), root / "web")
        result.setdefault("web", {})["times"] = times
    lcov = out / "zero" / "lcov.info"
    if lcov.exists():
        result["zero"] = lcov_lines(lcov.read_text())
    for suite in ("python", "web", "zero"):
        if suite in result:
            result[suite]["wall_seconds"] = wall(
                out / {"python": "py"}.get(suite, suite)
            )
    (out / "report.json").write_text(json.dumps(result, indent=1))
    return result


def main() -> None:
    """Run the `rc` or `report` step on the folder named by --out."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("rc", "report"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    out = args.out.expanduser().resolve()
    if args.step == "rc":
        print(write_rc(ROOT, out))
        return
    result = report(ROOT, out)
    if python := result.get("python"):
        no_unique, groups = python["no_unique_lines"], python["identical_footprints"]
        print(
            f"{python['tests']} tests, {len(no_unique)} with no unique line, "
            f"{len(groups)} identical-footprint groups: {out / 'report.json'}"
        )
    for suite, summary in result.items():
        times = summary.get("times", {})
        spent = times.get("test_seconds")
        print(f"{suite}: wall {summary.get('wall_seconds')} s, tests {spent} s")
        for row in times.get("files", [])[:20]:
            print(f"  {row['seconds']:>9.1f} s  {row['tests']:>4} tests  {row['file']}")


if __name__ == "__main__":
    main()
