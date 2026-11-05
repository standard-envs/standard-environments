"""The shared coverage map: beast's nightly publish, each clone's fetch and install,
the kept maps a branch selects through, and the hook's exception for the branch."""

import fcntl
import json
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import coverage_map

REPO = Path(__file__).resolve().parents[2]


#: A fixed identity, so the tests commit and publish wherever they run.
IDENTITY = {
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@e.com",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@e.com",
}


def _git(cwd: Path, *args: str, stdin: str | None = None) -> str:
    """Run git in *cwd* as the test identity and return its stripped output."""
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        input=stdin,
        check=True,
        capture_output=True,
        text=True,
        env=os.environ | IDENTITY,
    ).stdout.strip()


def _map_text(commit: str, recorded: str, version: int = 1, test: str = "") -> str:
    """A map at *commit* in which one test ran `src/calc.py`."""
    files = {"src/calc.py": [test or "cli/tests/test_calc.py"]}
    payload = {"version": version, "commit": commit, "recorded": recorded}
    return json.dumps(payload | {"files": files}, indent=1) + "\n"


def _failures_text(commit: str) -> str:
    """A failures file at *commit* naming no failing test."""
    payload = {"version": 1, "commit": commit, "failed": [], "previous": None}
    return json.dumps(payload | {"new": []}, indent=1) + "\n"


@pytest.fixture
def shared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A remote with one commit on main, the clone that publishes from it, and a
    fresh clone of it with no map, the working directory."""
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    source = tmp_path / "source"
    _git(tmp_path, "clone", "-q", str(remote), str(source))
    (source / "README.md").write_text("main\n")
    _git(source, "add", ".")
    _git(source, "commit", "-qm", "main")
    _git(source, "push", "-q", "origin", "HEAD:main")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(remote), str(clone))
    for name, value in IDENTITY.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(clone)
    return SimpleNamespace(
        remote=remote,
        source=source,
        clone=clone,
        commit=_git(source, "rev-parse", "HEAD"),
        published=source / ".git" / coverage_map.MAP_NAME,
        installed=clone / ".git" / coverage_map.MAP_NAME,
    )


def _publish(shared: SimpleNamespace, recorded: str) -> None:
    """Record a map at main's commit in the publishing clone and publish it."""
    shared.published.write_text(_map_text(shared.commit, recorded))
    failures = shared.published.with_name(coverage_map.FAILURES_NAME)
    failures.write_text(_failures_text(shared.commit))
    with pytest.MonkeyPatch.context() as here:
        here.chdir(shared.source)
        assert coverage_map.publish("origin", shared.published) == 0


def _publish_raw(
    shared: SimpleNamespace, map_text: str, failures_text: str = ""
) -> None:
    """Publish *map_text* and *failures_text* (main's by default) as they are, past
    the checks `publish` makes."""
    rows = ""
    for name, text in (
        (coverage_map.MAP_NAME, map_text),
        (coverage_map.FAILURES_NAME, failures_text or _failures_text(shared.commit)),
    ):
        blob = _git(shared.source, "hash-object", "-w", "--stdin", stdin=text)
        rows += f"100644 blob {blob}\t{name}\n"
    tree = _git(shared.source, "mktree", stdin=rows)
    commit = _git(shared.source, "commit-tree", tree, "-m", "raw")
    _git(shared.source, "push", "-qf", "origin", f"{commit}:refs/heads/ge-coverage-map")


def test_a_publish_replaces_the_branch_with_one_orphan_commit(
    shared: SimpleNamespace,
) -> None:
    """Each publish is one parentless commit holding the map and its failures file,
    naming the commit it maps, so the branch never grows and main never moves."""
    main = _git(shared.remote, "rev-parse", "main")
    _publish(shared, "2026-11-04T03:00:00+00:00")
    _publish(shared, "2026-11-05T03:00:00+00:00")
    branch = "refs/heads/ge-coverage-map"
    assert _git(shared.remote, "rev-list", "--count", branch) == "1"
    assert _git(shared.remote, "ls-tree", "--name-only", branch).split() == [
        "ge-coverage-map-failures.json",
        "ge-coverage-map.json",
    ]
    assert shared.commit in _git(shared.remote, "log", "-1", "--format=%s", branch)
    shown = _git(shared.remote, "show", f"{branch}:ge-coverage-map.json")
    assert json.loads(shown)["recorded"] == "2026-11-05T03:00:00+00:00"
    assert _git(shared.remote, "rev-parse", "main") == main


def test_nothing_is_published_without_a_recorded_map(shared: SimpleNamespace) -> None:
    """A clone that never recorded, or recorded no failures file, publishes nothing."""
    assert coverage_map.publish("origin", shared.installed) == 1
    shared.installed.write_text(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    assert coverage_map.publish("origin", shared.installed) == 1
    assert not _git(shared.remote, "branch", "--list", "ge-coverage-map")


def test_a_clone_without_a_map_installs_the_published_one(
    shared: SimpleNamespace,
) -> None:
    """A clone that never recorded takes the published map and its failures file as
    they were published, then asks again only after an hour."""
    _publish(shared, "2026-11-04T03:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said
    assert shared.installed.read_text() == shared.published.read_text()
    failures = shared.installed.with_name(coverage_map.FAILURES_NAME)
    assert failures.read_text() == _failures_text(shared.commit)
    _publish(shared, "2026-11-05T03:00:00+00:00")
    assert coverage_map.refresh("origin", shared.installed) is None
    assert "2026-11-04" in shared.installed.read_text()


def test_a_map_older_than_the_published_one_is_replaced_after_an_hour(
    shared: SimpleNamespace,
) -> None:
    """A clone's own map gives way to a newer published one at the next hourly ask,
    and a newer map of its own is kept."""
    shared.installed.write_text(_map_text(shared.commit, "2026-11-03T03:00:00+00:00"))
    shared.installed.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    checked = shared.installed.with_name(coverage_map.CHECKED_NAME)
    checked.touch()
    _publish(shared, "2026-11-04T03:00:00+00:00")
    assert coverage_map.refresh("origin", shared.installed) is None
    assert "2026-11-03" in shared.installed.read_text()
    hours_ago = checked.stat().st_mtime - 2 * 3600
    os.utime(checked, (hours_ago, hours_ago))
    assert coverage_map.refresh("origin", shared.installed)
    assert "2026-11-04" in shared.installed.read_text()
    shared.installed.write_text(_map_text(shared.commit, "2026-11-05T03:00:00+00:00"))
    checked.unlink()
    assert coverage_map.refresh("origin", shared.installed) is None
    assert "2026-11-05" in shared.installed.read_text()


def test_a_map_that_cannot_be_installed_never_stops_the_push(
    shared: SimpleNamespace,
) -> None:
    """A git directory that refuses the files gets a note, not an error that would
    fail the collect step and with it the push."""
    _publish(shared, "2026-11-04T03:00:00+00:00")
    name = f"{coverage_map.FAILURES_NAME}.{os.getpid()}"
    shared.installed.with_name(name).mkdir()
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "could not use the published map" in said
    assert not shared.installed.exists()


def test_an_unreachable_remote_leaves_the_clone_on_its_own_map(
    shared: SimpleNamespace,
) -> None:
    """Offline, the gate says why and goes on with whatever map the clone has."""
    _git(shared.clone, "remote", "set-url", "origin", str(shared.clone / "gone.git"))
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "could not fetch the published map" in said
    assert not shared.installed.exists()


def test_a_remote_that_does_not_answer_is_given_up_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung fetch ends at its timeout rather than holding the push."""

    def hangs(command: list[str], seconds: float, **options: Any) -> None:
        """Stand in for a fetch that never answers."""
        raise subprocess.TimeoutExpired(command, seconds)

    monkeypatch.setattr(coverage_map, "_run_ended", hangs)
    said = coverage_map._fetch("origin")
    assert said == f"origin did not answer within {coverage_map.FETCH_SECONDS} s"


def test_a_git_past_its_time_gets_sigterm_so_it_can_drop_its_locks(
    tmp_path: Path,
) -> None:
    """A fetch or push past its bound gets SIGTERM, which git catches to remove its
    lock files, not the SIGKILL that would leave them for every later fetch."""
    cleaned = tmp_path / "cleaned"
    script = f"trap 'touch {cleaned}; exit 143' TERM; while :; do sleep 0.1; done"
    with pytest.raises(subprocess.TimeoutExpired):
        coverage_map._run_ended(["sh", "-c", script], 0.5)
    assert cleaned.exists(), "it was killed before it could clean up"


def test_a_remote_that_publishes_no_map_says_nothing(shared: SimpleNamespace) -> None:
    """Before the first publish there is nothing to fetch and nothing to report."""
    assert coverage_map.refresh("origin", shared.installed) is None
    assert not shared.installed.exists()


#: Published pairs the gate must refuse, each as a change to a good map or failures.
UNUSABLE = {
    "version": ({"version": 2}, {}),
    "option": ({"commit": "--output=/x"}, {}),
    "parent": ({"files": {"src/calc.py": ["../outside/test_x.py"]}}, {}),
    "absolute": ({"files": {"src/calc.py": ["/abs/test_x.py"]}}, {}),
    "object": ({"files": {"src/calc.py": {"cli/tests/test_calc.py": 1}}}, {}),
    "not-a-test": ({"files": {"src/calc.py": ["scripts/run.py"]}}, {}),
    "outside-tests": ({"files": {"src/calc.py": ["cli/test_calc.py"]}}, {}),
    "no-readers": ({"files": {"src/calc.py": []}}, {}),
    "empty": ({"files": {}}, {}),
    "naive": ({"recorded": "2026-11-04T03:00:00"}, {}),
    "future": ({"recorded": "2999-01-01T00:00:00+00:00"}, {}),
    "zone-overflow": ({"recorded": "0001-01-01T00:00:00+23:59"}, {}),
    "unpaired": ({}, {"commit": "c" * 40}),
    "failures": ({}, {"failed": "t.py::x"}),
    "no-fields": ({}, {"commit": None}),
}


@pytest.mark.parametrize("case", sorted(UNUSABLE))
def test_a_published_map_that_is_not_usable_is_ignored(
    shared: SimpleNamespace, case: str
) -> None:
    """Each pair in `UNUSABLE` (a bad format, commit, path, list, time or failures
    file) is refused, and the clone keeps its own map."""
    in_map, in_failures = UNUSABLE[case]
    good = json.loads(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    failures = json.loads(_failures_text(shared.commit))
    _publish_raw(
        shared,
        json.dumps(good | in_map, indent=1) + "\n",
        json.dumps(failures | in_failures, indent=1) + "\n",
    )
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "is not a usable one; ignored" in said
    assert not shared.installed.exists()


def test_files_that_are_not_utf8_are_no_map_and_never_stop_the_push(
    shared: SimpleNamespace,
) -> None:
    """A damaged local pair reads as none, so the published one replaces it, and a
    damaged published pair is a note rather than an error."""
    shared.installed.write_bytes(b"\xff\xfe{")
    shared.installed.with_name(coverage_map.FAILURES_NAME).write_bytes(b"\xff")
    assert coverage_map.load(shared.installed) is None
    assert coverage_map.load_failures(shared.installed) is None
    _publish(shared, "2026-11-04T03:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said
    bad = shared.source / "bad.json"
    bad.write_bytes(b"\xff\xfe{")
    rows = f"100644 blob {_git(shared.source, 'hash-object', '-w', str(bad))}\t"
    rows += f"{coverage_map.MAP_NAME}\n"
    tree = _git(shared.source, "mktree", stdin=rows)
    commit = _git(shared.source, "commit-tree", tree, "-m", "raw")
    _git(shared.source, "push", "-qf", "origin", f"{commit}:refs/heads/ge-coverage-map")
    shared.installed.with_name(coverage_map.CHECKED_NAME).unlink()
    shared.installed.unlink()
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "is not a usable one; ignored" in said


def test_a_map_that_cannot_go_in_puts_the_old_failures_back(
    shared: SimpleNamespace,
) -> None:
    """When the map cannot replace the clone's, the failures file it came with is
    taken back out, so the clone never holds two recordings' halves."""
    old = _failures_text("d" * 40)
    failures = shared.installed.with_name(coverage_map.FAILURES_NAME)
    failures.write_text(old)
    shared.installed.mkdir()
    _publish(shared, "2026-11-04T03:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "could not use the published map" in said
    assert failures.read_text() == old
    assert not list(failures.parent.glob("ge-coverage-map*.json.*")), "a temporary"


def test_a_publish_waits_for_a_recording_still_running_and_sends_its_map(
    shared: SimpleNamespace,
) -> None:
    """A publish that finds the recording lock held waits, then publishes the map that
    recording wrote, not the one before it."""
    shared.published.write_text(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    failures = shared.published.with_name(coverage_map.FAILURES_NAME)
    failures.write_text(_failures_text(shared.commit))
    lock = os.open(shared.published.with_suffix(".lock"), os.O_CREAT | os.O_RDWR)
    fcntl.flock(lock, fcntl.LOCK_EX)
    codes: list[int] = []
    reached = threading.Event()

    def flock(descriptor: int, operation: int) -> None:
        """Say the publish has reached the lock, then wait for it as `flock` does."""
        reached.set()
        fcntl.flock(descriptor, operation)

    with pytest.MonkeyPatch.context() as here:
        here.chdir(shared.source)
        locks = SimpleNamespace(flock=flock, LOCK_EX=fcntl.LOCK_EX)
        here.setattr(coverage_map, "fcntl", locks)
        publishing = threading.Thread(
            target=lambda: codes.append(
                coverage_map.publish("origin", shared.published)
            )
        )
        publishing.start()
        assert reached.wait(10), "the publish never asked for the lock"
        publishing.join(timeout=0.5)
        assert publishing.is_alive() and not codes, "it published past the lock"
        shared.published.write_text(
            _map_text(shared.commit, "2026-11-05T03:00:00+00:00")
        )
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)
        publishing.join(timeout=30)
    assert codes == [0]
    shown = _git(shared.remote, "show", "ge-coverage-map:ge-coverage-map.json")
    assert "2026-11-05" in shown


def test_a_published_map_too_deep_or_too_heavy_is_ignored(
    shared: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """JSON nested past Python's recursion limit, or a blob over `MAX_BYTES`, is an
    unusable map and a note, never an error that stops the push."""
    deep = "[" * 100_000 + "]" * 100_000
    _publish_raw(shared, deep, deep)
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "is not a usable one; ignored" in said
    _publish(shared, "2026-11-04T03:00:00+00:00")
    monkeypatch.setattr(coverage_map, "MAX_BYTES", 100)
    shared.installed.with_name(coverage_map.CHECKED_NAME).unlink()
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "is not a usable one; ignored" in said
    assert not shared.installed.exists()


def test_a_check_dated_ahead_of_the_clock_does_not_hold_the_next_one_back(
    shared: SimpleNamespace,
) -> None:
    """A mark left in the future, as after the clock is set back, is not taken as a
    recent ask, so the newer published map still comes in."""
    shared.installed.write_text(_map_text(shared.commit, "2026-11-03T03:00:00+00:00"))
    shared.installed.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    checked = shared.installed.with_name(coverage_map.CHECKED_NAME)
    checked.touch()
    tomorrow = time.time() + 86_400
    os.utime(checked, (tomorrow, tomorrow))
    _publish(shared, "2026-11-04T03:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said


def test_a_night_that_finds_the_map_busy_waits_then_decides(
    shared: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An install or publish holding this clone's map lock delays the night's
    recording rather than skipping it; once the lock is free, the night decides."""
    monkeypatch.chdir(shared.source)
    monkeypatch.setattr(coverage_map, "map_path", lambda: shared.published)
    ran: list[str] = []

    def record_commit(commit: str, destination: Path) -> int:
        """Note which commit the night recorded."""
        ran.append(commit)
        return 0

    monkeypatch.setattr(coverage_map, "_record_commit", record_commit)
    lock = os.open(shared.published.with_suffix(".lock"), os.O_CREAT | os.O_RDWR)
    fcntl.flock(lock, fcntl.LOCK_EX)
    waiting = threading.Event()

    def flock(descriptor: int, operation: int) -> None:
        """Say when the night waits for the lock, then lock as `flock` does."""
        if not operation & fcntl.LOCK_NB:
            waiting.set()
        fcntl.flock(descriptor, operation)

    locks = SimpleNamespace(flock=flock, LOCK_EX=fcntl.LOCK_EX, LOCK_NB=fcntl.LOCK_NB)
    monkeypatch.setattr(coverage_map, "fcntl", locks)
    codes: list[int] = []
    night = threading.Thread(
        target=lambda: codes.append(coverage_map.record("HEAD", if_changed=True))
    )
    night.start()
    try:
        assert waiting.wait(10), "the night skipped instead of waiting"
        assert not codes and not ran
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)
        night.join(timeout=30)
    assert codes == [0] and ran == [shared.commit]


def test_a_plain_recording_that_finds_the_map_busy_records_nothing(
    shared: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Only the night waits for the lock: `make coverage-map` beside a running
    recording says so and stops, rather than wait hours and record it again."""
    monkeypatch.chdir(shared.source)
    monkeypatch.setattr(coverage_map, "map_path", lambda: shared.published)
    monkeypatch.setattr(coverage_map, "_record_commit", lambda *_: pytest.fail("ran"))
    lock = os.open(shared.published.with_suffix(".lock"), os.O_CREAT | os.O_RDWR)
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        assert coverage_map.record("HEAD") == 0
    finally:
        os.close(lock)
    assert "busy; nothing recorded" in capsys.readouterr().out


def test_a_publish_that_lost_a_race_leaves_the_newer_map_there(
    shared: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two publishers that both found the remote older: the later push is leased on
    the map it compared, so it never replaces one pushed in between."""
    _publish(shared, "2026-11-04T03:00:00+00:00")
    fetch = coverage_map._fetch

    def fetch_then_race(remote: str) -> str | None:
        """Fetch, then let another publisher push its map before this one pushes."""
        fetched = fetch(remote)
        _publish_raw(shared, _map_text(shared.commit, "2026-11-05T04:00:00+00:00"))
        return fetched

    shared.published.write_text(_map_text(shared.commit, "2026-11-05T03:00:00+00:00"))
    monkeypatch.setattr(coverage_map, "_fetch", fetch_then_race)
    monkeypatch.chdir(shared.source)
    assert coverage_map.publish("origin", shared.published) == 1
    assert "refused the map" in capsys.readouterr().err
    there = _git(shared.remote, "show", f"ge-coverage-map:{coverage_map.MAP_NAME}")
    assert json.loads(there)["recorded"] == "2026-11-05T04:00:00+00:00"


def test_a_clone_whose_map_names_no_test_asks_at_every_push(
    shared: SimpleNamespace,
) -> None:
    """An empty map selects nothing, so it counts as none: a fresh hourly mark does not
    hold the published map back."""
    empty = json.loads(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    shared.installed.write_text(json.dumps(empty | {"files": {}}))
    shared.installed.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    shared.installed.with_name(coverage_map.CHECKED_NAME).touch()
    _publish(shared, "2026-11-04T04:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said


def test_a_local_map_dated_past_the_clock_gives_way_to_the_published(
    shared: SimpleNamespace,
) -> None:
    """A map this clone wrote while its clock ran ahead is one no clone takes, so the
    published map replaces it instead of waiting for the clock to catch up."""
    _replace(shared.installed, _map_text(shared.commit, _later(days=365)))
    shared.installed.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    _publish(shared, "2026-11-04T03:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said


def test_a_clone_takes_the_map_only_from_its_map_remote(
    shared: SimpleNamespace,
) -> None:
    """A push to a fork never installs the fork's map: the map remote is the clone's
    `ge.coverageMapRemote`, else `origin`."""
    assert coverage_map.map_remote() == "origin"
    _git(shared.clone, "config", coverage_map.REMOTE_SETTING, "upstream")
    assert coverage_map.map_remote() == "upstream"


def test_a_publish_goes_where_clones_read_unless_named(
    shared: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`publish` with no `--remote` pushes to the map remote clones fetch from, so a
    clone whose `origin` is a fork never publishes where no clone looks."""
    sent: list[str] = []
    monkeypatch.setattr(coverage_map, "publish", lambda remote, _: sent.append(remote))
    _git(shared.clone, "config", coverage_map.REMOTE_SETTING, "upstream")
    for argv in (["publish"], ["publish", "--remote", "elsewhere"]):
        monkeypatch.setattr(sys, "argv", ["coverage_map.py", *argv])
        coverage_map.main()
    assert sent == ["upstream", "elsewhere"]


def test_a_night_with_main_unchanged_records_and_publishes_nothing(
    shared: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When this clone's map already covers main, `record --if-changed` records
    nothing, and a publish of a map the remote holds pushes nothing."""
    monkeypatch.chdir(shared.source)
    monkeypatch.setattr(coverage_map, "map_path", lambda: shared.published)
    monkeypatch.setattr(coverage_map, "_record_commit", lambda *a: pytest.fail("ran"))
    _publish(shared, "2026-11-04T03:00:00+00:00")
    assert coverage_map.record("HEAD", if_changed=True) == 0
    assert "nothing to record" in capsys.readouterr().out
    before = _git(shared.remote, "rev-parse", "ge-coverage-map")
    assert coverage_map.publish("origin", shared.published) == 0
    assert "already holds this map" in capsys.readouterr().out
    assert _git(shared.remote, "rev-parse", "ge-coverage-map") == before


@pytest.mark.parametrize(
    "left", ["no failures file", "the last recording's failures", "main moved on"]
)
def test_a_night_without_a_publishable_pair_of_main_records_again(
    shared: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    """A recording stopped between its map and its failures file left no pair to
    publish, and neither does a pair of an older main: the next night records main."""
    monkeypatch.chdir(shared.source)
    monkeypatch.setattr(coverage_map, "map_path", lambda: shared.published)
    ran: list[str] = []

    def record_commit(commit: str, destination: Path) -> int:
        """Note which commit the night recorded."""
        ran.append(commit)
        return 0

    monkeypatch.setattr(coverage_map, "_record_commit", record_commit)
    shared.published.write_text(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    failures = shared.published.with_name(coverage_map.FAILURES_NAME)
    if left == "the last recording's failures":
        failures.write_text(_failures_text("a" * 40))
    if left == "main moved on":
        failures.write_text(_failures_text(shared.commit))
        (shared.source / "NEXT.md").write_text("next\n")
        _git(shared.source, "add", ".")
        _git(shared.source, "commit", "-qm", "next")
    assert coverage_map.record("HEAD", if_changed=True) == 0
    assert ran == [_git(shared.source, "rev-parse", "HEAD")]


def _later(**delta: float) -> str:
    """This clock's time plus *delta*, as a map records it."""
    return (datetime.now(UTC) + timedelta(**delta)).isoformat(timespec="seconds")


@pytest.mark.parametrize("remote", ["dated a month ahead", "empty"])
def test_a_remote_map_no_clone_takes_never_holds_a_healthy_one_back(
    shared: SimpleNamespace, remote: str
) -> None:
    """A remote map dated past this clock's skew, or naming no test, is one every
    clone refuses, so tonight's map replaces it rather than waiting behind it."""
    text = _map_text(shared.commit, _later(days=30))
    if remote == "empty":
        text = json.dumps(
            json.loads(_map_text(shared.commit, _later(minutes=1))) | {"files": {}}
        )
    _publish_raw(shared, text)
    _publish(shared, "2026-11-05T03:00:00+00:00")
    there = _git(shared.remote, "show", f"ge-coverage-map:{coverage_map.MAP_NAME}")
    assert json.loads(there)["recorded"] == "2026-11-05T03:00:00+00:00"


def test_a_map_dated_ahead_of_this_clock_is_never_published(
    shared: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every clone would refuse a map dated past this clock's skew, so the night that
    wrote one with its clock ahead sends nothing rather than replace a usable map."""
    shared.published.write_text(_map_text(shared.commit, _later(days=1)))
    failures = shared.published.with_name(coverage_map.FAILURES_NAME)
    failures.write_text(_failures_text(shared.commit))
    monkeypatch.chdir(shared.source)
    assert coverage_map.publish("origin", shared.published) == 1
    assert "dated by this clock" in capsys.readouterr().err
    branches = _git(shared.remote, "branch", "--list", "ge-coverage-map")
    assert branches == ""


def _replace(path: Path, text: str) -> None:
    """Write *text* over *path* in one rename, as the map's writers do."""
    staged = path.with_name(f"{path.name}.new")
    staged.write_text(text)
    staged.replace(path)


def test_a_clone_keeps_the_newest_maps_a_newer_one_replaced(tmp_path: Path) -> None:
    """Each map replaced is kept under its recording time and commit, the newest
    `KEEP` of them, so the oldest go first."""
    destination = tmp_path / coverage_map.MAP_NAME
    for night in range(coverage_map.KEEP + 2):
        recorded = f"2026-10-{night + 1:02d}T03:00:00+00:00"
        _replace(destination, _map_text(f"{night:040x}", recorded))
        coverage_map._retire(destination)
    kept = sorted(path.name for path in (tmp_path / coverage_map.KEPT_NAME).iterdir())
    assert len(kept) == coverage_map.KEEP
    assert kept[0] == f"20261003T030000Z-{2:040x}.json"
    assert kept[-1] == f"20261010T030000Z-{9:040x}.json"


def test_a_branch_selects_through_the_newest_map_in_its_own_history(
    tmp_path: Path,
) -> None:
    """A branch that parted from main before the newest map's commit selects through
    an older kept map it holds, never the newer one; with none in its history, none."""
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    commits = []
    for name in ("first", "second", "third"):
        (repo / name).write_text(f"{name}\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", name)
        commits.append(_git(repo, "rev-parse", "HEAD"))
    destination = repo / ".git" / coverage_map.MAP_NAME
    _replace(destination, _map_text(commits[1], "2026-11-03T03:00:00+00:00"))
    coverage_map._retire(destination)
    _replace(destination, _map_text(commits[2], "2026-11-04T03:00:00+00:00"))
    assert (newest := coverage_map.applicable(destination, repo)) is not None
    assert newest.commit == commits[2]
    for branch, start in (("behind", commits[1]), ("older", commits[0])):
        _git(repo, "checkout", "-q", "-b", branch, start)
        (repo / branch).write_text(f"{branch}\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", branch)
    _git(repo, "checkout", "-q", "behind")
    assert (kept := coverage_map.applicable(destination, repo)) is not None
    assert kept.commit == commits[1]
    _git(repo, "checkout", "-q", "older")
    assert coverage_map.applicable(destination, repo) is None


def test_an_install_keeps_the_map_it_replaces(shared: SimpleNamespace) -> None:
    """The clone's own map stays usable for its older branches after the published
    one replaces it."""
    _replace(shared.installed, _map_text(shared.commit, "2026-11-03T03:00:00+00:00"))
    shared.installed.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    _publish(shared, "2026-11-04T03:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said
    kept = list((shared.clone / ".git" / coverage_map.KEPT_NAME).iterdir())
    assert [path.name for path in kept] == [f"20261103T030000Z-{shared.commit}.json"]
    assert json.loads(kept[0].read_text())["recorded"] == "2026-11-03T03:00:00+00:00"


def test_an_older_or_oversized_map_is_never_published(
    shared: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone whose map is older than the published one leaves it there, and a map
    over `MAX_BYTES`, which every reader would refuse, is not sent."""
    _publish(shared, "2026-11-05T03:00:00+00:00")
    before = _git(shared.remote, "rev-parse", "ge-coverage-map")
    _publish(shared, "2026-11-04T03:00:00+00:00")
    assert _git(shared.remote, "rev-parse", "ge-coverage-map") == before
    monkeypatch.setattr(coverage_map, "MAX_BYTES", 100)
    shared.published.write_text(_map_text(shared.commit, "2026-11-06T03:00:00+00:00"))
    monkeypatch.chdir(shared.source)
    assert coverage_map.publish("origin", shared.published) == 1
    assert _git(shared.remote, "rev-parse", "ge-coverage-map") == before


def test_an_empty_map_never_replaces_the_published_one(
    shared: SimpleNamespace,
) -> None:
    """A recording that mapped nothing publishes nothing, and the branch keeps the
    last map that did."""
    _publish(shared, "2026-11-04T03:00:00+00:00")
    before = _git(shared.remote, "rev-parse", "ge-coverage-map")
    empty = json.loads(_map_text(shared.commit, "2026-11-05T03:00:00+00:00"))
    shared.published.write_text(json.dumps(empty | {"files": {}}))
    with pytest.MonkeyPatch.context() as here:
        here.chdir(shared.source)
        assert coverage_map.publish("origin", shared.published) == 1
    assert _git(shared.remote, "rev-parse", "ge-coverage-map") == before


def test_a_recording_running_here_holds_the_published_map_back(
    shared: SimpleNamespace,
) -> None:
    """While this clone records its own pair, the published one is not swapped in
    beside it, and the next push after the recording takes it."""
    _publish(shared, "2026-11-04T03:00:00+00:00")
    lock = os.open(shared.installed.with_suffix(".lock"), os.O_CREAT | os.O_RDWR)
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        said = coverage_map.refresh("origin", shared.installed)
        assert said and "this clone's map is being written" in said
        assert not shared.installed.exists()
    finally:
        os.close(lock)
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said


def test_a_recording_that_ends_while_a_push_fetches_keeps_its_map(
    shared: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clone's map is read again under the lock, so a recording that finished
    after the first read is not overwritten by an older published one."""
    _publish(shared, "2026-11-04T03:00:00+00:00")
    newer = _map_text(shared.commit, "2026-11-05T03:00:00+00:00")
    reads: list[Path] = []
    real = coverage_map.load

    def load(path: Path) -> coverage_map.CoverageMap | None:
        """Find no map at first, then the one a recording just wrote."""
        reads.append(path)
        if len(reads) == 1:
            return None
        path.write_text(newer)
        return real(path)

    monkeypatch.setattr(coverage_map, "load", load)
    assert coverage_map.refresh("origin", shared.installed) is None
    assert shared.installed.read_text() == newer


def test_a_remote_named_like_an_option_runs_nothing(
    shared: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A remote name git could read as `--upload-pack` reaches it only as a name."""
    marker = tmp_path / "ran"
    said = coverage_map._fetch(f"--upload-pack=touch {marker}")
    assert said and not marker.exists()
    published = tmp_path / "source" / ".git" / coverage_map.MAP_NAME
    published.write_text(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    published.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    remote = f"--receive-pack=touch {marker}"
    assert coverage_map.publish(remote, published) == 1  # its fetch refuses the name
    # Past the fetch, as for a first publish, the push refuses it too.
    monkeypatch.setattr(coverage_map, "_fetch", lambda remote: "")
    assert coverage_map.publish(remote, published) == 1
    assert not marker.exists()


def test_a_publish_that_cannot_read_the_remote_pushes_nothing(
    shared: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unable to see what the remote holds, a publish could overwrite a newer map, so
    it pushes nothing; a remote with no map yet takes the first one."""
    shared.published.write_text(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    shared.published.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    monkeypatch.chdir(shared.source)
    monkeypatch.setattr(coverage_map, "_fetch", lambda remote: "origin did not answer")
    assert coverage_map.publish("origin", shared.published) == 1
    assert not _git(shared.remote, "branch", "--list", "ge-coverage-map")
    monkeypatch.setattr(coverage_map, "_fetch", lambda remote: "")
    assert coverage_map.publish("origin", shared.published) == 0
    assert _git(shared.remote, "branch", "--list", "ge-coverage-map")


def test_a_publish_whose_push_hangs_fails_at_its_timeout(
    shared: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A remote that stalls ends the publish within its bound, not the unit's 8 h."""
    shared.published.write_text(_map_text(shared.commit, "2026-11-04T03:00:00+00:00"))
    shared.published.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    real = coverage_map._run_ended

    def stalls(command: list[str], seconds: float, **options: Any) -> Any:
        """Stand in for a push that never finishes; run the fetch as it is."""
        # Both run with git's hooks off, so no hook main merged runs with credentials.
        assert command[:3] == list(coverage_map.NO_HOOKS)
        if command[3] == "push":
            assert seconds == coverage_map.PUSH_SECONDS
            raise subprocess.TimeoutExpired(command, seconds)
        return real(command, seconds, **options)

    monkeypatch.setattr(coverage_map, "_run_ended", stalls)
    monkeypatch.chdir(shared.source)
    assert coverage_map.publish("origin", shared.published) == 1
    assert "took over 300 s" in capsys.readouterr().err


def test_a_clone_that_fetches_main_takes_the_map_at_its_next_push(
    shared: SimpleNamespace,
) -> None:
    """A map of a commit the clone lacks is asked for again at the next push, not an
    hour later, so fetching main is all it takes to use it."""
    shared.installed.write_text(_map_text(shared.commit, "2026-11-03T03:00:00+00:00"))
    shared.installed.with_name(coverage_map.FAILURES_NAME).write_text(
        _failures_text(shared.commit)
    )
    (shared.source / "NEXT.md").write_text("next\n")
    _git(shared.source, "add", ".")
    _git(shared.source, "commit", "-qm", "next")
    _git(shared.source, "push", "-q", "origin", "HEAD:main")
    shared.commit = _git(shared.source, "rev-parse", "HEAD")
    _publish(shared, "2026-11-04T03:00:00+00:00")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "which this clone lacks" in said
    _git(shared.clone, "fetch", "-q", "origin", "main")
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "installed the published map" in said


def test_a_published_map_at_a_commit_the_clone_lacks_is_not_installed(
    shared: SimpleNamespace,
) -> None:
    """A map of a commit this clone has not fetched cannot choose its tests, so it
    waits until a fetch of main brings that commit."""
    when = "2026-11-04T03:00:00+00:00"
    _publish_raw(shared, _map_text("b" * 40, when), _failures_text("b" * 40))
    said = coverage_map.refresh("origin", shared.installed)
    assert said and "which this clone lacks" in said
    assert not shared.installed.exists()


@pytest.mark.parametrize(
    ("branch", "parented", "names", "status"),
    [
        ("ge-coverage-map", False, (), 0),
        ("ge-coverage-map", True, (), 1),
        ("ge-coverage-map", False, ("run.py",), 1),
        ("ge-coverage-map", False, ("folders",), 1),
        ("ge-coverage-map", False, ("spaced",), 1),
        ("ge-coverage-map", False, ("executable",), 1),
        ("feature", False, (), 1),
    ],
    ids=[
        *("map", "map-with-history", "map-with-code", "map-of-folders"),
        *("map-name-with-a-suffix", "map-of-executables", "branch"),
    ],
)
def test_the_hook_lets_the_published_map_through_unchecked(
    tmp_path: Path,
    branch: str,
    parented: bool,
    names: tuple[str, ...],
    status: int,
) -> None:
    """A parentless commit of the two map files pushed as the map branch, as publish
    makes, skips the receipt, base and tests; anything else on any branch does not."""
    tooling = tmp_path / "tooling"
    (tooling / "scripts").mkdir(parents=True)
    (tooling / ".githooks").mkdir()
    hook = tooling / ".githooks" / "pre-push"
    hook.write_bytes((REPO / ".githooks" / "pre-push").read_bytes())
    hook.chmod(0o755)
    calls = tmp_path / "calls"
    for name in ("review_receipt.py", "run_touched_tests.py"):
        stub = f"import sys\nopen({str(calls)!r}, 'a').write({name!r} + '\\n')\n"
        (tooling / "scripts" / name).write_text(stub + "sys.exit(1)\n")
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", str(repo))
    blob = _git(repo, "hash-object", "-w", "--stdin", stdin="{}\n")
    entry = f"100644 blob {blob}"
    if names == ("folders",):
        # Folders named as the map's two files, each holding anything at all.
        entry = f"040000 tree {_git(repo, 'mktree', stdin=f'{entry}\trun.py\n')}"
        names = ()
    map_names = [coverage_map.MAP_NAME, coverage_map.FAILURES_NAME]
    if names == ("spaced",):
        # Read by whitespace, this name is the map's.
        map_names[0] += " extra"
    elif names == ("executable",):
        entry = f"100755 blob {blob}"
    names = tuple(name for name in names if name not in ("spaced", "executable"))
    rows = "".join(f"{entry}\t{name}\n" for name in map_names)
    rows += "".join(f"100644 blob {blob}\t{name}\n" for name in names)
    tree = _git(repo, "mktree", stdin=rows)
    head = _git(repo, "commit-tree", tree, "-m", "map")
    if parented:
        head = _git(repo, "commit-tree", tree, "-p", head, "-m", "again")
    result = subprocess.run(
        [str(hook), "origin", "unused"],
        cwd=repo,
        input=f"refs/heads/{branch} {head} refs/heads/{branch} {'0' * 40}\n",
        capture_output=True,
        text=True,
        env=os.environ | {"GE_PRE_PUSH_FULL": "0"},
    )
    assert result.returncode == status, result.stderr
    called = calls.read_text().split() if calls.exists() else []
    assert ("review_receipt.py" in called) is bool(status)


#: Beast's nightly units, and the worktree the runbook installs for them.
UNITS = REPO / "infra/beast"
NIGHTLY = "%h/Projects/general-environments/.worktrees/coverage-map-nightly"


def _unit(name: str) -> list[str]:
    """The lines of beast's unit file *name*."""
    return (UNITS / name).read_text().splitlines()


def test_beast_records_main_s_map_each_night_then_publishes_it() -> None:
    """The record unit resets the nightly worktree to `origin/main` and records; the
    publish unit runs once it succeeds and only publishes; the timer starts them."""
    record, publish = (
        _unit("ge-coverage-map-record.service"),
        _unit("ge-coverage-map-publish.service"),
    )
    assert [line for line in record if line.startswith("Exec")] == [
        "ExecStartPre=+/bin/sh -c 'for wait in 0 30 60 120; do sleep $$wait; "
        "timeout 60 git -c core.hooksPath=/dev/null fetch --quiet origin main "
        "&& exit 0; done; exit 1'",
        "ExecStartPre=/usr/bin/git -c core.hooksPath=/dev/null checkout --quiet "
        "--detach --force origin/main",
        "ExecStartPre=+%h/.local/bin/uv sync --frozen --quiet --no-install-workspace",
        "ExecStart=%h/.local/bin/uv run --frozen python scripts/coverage_map.py record "
        "--if-changed",
    ]
    # No git step runs a hook main merged, the credentialed `+` fetch above all.
    for line in record:
        if line.startswith("ExecStartPre=") and "git " in line:
            assert "git -c core.hooksPath=/dev/null " in line, line
    assert [line for line in publish if line.startswith("Exec")] == [
        "ExecStart=%h/.local/bin/uv run --frozen --no-sync python "
        "scripts/coverage_map.py publish",
    ]
    ordered = {"Requires=ge-coverage-map-record.service"}
    assert ordered | {"After=ge-coverage-map-record.service"} <= set(publish)
    # Both run in the worktree the runbook's install block creates.
    for unit in (record, publish):
        assert f"WorkingDirectory={NIGHTLY}" in unit
    runbook = (REPO / "okf/runbooks/pre-push-reviews.md").read_text()
    assert "git worktree add --detach .worktrees/coverage-map-nightly" in runbook
    timer = _unit("ge-coverage-map.timer")
    assert {"Unit=ge-coverage-map-publish.service", "Persistent=true"} <= set(timer)
    assert any(line.startswith("OnCalendar=") for line in timer)


def test_the_nightly_recording_cannot_read_github_credentials(tmp_path: Path) -> None:
    """main's tests run with gh's config, SSH keys, git's stored credentials and gh
    itself hidden: a user unit given the record unit's own line cannot read them."""
    [hidden] = [
        line.removeprefix("InaccessiblePaths=")
        for line in _unit("ge-coverage-map-record.service")
        if line.startswith("InaccessiblePaths=")
    ]
    wanted = {"-%h/.config/gh", "-%h/.ssh", "-%h/.git-credentials", "-/usr/bin/gh"}
    assert set(hidden.split()) == wanted
    if platform.system() != "Linux" or shutil.which("systemd-run") is None:
        pytest.skip("needs a Linux user manager")
    home = tmp_path / "home"
    secrets = [home / ".config/gh/hosts.yml", home / ".ssh/id_ed25519"]
    for secret in secrets:
        secret.parent.mkdir(parents=True)
        secret.write_text("secret\n")
    probe = ["systemd-run", "--user", "--wait", "--pipe", "--quiet"]
    probe += ["-p", f"InaccessiblePaths={hidden.replace('%h', str(home))}", "--"]
    done = subprocess.run(
        [*probe, "cat", *map(str, secrets)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if "Permission denied" not in done.stderr and "secret" not in done.stdout:
        pytest.skip(f"no user manager ran the probe: {done.stderr.strip()}")
    assert "secret" not in done.stdout
    assert done.stderr.count("Permission denied") == len(secrets)
