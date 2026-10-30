#!/usr/bin/env python3
"""Record and read the map from each source file to the test files that ran it.

`record` runs every Python suite once on a commit under coverage contexts and writes
the map into the clone's git directory, where every worktree's pre-push hook reads it.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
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
    # Files whose function bodies ran while tests were collected: every test reading
    # what they computed needs them, so their readers run beside the owning suite.
    at_import: frozenset[str] = frozenset()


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
            at_import=frozenset(payload.get("at_import", [])),
        )
    except (AttributeError, KeyError, TypeError):
        return None


def _is_test_file(path: str) -> bool:
    """Test modules and their support files, which the gate selects by path itself."""
    return "/tests/" in path or path.startswith("tests/") or path == "conftest.py"


def call_lines(source: bytes) -> set[int]:
    """Lines inside function bodies: the ones that run only when the code is called."""
    try:
        module = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    return {
        line
        for node in ast.walk(module)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        for statement in node.body
        for line in range(statement.lineno, (statement.end_lineno or 0) + 1)
    }


def _assigned_name(node: ast.stmt) -> str | None:
    """The one top-level name an assignment defines, if it defines exactly one."""
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
    elif isinstance(node, ast.AnnAssign):
        target = node.target
    else:
        return None
    return target.id if isinstance(target, ast.Name) else None


def _header(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> range:
    """A definition's decorators and signature, which Python runs when it defines it."""
    if isinstance(node, ast.ClassDef):
        signature: list[ast.AST] = [*node.bases, *node.keywords]
    else:
        signature = [node.args, *([node.returns] if node.returns else [])]
    ends = [
        getattr(child, "end_lineno", None) or node.lineno
        for part in signature
        for child in ast.walk(part)
    ]
    first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
    return range(first, max([node.lineno, *ends]) + 1)


def _decorator_lines(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
) -> list[int]:
    """Lines of a definition's decorators, which may register it when it is defined."""
    return [
        line
        for decorator in node.decorator_list
        for line in range(decorator.lineno, (decorator.end_lineno or 0) + 1)
    ]


def import_time_state(source: bytes) -> tuple[dict[int, str | None], set[str]]:
    """Each line of state a module builds when imported, with the name it belongs to
    (`None` for a bare call or a decorator, `Class.method` for a method), and names."""
    try:
        module = ast.parse(source)
    except (SyntaxError, ValueError):
        return {}, set()
    owners: dict[int, str | None] = {}
    names: set[str] = set()
    for node in module.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        if (name := _assigned_name(node)) is not None:
            names.add(name)
        # A def runs only its decorators and signature until called; imports bind
        # names, and docstrings are text.
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            owners.update(dict.fromkeys(_header(node), node.name))
            owners.update(dict.fromkeys(_decorator_lines(node)))
            continue
        if isinstance(node, ast.Import | ast.ImportFrom) or (
            isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        ):
            continue
        if not isinstance(node, ast.ClassDef):
            end = node.end_lineno or node.lineno
            owners.update(dict.fromkeys(range(node.lineno, end + 1), name))
            continue
        owners.update(dict.fromkeys(_header(node), node.name))
        owners.update(dict.fromkeys(_decorator_lines(node)))
        for statement in node.body:
            if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef):
                method = f"{node.name}.{statement.name}"
                names.add(method)
                owners.update(dict.fromkeys(_header(statement), method))
                owners.update(dict.fromkeys(_decorator_lines(statement)))
                continue
            end = statement.end_lineno or statement.lineno
            owners.update(dict.fromkeys(range(statement.lineno, end + 1), node.name))
    return owners, names


def build(data_dir: Path, tree: Path) -> tuple[dict[str, list[str]], list[str]]:
    """Combine the per-process data in *data_dir* into source file to test files, and
    the files whose function bodies ran while tests were collected."""
    import coverage

    measurement = coverage.Coverage(
        data_file=str(data_dir / ".coverage"), config_file=False
    )
    measurement.combine(data_paths=[str(data_dir)], keep=False)
    data = measurement.get_data()
    root = tree.resolve()
    files: dict[str, set[str]] = {}
    at_import: set[str] = set()
    for measured in data.measured_files():
        path = Path(measured).resolve()
        if not path.is_relative_to(root) or ".venv" in path.parts:
            continue
        relative = path.relative_to(root).as_posix()
        if _is_test_file(relative):
            continue
        # A module first imported inside a test runs its top level under that test;
        # only function bodies say which tests use the code.
        called = call_lines(path.read_bytes())
        contexts = {
            context
            for line, found in data.contexts_by_lineno(measured).items()
            if line in called
            for context in found
            if context
        }
        # A body run while modules were collected (a test's node id has `::`) serves
        # every test that reads its result, so the file is marked for its owning suite.
        if any("::" not in context for context in contexts):
            at_import.add(relative)
        if contexts:
            tests = {context.split("::", 1)[0] for context in contexts}
            files.setdefault(relative, set()).update(tests)
    readers = {src: sorted(tests) for src, tests in sorted(files.items())}
    return readers, sorted(at_import)


def _write(
    path: Path, commit: str, files: dict[str, list[str]], at_import: list[str]
) -> None:
    """Replace the map in one rename, so a reading hook never sees half a file."""
    payload = {
        "version": 1,
        "commit": commit,
        "recorded": datetime.now(UTC).isoformat(timespec="seconds"),
        "files": files,
        "at_import": at_import,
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
    # Measured 2026-10-29: `-n auto` put 18 workers on 18 cores (load average 26) for
    # the whole recording; it runs in the background, so it takes a quarter of them.
    workers = str(max(1, (os.cpu_count() or 4) // 4))
    command = [
        *("uv", "run", "python", str(Path(__file__).with_name("suite_lock.py")), "--"),
        *("uv", "run", "python", "-m", "pytest", "-c", "pyproject.toml"),
        *(str(root.relative_to(tree)), "-q", "-n", workers, "--dist", "worksteal"),
        *("-p", "scripts.coverage_contexts"),
    ]
    result = subprocess.run(command, cwd=tree, env=environment, check=False)
    # Review (#1280): exit 1 still maps: a failing test ran its code until it failed,
    # and main carries red tests (99 at d818d7c4d), so refusing it would never write a
    # map. A test that failed before reaching a file, red or flaky, misses it until the
    # next recording; collection errors exit 2 and stop it; 5 is a root with no tests.
    if result.returncode in (0, 1, 5):
        return None
    print(f"coverage-map: {root} exited {result.returncode}", file=sys.stderr)
    return result.returncode


def record(ref: str) -> int:
    """Map *ref*, and map it again while it moved during the last recording."""
    destination = map_path()
    lock = os.open(destination.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("coverage-map: a recording is already running", file=sys.stderr)
        return 0
    # The refresh hook appends to one log; the lock holder empties it, so the log holds
    # one recording. A terminal or pipe cannot be truncated and is left alone.
    with contextlib.suppress(OSError, ValueError):
        os.ftruncate(sys.stdout.fileno(), 0)
    # Review (#1280): a merge during a recording finds the lock held and exits, so the
    # recording that holds it maps main again until main stops moving under it.
    recorded = None
    while (commit := _git("rev-parse", "--verify", f"{ref}^{{commit}}")) != recorded:
        if status := _record_commit(commit, destination):
            return status
        recorded = commit
    return 0


def _record_commit(commit: str, destination: Path) -> int:
    """Run every Python suite on *commit* under coverage contexts and write the map."""
    scratch = Path(make_gate_temp_dir("coverage-map"))
    with tempfile.TemporaryDirectory(prefix="ge-coverage-map-", dir=scratch) as parent:
        tree = Path(parent) / "tree"
        data_dir = Path(parent) / "data"
        data_dir.mkdir()
        _git("worktree", "add", "--detach", "--quiet", str(tree), commit)
        try:
            # Review (#1280): the recording keeps the session's environment, as the gate
            # does. Only the principal merges to main, and every gate and suite run on
            # this machine already runs main's tests with that same environment, so the
            # post-merge run gives a merged test nothing it could not already read.
            environment = os.environ | {
                "GE_COVERAGE_MAP_DATA": str(data_dir / ".coverage"),
                "GE_API_TEST_DATABASE_URL": RECORDING_DATABASE,
            }
            for root in test_roots(tree):
                status = _record_root(tree, root, environment)
                if status is not None:
                    return status
            files, at_import = build(data_dir, tree)
        finally:
            _git("worktree", "remove", "--force", str(tree))
    _write(destination, commit, files, at_import)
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
