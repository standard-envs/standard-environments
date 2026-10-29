#!/usr/bin/env python3
"""Record and read the map from each source file to the test files that ran it.

`record` runs every Python suite once on a commit under coverage contexts and writes
the map into the clone's git directory, where every worktree's pre-push hook reads it.
"""

from __future__ import annotations

import argparse
import ast
import fcntl
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

# Run as a script the sibling is importable; as `scripts.coverage_map` it is not.
try:
    from suite_lock import make_gate_temp_dir
except ModuleNotFoundError:
    from scripts.suite_lock import make_gate_temp_dir

MAP_NAME = "ge-coverage-map.json"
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


def _call_lines(source: Path) -> set[int]:
    """Lines inside function bodies: the ones that run only when the code is called."""
    try:
        module = ast.parse(source.read_bytes())
    except (OSError, SyntaxError, ValueError):
        return set()
    return {
        line
        for node in ast.walk(module)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        for statement in node.body
        for line in range(statement.lineno, (statement.end_lineno or 0) + 1)
    }


def build(data_dir: Path, tree: Path) -> dict[str, list[str]]:
    """Combine the per-process data in *data_dir* into source file to test files."""
    import coverage

    measurement = coverage.Coverage(
        data_file=str(data_dir / ".coverage"), config_file=False
    )
    measurement.combine(data_paths=[str(data_dir)], keep=False)
    data = measurement.get_data()
    root = tree.resolve()
    files: dict[str, set[str]] = {}
    for measured in data.measured_files():
        path = Path(measured).resolve()
        if not path.is_relative_to(root) or ".venv" in path.parts:
            continue
        relative = path.relative_to(root).as_posix()
        if _is_test_file(relative):
            continue
        # A module first imported inside a test runs its top level under that test;
        # only function bodies say which tests use the code.
        called = _call_lines(path)
        tests = {
            context.split("::", 1)[0]
            for line, contexts in data.contexts_by_lineno(measured).items()
            if line in called
            for context in contexts
            if context
        }
        if tests:
            files.setdefault(relative, set()).update(tests)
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


def _record_root(tree: Path, root: Path, environment: dict[str, str]) -> int | None:
    """Run one root as the gate would (pyproject's markers), taking the full-suite lock
    for that root alone; returns an exit status only when the recording must stop."""
    command = [
        *("uv", "run", "python", str(Path(__file__).with_name("suite_lock.py")), "--"),
        *("uv", "run", "python", "-m", "pytest", "-c", "pyproject.toml"),
        *(str(root.relative_to(tree)), "-q", "-n", "auto", "--dist", "loadfile"),
        *("-p", "scripts.coverage_contexts"),
    ]
    result = subprocess.run(command, cwd=tree, env=environment, check=False)
    # Review (#1280): exit 1 still maps, as a failing test ran its code until it failed;
    # collection errors exit 2 and stop the recording; 5 is a root with no tests. A test
    # that errored before reaching a file is missing from its readers, but it was red
    # already on the recorded commit, so the gate can only skip a red test there.
    if result.returncode in (0, 1, 5):
        return None
    print(f"coverage-map: {root} exited {result.returncode}", file=sys.stderr)
    return result.returncode


def record(ref: str) -> int:
    """Run every Python suite on *ref* under coverage contexts and write the map."""
    destination = map_path()
    lock = os.open(destination.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("coverage-map: a recording is already running", file=sys.stderr)
        return 0
    commit = _git("rev-parse", "--verify", f"{ref}^{{commit}}")
    scratch = Path(make_gate_temp_dir("coverage-map"))
    with tempfile.TemporaryDirectory(prefix="ge-coverage-map-", dir=scratch) as parent:
        tree = Path(parent) / "tree"
        data_dir = Path(parent) / "data"
        data_dir.mkdir()
        _git("worktree", "add", "--detach", "--quiet", str(tree), commit)
        try:
            environment = os.environ | {
                "GE_COVERAGE_MAP_DATA": str(data_dir / ".coverage"),
                "GE_API_TEST_DATABASE_URL": RECORDING_DATABASE,
            }
            for root in test_roots(tree):
                status = _record_root(tree, root, environment)
                if status is not None:
                    return status
            files = build(data_dir, tree)
        finally:
            _git("worktree", "remove", "--force", str(tree))
    _write(destination, commit, files)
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
