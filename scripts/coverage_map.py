#!/usr/bin/env python3
"""Record and read the map from each source file to the test files that ran it;
`record` (`make coverage-map`) runs every suite within the recording budget."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Run as a script the sibling is importable; as `scripts.coverage_map` it is not.
try:
    from lanes import bounded_suite
    from suite_lock import acquire_slots, make_gate_temp_dir
except ModuleNotFoundError:
    from scripts.lanes import bounded_suite
    from scripts.suite_lock import acquire_slots, make_gate_temp_dir

MAP_NAME = "ge-coverage-map.json"
#: Beside the map: the tests the last recording saw fail, and which were new then.
FAILURES_NAME = "ge-coverage-map-failures.json"
#: Beside the map: one file per chunk an interrupted recording already passed.
RESUME_NAME = "ge-coverage-map-resume"
#: Map formats this reader accepts; 2 adds the recording's provenance, which a
#: version-1-only reader refuses rather than ignores.
MAP_VERSIONS = (1, 2)
#: Recorder code beside this file; editing any of it changes what a recording measures.
RECORDER_FILES = (
    "coverage_map.py",
    "lanes/coverage_calls.py",
    "lanes/bounded_suite.py",
    "lanes/rss_budget.py",
    "suite_lock.py",
)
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
    _publish(path, payload)


def _publish(path: Path, payload: dict[str, Any]) -> None:
    """Replace *path* in one rename, so a reader never sees half a file."""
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
    if not isinstance(payload, dict) or payload.get("version") not in MAP_VERSIONS:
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


def _first_party(source: str, root: Path) -> str | None:
    """*source* relative to *root* if it is a first-party non-test file on disk."""
    path = Path(source)
    # A test may write a module, run it and delete it before the map.
    if not path.is_absolute() or not path.is_file():
        return None
    path = path.resolve()
    if not path.is_relative_to(root) or ".venv" in path.parts:
        return None
    relative = path.relative_to(root).as_posix()
    return None if _is_test_file(relative) else relative


def build(data_dir: Path, tree: Path) -> dict[str, list[str]]:
    """Merge the calls each process in *data_dir* wrote into source file to test
    files, keeping only first-party source files still in *tree*."""
    root = tree.resolve()
    files: dict[str, set[str]] = {}
    for listing in sorted(data_dir.glob("calls.*.json")):
        for test, sources in json.loads(listing.read_text(encoding="utf-8")).items():
            for source in sources:
                if relative := _first_party(source, root):
                    files.setdefault(relative, set()).add(test)
    return {src: sorted(tests) for src, tests in sorted(files.items())}


def _write(
    path: Path, commit: str, files: dict[str, list[str]], provenance: dict[str, Any]
) -> None:
    """Replace the map in one rename, so a reading hook never sees half a file."""
    _publish(
        path,
        {
            "version": 2,
            "commit": commit,
            "recorded": datetime.now(UTC).isoformat(timespec="seconds"),
            "provenance": provenance,
            "files": files,
        },
    )


def _digest(path: Path) -> str:
    """The SHA-256 of one input file, or empty when it does not exist."""
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""


def fingerprint(commit: str, tree: Path) -> str:
    """Hash what a recording's result depends on: commit, platform, Python, pytest
    config and options, lock file and the recorder's code."""
    here = Path(__file__).resolve().parent
    parts = [commit, platform.system(), platform.machine(), platform.python_version()]
    # Only options that choose which tests run belong here. The whole environment would
    # differ in every shell (SHLVL, session ids) and no resume would ever match; the
    # opt-in P116_* acceptance switches are set by hand and not part of a recording.
    parts.append(os.environ.get("PYTEST_ADDOPTS", ""))
    parts += [_digest(tree / name) for name in ("pyproject.toml", "uv.lock")]
    parts += [_digest(here / name) for name in RECORDER_FILES]
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def load_resume(folder: Path, key: str) -> dict[str, list[str]]:
    """Return the test files earlier attempts at *key* passed, with the sources each
    called; delete saved files that are damaged or for other work."""
    passed: dict[str, list[str]] = {}
    for saved in sorted(folder.glob("*.json")):
        try:
            payload = json.loads(saved.read_text(encoding="utf-8"))
            if payload["fingerprint"] == key:
                passed.update(
                    {t: [str(s) for s in srcs] for t, srcs in payload["tests"].items()}
                )
                continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        saved.unlink(missing_ok=True)
    return passed


def keep_passed(
    folder: Path, key: str, tree: Path, data_dir: Path
) -> Callable[[list[str], int], None]:
    """The runner's chunk callback: a chunk that passed saves what its test files
    called in a file of its own, so an interrupted recording resumes after it."""
    root = tree.resolve()
    read: set[Path] = set()
    called: dict[str, set[str]] = {}

    def on_chunk_exit(chunk: list[str], code: int) -> None:
        """Save a passed chunk's calls; any other ending leaves its files to rerun."""
        for listing in data_dir.glob("calls.*.json"):
            if listing in read:
                continue
            try:
                calls = json.loads(listing.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # a process still writing, or killed mid-write
            read.add(listing)
            for test, sources in calls.items():
                called.setdefault(test, set()).update(
                    found for source in sources if (found := _first_party(source, root))
                )
        if code != 0:
            return
        tests = {
            name: sorted(called.pop(name, ()))
            for name in (Path(file).relative_to(tree).as_posix() for file in chunk)
        }
        folder.mkdir(exist_ok=True)
        saved = folder / f"{os.urandom(8).hex()}.json"
        _publish(saved, {"fingerprint": key, "tests": tests})

    return on_chunk_exit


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
            # An interrupted recording of this same work resumes after what it passed.
            work = fingerprint(commit, tree)
            saved = destination.with_name(RESUME_NAME)
            passed = load_resume(saved, work)
            reused = len(passed)
            if passed:
                (data_dir / "calls.resumed.json").write_text(
                    json.dumps(
                        {t: [str(tree / s) for s in srcs] for t, srcs in passed.items()}
                    ),
                    encoding="utf-8",
                )
            planned = [
                [
                    file
                    for file in chunk
                    if Path(file).relative_to(tree).as_posix() not in passed
                ]
                for chunk in planned
            ]
            planned = [chunk for chunk in planned if chunk]
            # Exit 1 still maps: a failing test ran its code until it failed, and
            # main carries red tests, so refusing it would never write a map.
            # Review 2026-11-07: two slots stand. A recording is not a gate: the
            # gate budget is one lane, and this budget is the two-lane recording
            # in pre-push-reviews. GE_TEST_MAX_LANES can lower it to one.
            slots = acquire_slots(budget.lanes)
            try:
                status = bounded_suite.run(
                    planned,
                    budget,
                    ["-p", "coverage_calls"],
                    python=str(tree / ".venv/bin/python"),
                    cwd=tree,
                    environment=environment,
                    workers=slots.indexes,
                    slot_fds=slots.inherited,
                    holders=dict(zip(slots.indexes, slots.inherited, strict=False)),
                    on_chunk_exit=keep_passed(saved, work, tree, data_dir),
                )
            finally:
                slots.close()
            # Exit 5: this attempt collected nothing; earlier attempts ran the tests.
            if status == 5 and reused:
                status = 0
            if status not in (0, 1):
                print(
                    f"coverage-map: no map written (status {status})", file=sys.stderr
                )
                return status
            files = build(data_dir, tree)
            failed = failed_tests(failures)
        finally:
            _git("worktree", "remove", "--force", str(tree))
    provenance = {
        "fingerprint": work,
        "platform": f"{platform.system()}-{platform.machine()}",
        "python": platform.python_version(),
        "resumed_tests": reused,
    }
    _write(destination, commit, files, provenance)
    shutil.rmtree(saved, ignore_errors=True)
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
