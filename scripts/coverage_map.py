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
import signal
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
#: Names the remote whose branch a clone trusts, so a push to a fork never installs
#: the fork's map.
REMOTE_SETTING = "ge.coverageMapRemote"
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
#: How far ahead of this clock a map's recording time may be and still be taken or
#: hold another back, so a future-dated map cannot stay newer than every real one.
CLOCK_SKEW = timedelta(minutes=10)
#: Runs git with no hook, so no hook main merged runs where git holds credentials.
NO_HOOKS = ("git", "-c", "core.hooksPath=/dev/null")
#: How long the publish push may take before the night's publish fails.
PUSH_SECONDS = 300
#: The most a published map or failures file may weigh; a full map is about 4 MB.
MAX_BYTES = 64 << 20
#: A GitHub git source in `uv.lock`: owner and repository, neither led by a dot.
GITHUB_SOURCE = re.compile(
    r'^source = \{ git = "https://github\.com/([A-Za-z0-9][\w.-]*)/'
    r'([A-Za-z0-9][\w.-]*?)(?:\.git)?[?#"]',
    re.MULTILINE,
)
#: How long cloning or updating one dependency's mirror may take.
MIRROR_SECONDS = 300
#: Beside the map: the maps it replaced, named by recording time and commit, so a
#: branch behind the newest map still selects through one in its own history.
KEPT_NAME = "ge-coverage-maps"
#: How many replaced maps a clone keeps: with one a night, over a week of branches.
KEEP = 8
#: A reader the map may name: a test file under a test tree's `tests/` folder, so a
#: map can only ever send the gate to test files.
READER = re.compile(
    r"(?:cli|packages|services)/(?:[^/]+/)*tests/(?:[^/]+/)*test_[^/]+\.py"
)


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


def map_remote() -> str:
    """The remote this clone takes the published map from: `ge.coverageMapRemote` when
    set, else `origin`, never the remote a push happens to go to."""
    try:
        return _git("config", "--get", REMOTE_SETTING) or "origin"
    except subprocess.CalledProcessError:
        return "origin"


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
    except (OSError, ValueError):
        return None


def failures_of(destination: Path) -> dict[str, Any] | None:
    """The failures file beside the map at *destination* when both are of one
    recording, so a reader never pairs one recording's failures with another's map."""
    current, failures = load(destination), load_failures(destination)
    if current is None or failures is None or failures["commit"] != current.commit:
        return None
    return failures


def _commit_id(value: object) -> bool:
    """Whether *value* is a full commit id."""
    return isinstance(value, str) and COMMIT_ID.fullmatch(value) is not None


def _names(value: object) -> bool:
    """Whether *value* is a list of strings."""
    return isinstance(value, list) and all(isinstance(name, str) for name in value)


def parse_failures(text: str) -> dict[str, Any] | None:
    """A version 1 failures file from *text*: its commit, the commit before or none,
    and lists of failed and newly failed tests; `None` for anything else."""
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return None
    previous = payload.get("previous")
    if not _commit_id(payload.get("commit")) or not (
        "previous" in payload and (previous is None or _commit_id(previous))
    ):
        return None
    return (
        payload
        if _names(payload.get("failed")) and _names(payload.get("new"))
        else None
    )


def load(path: Path) -> CoverageMap | None:
    """This clone's map at *path*, a reader that is not a test file dropped, or `None`
    when there is none or it is unreadable."""
    try:
        return parse(path.read_text(encoding="utf-8"), strict=False)
    except (OSError, ValueError):
        return None


def _in_tree(path: object) -> bool:
    """Whether *path* is a relative path that stays inside the tree."""
    if not isinstance(path, str) or not path:
        return False
    parts = PurePosixPath(path).parts
    return not PurePosixPath(path).is_absolute() and ".." not in parts


def _reader(test: str) -> bool:
    """Whether *test* is a test file a map may name as a reader."""
    return _in_tree(test) and READER.fullmatch(test) is not None


def parse(text: str, strict: bool = True) -> CoverageMap | None:
    """A version 1 map from *text* (full commit id, zoned time, test-file readers), else
    `None`; unless *strict*, other readers and sources left without any are dropped."""
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return None
    commit, recorded, files = (
        payload.get(key) for key in ("commit", "recorded", "files")
    )
    if not isinstance(commit, str) or not isinstance(recorded, str):
        return None
    try:
        when = datetime.fromisoformat(recorded)
        # A zone that takes the time past datetime's range would raise at every compare.
        zoned = when.tzinfo is not None and when.astimezone(UTC) is not None
    except (ValueError, OverflowError):
        return None
    if not _commit_id(commit) or not zoned or not isinstance(files, dict):
        return None
    if not all(_in_tree(src) and _names(tests) for src, tests in files.items()):
        return None
    if not strict:
        files = {
            src: kept
            for src, tests in files.items()
            if (kept := [test for test in tests if _reader(test)])
        }
    if not all(tests and all(map(_reader, tests)) for tests in files.values()):
        return None
    return CoverageMap(
        commit=commit,
        recorded=recorded,
        files={src: tuple(t) for src, t in files.items()},
    )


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
                # A nested session names its tests from its own root, not this tree's.
                if not _is_test_file(relative) and (root / test).is_file():
                    files.setdefault(relative, set()).add(test)
    return {src: sorted(tests) for src, tests in sorted(files.items())}


def _write(path: Path, commit: str, files: dict[str, list[str]]) -> None:
    """Replace the map in one rename, so a reading hook never sees half a file."""
    _retire(path)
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


def record(ref: str, if_changed: bool = False) -> int:
    """Map *ref* inside the recording budget, or write nothing when it cannot, or,
    *if_changed*, when this clone holds a pair of that commit `publish` would send."""
    destination = map_path()
    lock = os.open(destination.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not if_changed:
                print("coverage-map: this clone's map is busy; nothing recorded")
                return 0
            # The night: an install or publish holds it, so wait, then decide afresh.
            print("coverage-map: waiting for this clone's map", file=sys.stderr)
            fcntl.flock(lock, fcntl.LOCK_EX)
        commit = _git("rev-parse", "--verify", f"{ref}^{{commit}}")
        # A recording stopped between its map and its failures file left no such pair.
        now = datetime.now(UTC)
        held = _publishable(_read_pair(destination), now) if if_changed else None
        if held is not None and held.commit == commit:
            print(
                f"coverage-map: the map already covers {commit[:9]}; nothing to record"
            )
            return 0
        return _record_commit(commit, destination)
    finally:
        os.close(lock)  # a publish after this, in this process or another, may take it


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
    """When *current* was recorded."""
    return datetime.fromisoformat(current.recorded)


def _pair(texts: list[str]) -> CoverageMap | None:
    """The map in *texts* when its failures file beside it is valid and of the same
    recording, else `None`."""
    current, failures = parse(texts[0]), parse_failures(texts[1])
    if current is None or failures is None or failures["commit"] != current.commit:
        return None
    return current


def _usable(current: CoverageMap, now: datetime) -> bool:
    """Whether *current* names a test and is not dated past this clock's skew, so it may
    be taken, sent, or hold back another."""
    return bool(current.files) and _when(current) <= now + CLOCK_SKEW


def _publishable(texts: list[str], now: datetime) -> CoverageMap | None:
    """The map in *texts* when `publish` would send it with its failures file: of one
    recording, usable, and within `MAX_BYTES`; else `None`."""
    current = _pair(texts)
    heavy = any(len(text.encode()) > MAX_BYTES for text in texts)
    return (
        current if current is not None and _usable(current, now) and not heavy else None
    )


def _read_pair(destination: Path) -> list[str]:
    """The map at *destination* and its failures file, each empty when unreadable."""
    texts = []
    for path in (destination, destination.with_name(FAILURES_NAME)):
        try:
            texts.append(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            texts.append("")
    return texts


def _retire(destination: Path) -> None:
    """Keep the map at *destination* under its recording time and commit before a newer
    one replaces it, and only the newest `KEEP` of those."""
    if (current := load(destination)) is None:
        return
    kept = destination.with_name(KEPT_NAME)
    stamp = _when(current).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    # Kept as it can be: a map not kept is never a reason to keep the new one out.
    with contextlib.suppress(OSError):
        kept.mkdir(exist_ok=True)
        # A second name for the file, which the rename replacing the map leaves alone.
        os.link(destination, kept / f"{stamp}-{current.commit}.json")
    with contextlib.suppress(OSError):
        for old in sorted(kept.glob("*.json"))[:-KEEP]:
            old.unlink(missing_ok=True)


def applicable(destination: Path, tree: Path) -> CoverageMap | None:
    """This clone's map, else the newest it kept, whose commit is in *tree*'s history,
    so a branch never selects through a newer map's view; `None` when none is."""
    current = load(destination)
    if current is not None and _in_history(current.commit, tree):
        return current
    kept = destination.with_name(KEPT_NAME)
    for path in sorted(kept.glob("*-*.json"), reverse=True):
        commit = path.stem.rpartition("-")[2]
        if not (_commit_id(commit) and _in_history(commit, tree)):
            continue
        if (found := load(path)) is not None and found.commit == commit:
            return found
    return None


def _in_history(commit: str, tree: Path) -> bool:
    """Whether *commit* is *tree*'s HEAD or an ancestor of it; a commit this clone
    lacks is neither."""
    ancestor = ["git", "-C", str(tree), "merge-base", "--is-ancestor", commit, "HEAD"]
    return subprocess.run(ancestor, capture_output=True, check=False).returncode == 0


def publish(remote: str, destination: Path) -> int:
    """Push the map at *destination* and its failures file as the one commit of the
    orphan branch `ge-coverage-map` on *remote*, replacing the last."""
    try:
        lock = os.open(destination.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            # A recording still running writes a newer pair: wait, then publish it.
            fcntl.flock(lock, fcntl.LOCK_EX)
            texts = _read_pair(destination)
        finally:
            os.close(lock)
    except OSError:
        texts = ["", ""]
    # An empty or future-dated map never replaces the last one: clones would drop it.
    now = datetime.now(UTC)
    if (current := _publishable(texts, now)) is None:
        print(
            "coverage-map: no map and failures file of one commit, naming only test"
            " files and dated by this clock, to publish",
            file=sys.stderr,
        )
        return 1
    # A night whose map, or a newer one, is already on the remote pushes nothing, and
    # one that cannot see the remote's pushes nothing rather than overwrite it blind.
    if failed := _fetch(remote):
        print(f"coverage-map: cannot read {BRANCH} ({failed}); publishing nothing")
        return 1
    leased = ""  # the remote had no map: the push must still find none
    if failed is None:
        leased = _git("rev-parse", "--verify", f"{FETCHED}^{{commit}}")
        held = _published()
        there = _pair(held)
        # Only a pair a clone would take holds this back, so a skewed one is replaced.
        if held == [text.strip() for text in texts] or (
            there is not None and _usable(there, now) and _when(there) > _when(current)
        ):
            print(f"coverage-map: {BRANCH} already holds this map or a newer one")
            return 0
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
    # Leased on the map compared, so a publish that lost a race never replaces a newer
    # one; `--` first, so a remote named like an option is never read as one.
    push = [*NO_HOOKS, "push", f"--force-with-lease=refs/heads/{BRANCH}:{leased}"]
    push += ["--quiet", "--", remote, f"{commit}:refs/heads/{BRANCH}"]
    try:
        pushed = _run_ended(push, PUSH_SECONDS)
    except subprocess.TimeoutExpired:
        print(
            f"coverage-map: the push to {remote} took over {PUSH_SECONDS} s",
            file=sys.stderr,
        )
        return 1
    if pushed.returncode:
        why = pushed.stderr.strip().splitlines()[-1:] or ["failed"]
        print(f"coverage-map: {remote} refused the map ({why[0]})", file=sys.stderr)
        return 1
    print(f"coverage-map: published the map at {current.commit[:9]} as {BRANCH}")
    return 0


def _fetch(remote: str) -> str | None:
    """Fetch *remote*'s published map into `FETCHED`: `None` once fetched, an empty
    reason when *remote* publishes none, else why it could not."""
    fetch = [
        *(*NO_HOOKS, "-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch"),
        *("--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules"),
        # `--` first: a remote named `--upload-pack=...` would otherwise run it.
        *("--", remote, f"+refs/heads/{BRANCH}:{FETCHED}"),
    ]
    environment = os.environ | {"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    try:
        done = _run_ended(
            fetch, FETCH_SECONDS, env=environment, stdin=subprocess.DEVNULL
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


def _run_ended(
    command: list[str], seconds: float, **options: Any
) -> subprocess.CompletedProcess[str]:
    """Run *command*; past *seconds*, end its process group with SIGTERM, which git
    catches to remove its lock files, and raise `TimeoutExpired` once it has gone."""
    with subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        **options,
    ) as process:
        try:
            out, err = process.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.communicate(timeout=seconds)
            except subprocess.TimeoutExpired:
                # Deaf to SIGTERM for as long again: its locks stay, the push goes on.
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
            raise
    return subprocess.CompletedProcess(command, process.returncode, out, err)


def mirror(ref: str, root: Path) -> int:
    """Clone or update under *root* a mirror of each GitHub git source in *ref*'s
    `uv.lock`, so a sync with no credential reads them there; 1 if one failed."""
    sources = sorted(set(GITHUB_SOURCE.findall(_git("show", f"{ref}:uv.lock"))))
    environment = os.environ | {"GIT_TERMINAL_PROMPT": "0"}
    failed = 0
    for owner, name in sources:
        target = root / owner / f"{name}.git"
        command = [*NO_HOOKS, "-C", str(target), "fetch", "--quiet", "--prune"]
        if not target.is_dir():
            source = f"https://github.com/{owner}/{name}"
            command = [*NO_HOOKS, "clone", "--mirror", "--quiet", "--", source]
            command.append(str(target))
        try:
            done = _run_ended(
                command, MIRROR_SECONDS, env=environment, stdin=subprocess.DEVNULL
            )
            why = done.stderr.strip() if done.returncode else ""
        except subprocess.TimeoutExpired:
            why = f"no answer within {MIRROR_SECONDS} s"
        if why:
            print(f"coverage-map: cannot mirror {owner}/{name}: {why}", file=sys.stderr)
            failed = 1
    return failed


def _published() -> list[str]:
    """The map and failures file last fetched into `FETCHED`, each empty when it is
    missing or heavier than `MAX_BYTES`."""
    texts = []
    for name in (MAP_NAME, FAILURES_NAME):
        try:
            size = int(_git("cat-file", "-s", f"{FETCHED}:{name}"))
            texts.append(_git("show", f"{FETCHED}:{name}") if size <= MAX_BYTES else "")
        except (subprocess.CalledProcessError, ValueError):
            texts.append("")
    return texts


def _install(destination: Path, texts: list[str]) -> None:
    """Put the published map and its failures file in place together: if the map
    cannot go in, the failures file it would have replaced goes back."""
    paths = [destination, destination.with_name(FAILURES_NAME)]
    staged = [path.with_name(f"{path.name}.{os.getpid()}") for path in paths]
    try:
        kept = paths[1].read_bytes() if paths[1].exists() else None
        for temporary, text in zip(staged, texts, strict=True):
            temporary.write_text(text + "\n", encoding="utf-8")
        _retire(destination)
        # The failures first, so a reader of the new map never sees the old failures.
        staged[1].replace(paths[1])
        try:
            staged[0].replace(paths[0])
        except OSError:
            if kept is None:
                paths[1].unlink(missing_ok=True)
            else:
                paths[1].write_bytes(kept)
            raise
    finally:
        for temporary in staged:
            with contextlib.suppress(OSError):
                temporary.unlink()


def refresh(remote: str, destination: Path | None = None) -> str | None:
    """Install the map *remote* publishes when this clone has none or an older one and
    holds its commit; a line saying what happened, or `None` for nothing to say."""
    try:
        return _refresh(remote, destination or map_path())
    except (
        OSError,
        ValueError,
        OverflowError,
        RecursionError,
        subprocess.SubprocessError,
    ) as error:
        # A push never waits on the shared map, whatever went wrong with it.
        return (
            f"coverage-map: could not use the published map ({error}); this "
            "clone's map, or none, chooses the tests"
        )


def _refresh(remote: str, destination: Path) -> str | None:
    """`refresh`, raising what it cannot handle."""
    local = load(destination)
    checked = destination.with_name(CHECKED_NAME)
    now = datetime.now(UTC)
    asked = checked.stat().st_mtime if checked.exists() else None
    age = now - datetime.fromtimestamp(asked, UTC) if asked is not None else None
    # A mark dated ahead of this clock, as after the clock is set back, is not recent.
    recent = age is not None and timedelta(0) <= age < CHECK_EVERY
    # A map naming no test selects nothing: until there is one, every push asks.
    if local is not None and local.files and recent:
        return None
    checked.touch()
    if (failed := _fetch(remote)) is not None:
        return (
            f"coverage-map: could not fetch the published map ({failed}); "
            "this clone's map, or none, chooses the tests"
            if failed
            else None
        )
    texts = _published()
    published = _pair(texts)
    if published is None or not _usable(published, now):
        return (
            f"coverage-map: the map published as {BRANCH} is not a usable one; ignored"
        )
    held = subprocess.run(
        ["git", "cat-file", "-e", f"{published.commit}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if held.returncode:
        # Asked again at the next push, which may follow the fetch this asks for.
        checked.unlink(missing_ok=True)
        return (
            f"coverage-map: the published map is at {published.commit[:9]}, which this "
            "clone lacks; fetch main to use it"
        )
    lock = os.open(destination.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        # A recording or install here writes its own pair; this one waits, not mixes.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            checked.unlink(missing_ok=True)
            return (
                "coverage-map: this clone's map is being written; the published waits"
            )
        # Read under the lock, so a recording that just ended is never overwritten.
        local = load(destination)
        # One dated past this clock's skew holds nothing back: no clone would take it.
        if (
            local is not None
            and _usable(local, now)
            and _when(local) >= _when(published)
        ):
            return None
        _install(destination, texts)
    finally:
        os.close(lock)
    return (
        f"coverage-map: installed the published map at {published.commit[:9]}, "
        f"recorded {published.recorded}"
    )


def main() -> int:
    """`record [--ref REF] [--if-changed]` writes the map, `publish [--remote REMOTE]`
    pushes it, `mirror REF ROOT` mirrors REF's GitHub dependencies, `show PATH` reads"""
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    record_parser = commands.add_parser("record")
    record_parser.add_argument("--ref", default="origin/main")
    record_parser.add_argument("--if-changed", action="store_true")
    publish_parser = commands.add_parser("publish")
    publish_parser.add_argument("--remote")
    mirror_parser = commands.add_parser("mirror")
    mirror_parser.add_argument("ref")
    mirror_parser.add_argument("root", type=Path)
    show_parser = commands.add_parser("show")
    show_parser.add_argument("path")
    args = parser.parse_args()
    if args.command == "record":
        bounded_suite.enter(bounded_suite.BUDGETS["recording"])
        return record(args.ref, args.if_changed)
    if args.command == "publish":
        try:
            return publish(args.remote or map_remote(), map_path())
        except subprocess.CalledProcessError as error:
            print(f"coverage-map: publish failed: {error.stderr}", file=sys.stderr)
            return 1
    if args.command == "mirror":
        return mirror(args.ref, args.root)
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
