#!/usr/bin/env python3
"""Record and read the map from each source file to the test files that ran it;
`record` (`make coverage-map`) runs every suite within the recording budget."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Run as a script the sibling is importable; as `scripts.coverage_map` it is not.
try:
    from lanes import bounded_suite
    from suite_lock import SuiteLock, make_gate_temp_dir
except ModuleNotFoundError:
    from scripts.lanes import bounded_suite
    from scripts.suite_lock import SuiteLock, make_gate_temp_dir

MAP_NAME = "ge-coverage-map.json"
#: Beside the map: the tests the last recording saw fail, and which were new then.
FAILURES_NAME = "ge-coverage-map-failures.json"
#: Top-level folders whose `tests/` roots hold the Python suites.
TEST_TREES = frozenset({"cli", "packages", "services"})
#: The recording's own databases, so it never shares one with a gate or a session.
RECORDING_DATABASE = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_coverage_map"


@dataclass(frozen=True)
class CoverageMap:
    """Which test files ran each source file, as measured on one commit."""

    commit: str
    recorded: str
    files: dict[str, tuple[str, ...]]


def _git(*args: str, cwd: Path | None = None) -> str:
    """Run git and return its stripped output."""
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def map_path(cwd: Path | None = None) -> Path:
    """Where this clone keeps its map: beside the gate lock in the git directory."""
    common = _git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=cwd)
    return Path(common) / MAP_NAME


def write_failures(destination: Path, commit: str, failed: list[str]) -> None:
    """Record the tests that failed on *commit*, naming those not already red at the
    last recording; *destination* is the map's path."""
    path = destination.with_name(FAILURES_NAME)
    previous = load_failures(destination)
    known = set(previous["failed"]) if previous else set(failed)
    payload = {
        "version": 1,
        "commit": commit,
        "failed": sorted(set(failed)),
        "previous": previous["commit"] if previous else None,
        "new": sorted(set(failed) - known),
    }
    temporary = path.with_name(f"{path.name}.{os.getpid()}")
    temporary.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
    temporary.replace(path)


def failed_tests(folder: Path) -> list[str]:
    """Every node id the recording's processes listed as failed, once each."""
    found = {
        line
        for listing in folder.glob("failed.*")
        for line in listing.read_text(encoding="utf-8").splitlines()
        if line
    }
    return sorted(found)


def load_failures(destination: Path) -> dict[str, Any] | None:
    """The failures file beside the map at *destination*, or `None` when unreadable."""
    try:
        payload = json.loads(
            destination.with_name(FAILURES_NAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    return (
        payload if isinstance(payload, dict) and payload.get("version") == 1 else None
    )


def load(path: Path) -> CoverageMap | None:
    """The map at *path*, or `None` when there is none or it is unreadable."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return None
    try:
        return CoverageMap(
            commit=str(payload["commit"]),
            recorded=str(payload["recorded"]),
            files={src: tuple(tests) for src, tests in payload["files"].items()},
        )
    except (AttributeError, KeyError, TypeError):
        return None


def _is_test_file(path: str) -> bool:
    """Test modules and their support files, which the gate selects by path itself."""
    return "/tests/" in path or path.startswith("tests/") or path == "conftest.py"


def build(data_dir: Path, tree: Path) -> dict[str, list[str]]:
    """Merge the calls each process in *data_dir* wrote into source file to test
    files, keeping only first-party source files still in *tree*."""
    root = tree.resolve()
    files: dict[str, set[str]] = {}
    for listing in sorted(data_dir.glob("calls.*.json")):
        for test, sources in json.loads(listing.read_text(encoding="utf-8")).items():
            for source in sources:
                path = Path(source)
                # A test may write a module, run it and delete it before the map.
                if not path.is_absolute() or not path.is_file():
                    continue
                path = path.resolve()
                if not path.is_relative_to(root) or ".venv" in path.parts:
                    continue
                relative = path.relative_to(root).as_posix()
                if not _is_test_file(relative):
                    files.setdefault(relative, set()).add(test)
    return {src: sorted(tests) for src, tests in sorted(files.items())}


def _write(path: Path, commit: str, files: dict[str, list[str]]) -> None:
    """Replace the map in one rename, so a reading hook never sees half a file."""
    payload = {
        "version": 1,
        "commit": commit,
        "recorded": datetime.now(UTC).isoformat(timespec="seconds"),
        "files": files,
    }
    temporary = path.with_name(f"{path.name}.{os.getpid()}")
    temporary.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
    temporary.replace(path)


def test_roots(tree: Path) -> list[Path]:
    """The Python test roots the gate selects from, each run as its own session."""
    roots = [
        tree / "cli/tests",
        *sorted(tree.glob("*/*/tests")),
        *sorted(tree.glob("packages/plugins/*/tests")),
    ]
    return [
        root
        for root in dict.fromkeys(roots)
        if root.is_dir() and root.relative_to(tree).parts[0] in TEST_TREES
    ]


def record(ref: str) -> int:
    """Map *ref* inside the recording budget, or write nothing when it cannot."""
    destination = map_path()
    lock = os.open(destination.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("coverage-map: a recording is already running", file=sys.stderr)
        return 0
    return _record_commit(
        _git("rev-parse", "--verify", f"{ref}^{{commit}}"), destination
    )


def _record_commit(commit: str, destination: Path) -> int:
    """Run every Python suite on *commit* in bounded chunks and write the map; a
    chunk that ends any way but passing or failing leaves the last map in place."""
    budget = bounded_suite.limited_budget(bounded_suite.BUDGETS["recording"])
    scratch = Path(make_gate_temp_dir("coverage-map"))
    with tempfile.TemporaryDirectory(prefix="ge-coverage-map-", dir=scratch) as parent:
        tree = Path(parent) / "tree"
        data_dir = Path(parent) / "data"
        failures = data_dir / "failures"
        failures.mkdir(parents=True)
        _git("worktree", "add", "--detach", "--quiet", str(tree), commit)
        try:
            # Review (#1280): the recording keeps the session's environment, as the gate
            # does. Only the principal merges to main, and every gate and suite run on
            # this machine already runs main's tests with that same environment, so the
            # recording gives a merged test nothing it could not already read.
            environment = {
                key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"
            } | {
                "GE_COVERAGE_MAP_DATA": str(data_dir),
                "GE_COVERAGE_MAP_FAILURES": str(failures),
                "GE_API_TEST_DATABASE_URL": RECORDING_DATABASE,
                "TMPDIR": str(scratch),
            }
            sync = ["uv", "sync", "--frozen", "--quiet"]
            subprocess.run(sync, cwd=tree, env=environment, check=True)
            # Absolute paths: the tree is not this process's working directory.
            planned = [
                chunk
                for root in test_roots(tree)
                for chunk in bounded_suite.chunks([str(root)])
            ]
            # Exit 1 still maps: a failing test ran its code until it failed, and
            # main carries red tests, so refusing it would never write a map.
            suite = SuiteLock()
            try:
                suite.acquire()
                status = bounded_suite.run(
                    planned,
                    budget,
                    ["-p", "coverage_calls"],
                    python=str(tree / ".venv/bin/python"),
                    cwd=tree,
                    environment=environment,
                    lock=suite,
                )
            finally:
                suite.close()
            if status not in (0, 1):
                print(
                    f"coverage-map: no map written (status {status})", file=sys.stderr
                )
                return status
            files = build(data_dir, tree)
            failed = failed_tests(failures)
        finally:
            _git("worktree", "remove", "--force", str(tree))
    _write(destination, commit, files)
    write_failures(destination, commit, failed)
    print(f"coverage-map: {len(files)} source files mapped at {commit[:9]}")
    return 0


def main() -> int:
    """`record [--ref REF]` writes the map; `show PATH` prints a file's tests."""
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    record_parser = commands.add_parser("record")
    record_parser.add_argument("--ref", default="origin/main")
    show_parser = commands.add_parser("show")
    show_parser.add_argument("path")
    args = parser.parse_args()
    if args.command == "record":
        try:
            budget = bounded_suite.limited_budget(bounded_suite.BUDGETS["recording"])
        except ValueError as exc:
            print(f"coverage-map: {exc}", file=sys.stderr)
            return 2
        bounded_suite.enter(budget)
        return record(args.ref)
    current = load(map_path())
    if current is None:
        print("coverage-map: none recorded", file=sys.stderr)
        return 1
    print(f"# map at {current.commit[:9]}, recorded {current.recorded}")
    for test in current.files.get(args.path, ()):
        print(test)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
