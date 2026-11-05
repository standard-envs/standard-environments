#!/usr/bin/env python3
"""Record, publish and read the map from each source file to the test files that ran
it; `record` (`make coverage-map`) runs every suite within the recording budget."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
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
#: The orphan branch whose one commit holds the published map and its failures file.
BRANCH = "ge-coverage-map"
#: Where a fetch keeps that commit here, outside the branches and tags a clone shows.
FETCHED = "refs/ge/coverage-map"
#: Beside the map: touched each time the gate asks for the published one.
CHECKED_NAME = "ge-coverage-map.checked"
#: How often a clone with a map of its own asks for the published one.
CHECK_EVERY = timedelta(hours=1)
#: How long the gate waits on the remote for it before going on with this clone's.
FETCH_SECONDS = 15
#: A full commit id, SHA-1 or SHA-256, so a map never hands git an option.
COMMIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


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
        return parse_failures(
            destination.with_name(FAILURES_NAME).read_text(encoding="utf-8")
        )
    except OSError:
        return None


def parse_failures(text: str) -> dict[str, Any] | None:
    """A failures file's payload from *text*, or `None` unless it is version 1."""
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    return (
        payload if isinstance(payload, dict) and payload.get("version") == 1 else None
    )


def load(path: Path) -> CoverageMap | None:
    """The map at *path*, or `None` when there is none or it is unreadable."""
    try:
        return parse(path.read_text(encoding="utf-8"))
    except OSError:
        return None


def _in_tree(path: object) -> bool:
    """Whether *path* is a relative path that stays inside the tree."""
    if not isinstance(path, str) or not path:
        return False
    parts = PurePosixPath(path).parts
    return not PurePosixPath(path).is_absolute() and ".." not in parts


def parse(text: str) -> CoverageMap | None:
    """A version 1 map from *text*: a full commit id, a recording time, and paths that
    stay in the tree; `None` for anything else."""
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return None
    try:
        commit, recorded = str(payload["commit"]), str(payload["recorded"])
        files = {src: tuple(tests) for src, tests in payload["files"].items()}
        datetime.fromisoformat(recorded)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    paths = [*files, *(test for tests in files.values() for test in tests)]
    if not COMMIT_ID.fullmatch(commit) or not all(map(_in_tree, paths)):
        return None
    return CoverageMap(commit=commit, recorded=recorded, files=files)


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
            budget = bounded_suite.BUDGETS["recording"]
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


def _when(current: CoverageMap) -> datetime:
    """When *current* was recorded, read as UTC when it names no zone."""
    when = datetime.fromisoformat(current.recorded)
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def publish(remote: str, destination: Path) -> int:
    """Push the map at *destination* and its failures file as the one commit of the
    orphan branch `ge-coverage-map` on *remote*, replacing the last."""
    try:
        texts = [
            path.read_text(encoding="utf-8")
            for path in (destination, destination.with_name(FAILURES_NAME))
        ]
    except OSError:
        texts = ["", ""]
    current, failures = parse(texts[0]), parse_failures(texts[1])
    if current is None or failures is None:
        print(
            "coverage-map: no recorded map and failures file to publish",
            file=sys.stderr,
        )
        return 1
    rows = ""
    for name, text in zip((MAP_NAME, FAILURES_NAME), texts, strict=True):
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            input=text,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        rows += f"100644 blob {blob}\t{name}\n"
    tree = subprocess.run(
        ["git", "mktree"], input=rows, check=True, capture_output=True, text=True
    ).stdout.strip()
    # No parent, so each publish replaces the branch and its history never grows.
    message = f"Coverage map at {current.commit}, recorded {current.recorded}"
    commit = _git("commit-tree", tree, "-m", message)
    _git("push", "--force", "--quiet", remote, f"{commit}:refs/heads/{BRANCH}")
    print(f"coverage-map: published the map at {current.commit[:9]} as {BRANCH}")
    return 0


def _fetch(remote: str) -> str | None:
    """Fetch *remote*'s published map into `FETCHED`: `None` once fetched, an empty
    reason when *remote* publishes none, else why it could not."""
    fetch = [
        *("git", "-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch"),
        *("--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules"),
        *(remote, f"+refs/heads/{BRANCH}:{FETCHED}"),
    ]
    environment = os.environ | {"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    try:
        done = subprocess.run(
            fetch,
            capture_output=True,
            text=True,
            timeout=FETCH_SECONDS,
            env=environment,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return f"{remote} did not answer within {FETCH_SECONDS} s"
    except OSError as error:
        return str(error)
    if done.returncode == 0:
        return None
    if "couldn't find remote ref" in done.stderr:
        return ""
    return done.stderr.strip().splitlines()[-1] if done.stderr.strip() else "failed"


def refresh(remote: str, destination: Path | None = None) -> str | None:
    """Install the map *remote* publishes when this clone has none or an older one and
    holds its commit; a line saying what happened, or `None` for nothing to say."""
    try:
        destination = destination or map_path()
        local = load(destination)
        checked = destination.with_name(CHECKED_NAME)
        now = datetime.now(UTC)
        if local is not None and checked.exists():
            last = datetime.fromtimestamp(checked.stat().st_mtime, UTC)
            if now - last < CHECK_EVERY:
                return None
        checked.touch()
        failed = _fetch(remote)
    except (OSError, subprocess.CalledProcessError):
        return None
    if failed is not None:
        return (
            f"coverage-map: could not fetch the published map ({failed}); "
            "this clone's map, or none, chooses the tests"
            if failed
            else None
        )
    try:
        texts = [
            _git("show", f"{FETCHED}:{name}") for name in (MAP_NAME, FAILURES_NAME)
        ]
    except subprocess.CalledProcessError:
        texts = ["", ""]
    published, failures = parse(texts[0]), parse_failures(texts[1])
    if published is None or failures is None:
        return f"coverage-map: the map published as {BRANCH} is not version 1; ignored"
    held = subprocess.run(
        ["git", "cat-file", "-e", f"{published.commit}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if held.returncode:
        return (
            f"coverage-map: the published map is at {published.commit[:9]}, which this "
            "clone lacks; fetch main to use it"
        )
    if local is not None and _when(local) >= _when(published):
        return None
    # The failures first, so a reader of the new map never sees the old failures.
    for name, text in ((FAILURES_NAME, texts[1]), (MAP_NAME, texts[0])):
        path = destination.with_name(name)
        temporary = path.with_name(f"{name}.{os.getpid()}")
        try:
            temporary.write_text(text + "\n", encoding="utf-8")
            temporary.replace(path)
        except OSError as error:
            with contextlib.suppress(OSError):
                temporary.unlink()
            return (
                f"coverage-map: could not install the published map ({error}); "
                "this clone's map, or none, chooses the tests"
            )
    return (
        f"coverage-map: installed the published map at {published.commit[:9]}, "
        f"recorded {published.recorded}"
    )


def main() -> int:
    """`record [--ref REF]` writes the map, `publish [--remote REMOTE]` pushes it, and
    `show PATH` prints a file's tests."""
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    record_parser = commands.add_parser("record")
    record_parser.add_argument("--ref", default="origin/main")
    publish_parser = commands.add_parser("publish")
    publish_parser.add_argument("--remote", default="origin")
    show_parser = commands.add_parser("show")
    show_parser.add_argument("path")
    args = parser.parse_args()
    if args.command == "record":
        bounded_suite.enter(bounded_suite.BUDGETS["recording"])
        return record(args.ref)
    if args.command == "publish":
        try:
            return publish(args.remote, map_path())
        except subprocess.CalledProcessError as error:
            print(f"coverage-map: publish failed: {error.stderr}", file=sys.stderr)
            return 1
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
