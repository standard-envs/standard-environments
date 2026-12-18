"""scripts/prod_logs.py over a fake `gcloud logging read`, with entries shaped as
the main VM's gcplogs driver writes them (read back from Cloud Logging, 2026-09-29)."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import signal
import stat
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"


def _load():
    """Import a fresh copy of the collector for each test."""
    spec = importlib.util.spec_from_file_location("prod_logs", SCRIPTS / "prod_logs.py")
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _entry(insert_id: str, service: str, stamp: str, received: str, message: str):
    return {
        "insertId": insert_id,
        "jsonPayload": {
            "container": {
                "metadata": {"com.docker.compose.service": service},
                "name": f"/ge-{service}-1",
            },
            "instance": {"id": "2921662067449951943", "name": "ge-dev-main"},
            "message": message,
        },
        "logName": "projects/p/logs/gcplogs-docker-driver",
        "receiveTimestamp": received,
        "resource": {"type": "gce_instance"},
        "timestamp": stamp,
    }


class FakeLogging:
    """Cloud Logging's contract: receive-time bounds compared as instants, results
    ordered by event timestamp, at most `--limit` of them."""

    def __init__(self, mod, entries, fail: int = 0):
        """Record queries against the supplied entries after any simulated failures."""
        self.mod, self.entries, self.fail = mod, entries, fail
        self.queries: list[str] = []
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str:
        """Answer one gcloud read from the entries, keeping its full arguments."""
        if self.fail:
            self.fail -= 1
            raise subprocess.CalledProcessError(1, ["gcloud"], "", "token expired")
        self.calls.append(args)
        query = args[2]
        self.queries.append(query)
        after = self.mod.ns(query.split('receiveTimestamp>"')[1].split('"')[0])
        until = self.mod.ns(query.split('receiveTimestamp<="')[1].split('"')[0])
        limits = [int(a[8:]) for a in args if a.startswith("--limit=")]
        limit = limits[0] if limits else None  # gcloud: unset means unlimited
        hits = [
            e
            for e in self.entries
            if after < self.mod.ns(e["receiveTimestamp"]) <= until
        ]
        return json.dumps(
            sorted(hits, key=lambda e: self.mod.ns(e["timestamp"]))[:limit]
        )


NOON = "2026-09-29T20:00:00Z"


def _lines(path: Path) -> list[str]:
    return path.read_text().splitlines()


def test_each_service_gets_its_own_dated_file_like_the_dev_logs(tmp_path: Path) -> None:
    mod = _load()
    fake = FakeLogging(
        mod,
        [
            _entry("a", "api", "2026-09-29T19:34:54.6Z", "2026-09-29T19:34:55.6Z",
                   'INFO:     127.0.0.1:35500 - "GET /runs HTTP/1.1" 200 OK'),
            _entry("b", "worker", "2026-09-29T19:59:40.9Z", "2026-09-29T19:59:41.1Z",
                   "claimed job 1\n"),
        ],
    )  # fmt: skip

    cursor = mod.Cursor(mod.ns("2026-09-29T19:00:00Z"))
    while not mod.poll(fake, "p", "ge-dev-main", cursor, mod.ns(NOON), tmp_path):
        pass  # one read covers at most STEP

    api = (tmp_path / "prod-api-2026-09-29.log").read_text()
    assert api == (
        "2026-09-29T19:34:54.6Z "
        'INFO:     127.0.0.1:35500 - "GET /runs HTTP/1.1" 200 OK\n'
    )
    assert _lines(tmp_path / "prod-worker-2026-09-29.log") == [
        "2026-09-29T19:59:40.9Z claimed job 1"
    ]
    assert cursor.at == mod.ns("2026-09-29T19:59:50Z")  # now minus the lag
    assert 'jsonPayload.instance.name="ge-dev-main"' in fake.queries[0]


def test_a_late_entry_with_an_earlier_timestamp_is_still_written(
    tmp_path: Path,
) -> None:
    mod = _load()
    fake = FakeLogging(
        mod,
        [_entry("a", "api", "2026-09-29T19:00:10Z", "2026-09-29T19:00:11Z", "first")],
    )
    cursor = mod.Cursor(mod.ns("2026-09-29T19:00:00Z"))
    mod.poll(fake, "p", "vm", cursor, mod.ns("2026-09-29T19:00:25Z"), tmp_path)
    # Stamped before `first` but received after it: a timestamp cursor loses this one.
    fake.entries.append(
        _entry("b", "api", "2026-09-29T19:00:05Z", "2026-09-29T19:00:20Z", "late")
    )

    mod.poll(fake, "p", "vm", cursor, mod.ns("2026-09-29T19:00:40Z"), tmp_path)

    assert _lines(tmp_path / "prod-api-2026-09-29.log") == [
        "2026-09-29T19:00:10Z first",
        "2026-09-29T19:00:05Z late",
    ]


def test_no_entry_received_earlier_than_a_later_one_is_skipped(tmp_path: Path) -> None:
    """Review P1: a page limit on a timestamp-ordered read could leave out an entry
    received earlier; reads now carry no limit."""
    mod = _load()
    fake = FakeLogging(
        mod,
        [
            _entry("a", "api", "2026-09-29T19:00:01Z", "2026-09-29T19:00:30Z", "a"),
            _entry("b", "api", "2026-09-29T19:00:02Z", "2026-09-29T19:00:31Z", "b"),
            _entry("c", "api", "2026-09-29T19:00:03Z", "2026-09-29T19:00:04Z", "c"),
        ],
    )
    cursor = mod.Cursor(mod.ns("2026-09-29T19:00:00Z"))
    mod.poll(fake, "p", "vm", cursor, mod.ns("2026-09-29T19:01:00Z"), tmp_path)

    assert sorted(_lines(tmp_path / "prod-api-2026-09-29.log")) == [
        "2026-09-29T19:00:01Z a",
        "2026-09-29T19:00:02Z b",
        "2026-09-29T19:00:03Z c",
    ]
    assert not any("--limit" in q for q in fake.queries)


def test_trimmed_fractions_order_as_instants(tmp_path: Path) -> None:
    """Review P3: as strings `55.6Z` sorts after `55.671Z`; as instants it is first."""
    mod = _load()
    assert mod.ns("2026-09-29T19:34:55.6Z") < mod.ns("2026-09-29T19:34:55.671691081Z")
    assert mod.ns("2026-09-29T19:34:55Z") == mod.ns("2026-09-29T19:34:55.000000000Z")
    stamp = "2026-09-29T19:34:55.671691081Z"
    assert mod.rfc3339(mod.ns(stamp)) == stamp
    fake = FakeLogging(
        mod,
        [
            _entry("a", "api", "2026-09-29T19:34:55Z", "2026-09-29T19:34:55.671Z", "2"),
            _entry("b", "api", "2026-09-29T19:34:54Z", "2026-09-29T19:34:55.6Z", "1"),
        ],
    )
    cursor = mod.Cursor(mod.ns("2026-09-29T19:34:00Z"))
    mod.poll(fake, "p", "vm", cursor, mod.ns("2026-09-29T19:35:05Z"), tmp_path)
    mod.poll(fake, "p", "vm", cursor, mod.ns(NOON), tmp_path)

    assert _lines(tmp_path / "prod-api-2026-09-29.log") == [
        "2026-09-29T19:34:54Z 1",
        "2026-09-29T19:34:55Z 2",
    ]


class _Stop(Exception):
    pass


def test_an_endless_stream_retries_a_failed_read_and_says_why(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review P2: a gcloud blip must not end the stream; Codex: and gcloud's own
    stderr names the cause, which `str(CalledProcessError)` leaves out."""
    mod = _load()
    fake = FakeLogging(
        mod,
        [_entry("a", "api", "2026-09-29T19:00:01Z", "2026-09-29T19:00:02Z", "kept")],
        fail=1,
    )
    naps: list[float] = []

    def nap(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) == 2:  # the retry's nap, then the caught-up pass's
            raise _Stop

    with pytest.raises(_Stop):
        mod.stream(
            fake, "p", "vm", mod.Cursor(mod.ns("2026-09-29T19:00:00Z")), tmp_path,
            interval=5.0, sleep=nap, clock=lambda: mod.ns(NOON),
        )  # fmt: skip

    assert _lines(tmp_path / "prod-api-2026-09-29.log") == ["2026-09-29T19:00:01Z kept"]
    assert "token expired" in capsys.readouterr().err


def test_a_one_shot_run_exits_on_a_failed_read(tmp_path: Path) -> None:
    """Codex: `--once` counted a failed read as its pass and exited successfully."""
    mod = _load()
    fake = FakeLogging(mod, [], fail=1)

    with pytest.raises(SystemExit, match="token expired"):
        mod.stream(
            fake, "p", "vm", mod.Cursor(mod.ns("2026-09-29T19:00:00Z")), tmp_path,
            interval=5.0, passes=1, clock=lambda: mod.ns(NOON),
        )  # fmt: skip


def test_an_unreadable_cursor_stops_the_stream(tmp_path: Path) -> None:
    """Codex: a corrupt state file was taken for a first run, re-reading or skipping."""
    mod = _load()
    state = tmp_path / ".prod-logs-p.vm.json"
    state.write_text('{"at": 17907')

    with pytest.raises(SystemExit, match="delete it to start again"):
        mod.Cursor.load(state, floor=mod.ns("2026-09-29T19:00:00Z"))


def test_the_zone_filters_the_query_and_keys_the_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: a same-named VM in another zone would mix into one stream."""
    mod = _load()
    fake = FakeLogging(mod, [])
    monkeypatch.setattr(mod, "LOGS", tmp_path)
    monkeypatch.setattr(mod, "gcloud", fake)

    assert mod.main(["p", "vm", "--zone", "us-east1-b", "--once"]) == 0

    assert all('resource.labels.zone="us-east1-b"' in q for q in fake.queries)
    assert (tmp_path / ".prod-logs-p.vm@us-east1-b.json").exists()


def test_distinct_query_tuples_do_not_share_a_state_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review: `p us-east1-b-vm` and `p vm --zone us-east1-b` shared one cursor."""
    mod = _load()
    monkeypatch.setattr(mod, "LOGS", tmp_path)
    monkeypatch.setattr(mod, "gcloud", FakeLogging(mod, []))

    assert mod.main(["p", "us-east1-b-vm", "--once"]) == 0
    assert mod.main(["p", "vm", "--zone", "us-east1-b", "--once"]) == 0

    assert sorted(p.name for p in tmp_path.glob(".prod-logs-*.json")) == [
        ".prod-logs-p.us-east1-b-vm.json",
        ".prod-logs-p.vm@us-east1-b.json",
    ]


def test_log_and_cursor_files_are_created_private(tmp_path: Path) -> None:
    """The prod log and cursor files are created and reopened at mode 0600."""
    mod = _load()
    fake = FakeLogging(
        mod, [_entry("a", "api", "2026-09-29T19:59:00Z", "2026-09-29T19:59:01Z", "x")]
    )
    state = tmp_path / ".prod-logs-p.vm.json"
    log = tmp_path / "prod-api-2026-09-29.log"
    cursor = mod.Cursor(mod.ns("2026-09-29T19:55:00Z"))
    previous = os.umask(0o022)
    try:
        mod.poll(
            fake, "p", "vm", cursor, mod.ns("2026-09-29T19:59:15Z"), tmp_path, state
        )
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        assert stat.S_IMODE(state.stat().st_mode) == 0o600
        log.chmod(0o644)
        state.chmod(0o644)
        fake.entries.append(
            _entry("b", "api", "2026-09-29T19:59:05Z", "2026-09-29T19:59:06Z", "y")
        )
        mod.poll(
            fake, "p", "vm", cursor, mod.ns("2026-09-29T19:59:20Z"), tmp_path, state
        )
    finally:
        os.umask(previous)

    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert stat.S_IMODE(state.stat().st_mode) == 0o600


def test_a_restart_resumes_without_writing_entries_twice(tmp_path: Path) -> None:
    """Codex: a restart re-read the last `--since` and appended it again."""
    mod = _load()
    fake = FakeLogging(
        mod,
        [_entry("a", "api", "2026-09-29T19:59:00Z", "2026-09-29T19:59:01Z", "once")],
    )
    state = tmp_path / ".prod-logs-p.vm.json"
    floor = mod.ns("2026-09-29T19:50:00Z")
    for _ in range(2):  # the stream stopped and started again
        cursor = mod.Cursor.load(state, floor)
        mod.stream(
            fake, "p", "vm", cursor, tmp_path, state=state,
            interval=5.0, passes=1, clock=lambda: mod.ns(NOON),
        )  # fmt: skip

    assert _lines(tmp_path / "prod-api-2026-09-29.log") == ["2026-09-29T19:59:00Z once"]


def test_an_entry_readable_after_its_window_closed_is_still_written(
    tmp_path: Path,
) -> None:
    """Codex: an entry queryable more than the lag after its receive time used to
    fall behind the cursor; the overlap re-reads it."""
    mod = _load()
    fake = FakeLogging(mod, [])
    cursor = mod.Cursor(mod.ns("2026-09-29T19:00:00Z"))
    mod.poll(fake, "p", "vm", cursor, mod.ns("2026-09-29T19:01:00Z"), tmp_path)
    # Received at 19:00:40, inside the closed window, but readable only now.
    fake.entries.append(
        _entry("late", "api", "2026-09-29T19:00:39Z", "2026-09-29T19:00:40Z", "slow")
    )

    mod.poll(fake, "p", "vm", cursor, mod.ns("2026-09-29T19:01:30Z"), tmp_path)

    assert _lines(tmp_path / "prod-api-2026-09-29.log") == ["2026-09-29T19:00:39Z slow"]


def test_a_burst_sharing_one_receive_time_is_read_in_one_call(tmp_path: Path) -> None:
    """Codex: halving toward one crowded instant restarted each poll, costing
    hundreds of reads; one unlimited read of the window takes it whole."""
    mod = _load()
    same = "2026-09-29T19:00:05Z"
    burst = [
        _entry(f"e{i}", "api", "2026-09-29T19:00:04Z", same, str(i))
        for i in range(1500)
    ]
    fake = FakeLogging(mod, burst)
    cursor = mod.Cursor(mod.ns("2026-09-29T19:00:00Z"))

    assert mod.poll(fake, "p", "vm", cursor, mod.ns("2026-09-29T19:01:00Z"), tmp_path)

    assert len(_lines(tmp_path / "prod-api-2026-09-29.log")) == 1500
    assert len(fake.queries) == 1
    assert not [a for call in fake.calls for a in call if a.startswith("--limit")]


def test_a_backlog_drains_before_the_stream_sleeps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: sleeping after every narrowed window capped catch-up throughput."""
    mod = _load()
    monkeypatch.setattr(mod, "STEP", timedelta(seconds=2))
    fake = FakeLogging(
        mod,
        [
            _entry(str(i), "api", f"2026-09-29T19:00:{i:02d}Z",
                   f"2026-09-29T19:00:{i:02d}.5Z", str(i))
            for i in range(1, 7)
        ],
    )  # fmt: skip
    written_at_each_nap: list[int] = []
    log = tmp_path / "prod-api-2026-09-29.log"

    mod.stream(
        fake, "p", "vm", mod.Cursor(mod.ns("2026-09-29T19:00:00Z")), tmp_path,
        interval=5.0, passes=12,
        sleep=lambda _: written_at_each_nap.append(len(_lines(log))),
        clock=lambda: mod.ns("2026-09-29T19:01:00Z"),
    )  # fmt: skip

    assert len(_lines(log)) == 6
    # No nap until the backlog was written; then one per caught-up pass.
    assert written_at_each_nap and set(written_at_each_nap) == {6}


def test_a_long_outage_resumes_from_the_saved_cursor(tmp_path: Path) -> None:
    """Codex: a saved cursor older than `--since` was dropped, skipping the gap."""
    mod = _load()
    state = tmp_path / ".prod-logs-p.vm.json"
    mod.Cursor(mod.ns("2026-09-29T19:00:00Z")).save(state)
    fake = FakeLogging(
        mod, [_entry("gap", "api", "2026-09-29T19:10:00Z", "2026-09-29T19:10:01Z", "x")]
    )

    cursor = mod.Cursor.load(state, floor=mod.ns("2026-09-29T19:50:00Z"))
    while not mod.poll(fake, "p", "vm", cursor, mod.ns(NOON), tmp_path):
        pass

    assert _lines(tmp_path / "prod-api-2026-09-29.log") == ["2026-09-29T19:10:00Z x"]


def test_a_first_run_reads_nothing_before_its_since_floor(tmp_path: Path) -> None:
    """Codex: the overlap read two minutes before a first run's floor."""
    mod = _load()
    fake = FakeLogging(
        mod,
        [
            _entry("old", "api", "2026-09-29T19:58:59Z", "2026-09-29T19:59:00Z", "old"),
            _entry("new", "api", "2026-09-29T19:59:30Z", "2026-09-29T19:59:31Z", "new"),
        ],
    )

    cursor = mod.Cursor(mod.ns("2026-09-29T19:59:10Z"))
    mod.poll(fake, "p", "vm", cursor, mod.ns(NOON), tmp_path)

    assert _lines(tmp_path / "prod-api-2026-09-29.log") == ["2026-09-29T19:59:30Z new"]


def test_each_project_keeps_its_own_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: one instance name in two projects shared a cursor and insert ids."""
    mod = _load()
    monkeypatch.setattr(mod, "LOGS", tmp_path)
    monkeypatch.setattr(mod, "gcloud", FakeLogging(mod, []))

    for project in ("one", "two"):
        assert mod.main([project, "vm", "--once"]) == 0

    assert sorted(p.name for p in tmp_path.glob(".prod-logs-*.json")) == [
        ".prod-logs-one.vm.json",
        ".prod-logs-two.vm.json",
    ]


def test_a_second_stream_on_the_same_cursor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: two streams loaded one cursor and appended the same entries twice."""
    mod = _load()
    monkeypatch.setattr(mod, "LOGS", tmp_path)
    fake = FakeLogging(mod, [])
    monkeypatch.setattr(mod, "gcloud", fake)
    held = (tmp_path / ".prod-logs-p.vm.json.lock").open("w")
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the first stream

    with pytest.raises(SystemExit, match="another stream"):
        mod.main(["p", "vm", "--once"])
    assert fake.queries == []
    held.close()


@pytest.fixture
def default_sigint() -> Iterator[None]:
    """The re-raised Ctrl-C must reach Python's own handler, not one an earlier
    test on this xdist worker left behind."""
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, previous)


def test_a_stop_during_the_write_still_saves_the_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, default_sigint: None
) -> None:
    """Codex: Ctrl-C between the appended lines and the saved cursor made the next
    start append that batch again."""
    mod = _load()
    fake = FakeLogging(
        mod, [_entry("a", "api", "2026-09-29T19:59:00Z", "2026-09-29T19:59:01Z", "x")]
    )
    state = tmp_path / ".prod-logs-p.vm.json"
    write = mod.append

    def append_then_ctrl_c(entries, logs):
        write(entries, logs)
        signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(mod, "append", append_then_ctrl_c)
    # Ctrl-C must reach Python's own handler whatever a sibling test left behind.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    blocked = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
    # The window reaches the 19:59:01 entry, so the interrupt hits a nonempty append.
    floor = mod.ns("2026-09-29T19:58:00Z")
    with pytest.raises(KeyboardInterrupt):
        mod.poll(fake, "p", "vm", mod.Cursor.load(state, floor), mod.ns(NOON),
                 tmp_path, state)  # fmt: skip
    signal.signal(signal.SIGINT, previous)
    signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
    monkeypatch.setattr(mod, "append", write)
    saved = json.loads(state.read_text())
    assert "a" in saved["seen"]
    assert "pending" not in saved

    mod.poll(fake, "p", "vm", mod.Cursor.load(state, floor), mod.ns(NOON), tmp_path)

    assert _lines(tmp_path / "prod-api-2026-09-29.log") == ["2026-09-29T19:59:00Z x"]


def test_once_writes_the_whole_requested_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: `--once` stopped after the first narrowed window of a backlog."""
    mod = _load()
    monkeypatch.setattr(mod, "STEP", timedelta(seconds=2))
    fake = FakeLogging(
        mod,
        [
            _entry(str(i), "api", f"2026-09-29T19:00:{i:02d}Z",
                   f"2026-09-29T19:00:{i:02d}.5Z", str(i))
            for i in range(1, 7)
        ],
    )  # fmt: skip
    naps: list[float] = []

    mod.stream(
        fake, "p", "vm", mod.Cursor(mod.ns("2026-09-29T19:00:00Z")), tmp_path,
        interval=5.0, passes=1, sleep=naps.append,
        clock=lambda: mod.ns("2026-09-29T19:01:00Z"),
    )  # fmt: skip

    assert len(_lines(tmp_path / "prod-api-2026-09-29.log")) == 6
    assert naps == []


def test_the_query_sets_an_event_time_floor_so_gcloud_adds_no_freshness(
    tmp_path: Path,
) -> None:
    """Codex: with no `timestamp` bound gcloud applies --freshness=1d, dropping a
    backlog older than a day; the floor sits one retention before the window."""
    mod = _load()
    fake = FakeLogging(mod, [])
    mod.poll(fake, "p", "vm", mod.Cursor(mod.ns("2026-09-29T19:00:00Z")),
             mod.ns("2026-09-29T19:01:00Z"), tmp_path)  # fmt: skip

    assert 'timestamp>="2026-08-30T19:00:00.000000000Z"' in fake.queries[0]


def test_a_bad_since_is_a_usage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CodeRabbit: `2w`, `2` or an empty value raised a traceback, not a usage error."""
    mod = _load()
    monkeypatch.setattr(mod, "LOGS", tmp_path)

    for bad in ("2w", "2", ""):
        with pytest.raises(SystemExit) as exited:
            mod.main(["p", "vm", "--since", bad, "--once"])
        assert exited.value.code == 2
    assert "use 30s, 10m, 2h or 1d" in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--days", "--max-mb"])
def test_a_negative_retention_limit_is_a_usage_error_and_prunes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str,
) -> None:
    """CodeRabbit: `--days -1` or `--max-mb -1` made `--prune` delete today's logs."""
    mod = _load()
    monkeypatch.setattr(mod, "LOGS", tmp_path)
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    log = tmp_path / f"prod-api-{datetime.now(UTC).date().isoformat()}.log"
    log.write_bytes(b"x")

    for bad in ("-1", "2.5", "x"):
        with pytest.raises(SystemExit) as exited:
            mod.main(["--prune", flag, bad])
        assert exited.value.code == 2

    assert "0 or more" in capsys.readouterr().err
    assert log.read_bytes() == b"x"


@pytest.mark.parametrize("flag", ["--days", "--max-mb"])
def test_zero_is_a_valid_retention_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    """CodeRabbit: `--days 0` keeps today's logs and `--max-mb 0` keeps empty ones."""
    mod = _load()
    monkeypatch.setattr(mod, "LOGS", tmp_path)
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    log = tmp_path / "prod-api-2999-12-31.log"
    log.touch()

    assert mod.main(["--prune", flag, "0"]) == 0
    assert log.exists()


@pytest.mark.parametrize("bad", ["-1m", "1000000000d", "999999999d", "730000d"])
def test_a_negative_or_unrepresentable_since_is_a_usage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad: str,
) -> None:
    """CodeRabbit: `--since=-1m` read nothing, and a lookback past `timedelta` or with
    an unreadable bound raised or wrote a bad timestamp. Each must exit 2."""
    mod = _load()
    started: list[object] = []
    monkeypatch.setattr(mod, "LOGS", tmp_path)
    monkeypatch.setattr(mod, "stream", lambda *args, **kwargs: started.append(args))

    with pytest.raises(SystemExit) as exited:
        mod.main(["p", "vm", f"--since={bad}", "--once"])

    assert exited.value.code == 2
    assert "use 30s, 10m, 2h or 1d" in capsys.readouterr().err
    assert started == []


def test_zero_and_ordinary_lookbacks_still_parse() -> None:
    """`0s`, `10m`, `2h` and `1d` still parse to their timedeltas."""
    mod = _load()

    assert [mod._since(v) for v in ("0s", "10m", "2h", "1d")] == [
        timedelta(0),
        timedelta(minutes=10),
        timedelta(hours=2),
        timedelta(days=1),
    ]


@pytest.mark.parametrize("days", ["99999999999", "999999999"])
def test_a_days_value_the_calendar_cannot_hold_is_a_usage_error_and_prunes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    days: str,
) -> None:
    """CodeRabbit: `--days` past timedelta or before year 1 raised OverflowError."""
    mod = _load()
    monkeypatch.setattr(mod, "LOGS", tmp_path)
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    log = tmp_path / f"prod-api-{datetime.now(UTC).date().isoformat()}.log"
    log.write_bytes(b"x")

    with pytest.raises(SystemExit) as exited:
        mod.main(["--prune", "--days", days])

    assert exited.value.code == 2
    assert days in capsys.readouterr().err
    assert log.read_bytes() == b"x"


def test_a_crash_inside_the_append_is_undone_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: SIGKILL or an I/O error mid-append left lines the stale cursor re-reads;
    the saved pre-append sizes truncate them back before the batch is read again."""
    mod = _load()
    fake = FakeLogging(
        mod,
        [
            _entry("a", "api", "2026-09-29T19:59:00Z", "2026-09-29T19:59:01Z", "x"),
            _entry("b", "api", "2026-09-29T19:59:02Z", "2026-09-29T19:59:03Z", "y"),
        ],
    )
    state = tmp_path / ".prod-logs-p.vm.json"
    log = tmp_path / "prod-api-2026-09-29.log"
    log.write_text("2026-09-29T19:40:00Z earlier\n")
    write = mod.append

    def half_then_crash(entries, logs):
        write(entries[:1], logs)
        raise OSError("No space left on device")

    monkeypatch.setattr(mod, "append", half_then_crash)
    floor = mod.ns("2026-09-29T19:55:00Z")
    with pytest.raises(OSError):
        mod.poll(fake, "p", "vm", mod.Cursor.load(state, floor), mod.ns(NOON),
                 tmp_path, state)  # fmt: skip
    monkeypatch.setattr(mod, "append", write)

    cursor = mod.Cursor.load(state, floor)
    while not mod.poll(fake, "p", "vm", cursor, mod.ns(NOON), tmp_path, state):
        pass

    assert _lines(log) == [
        "2026-09-29T19:40:00Z earlier",
        "2026-09-29T19:59:00Z x",
        "2026-09-29T19:59:02Z y",
    ]


def test_prune_drops_old_days_then_the_oldest_until_under_the_cap(
    tmp_path: Path,
) -> None:
    mod = _load()
    sizes = {
        "prod-api-2026-09-01.log": 10,
        "prod-api-2026-09-20.log": 600_000,
        "prod-worker-2026-09-28.log": 600_000,
        "prod-api-2026-09-29.log": 100,
        "api-2026-09-01.log": 10,  # a dev log: never the prune's to touch
    }
    for name, size in sizes.items():
        (tmp_path / name).write_bytes(b"x" * size)
    os.utime(tmp_path / "prod-api-2026-09-29.log")

    removed = mod.prune(tmp_path, days=14, max_mb=1, today=date(2026, 9, 29))

    assert sorted(p.name for p in removed) == [
        "prod-api-2026-09-01.log",
        "prod-api-2026-09-20.log",
    ]
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        ".prod-logs.lock",
        "api-2026-09-01.log",
        "prod-api-2026-09-29.log",
        "prod-worker-2026-09-28.log",
    ]


def test_prune_leaves_a_folder_named_like_a_log_alone(tmp_path: Path) -> None:
    """CodeRabbit: a folder with a log's name raised IsADirectoryError mid-prune."""
    mod = _load()
    folder = tmp_path / "prod-api-2020-01-01.log"
    folder.mkdir()
    old = tmp_path / "prod-api-2019-01-01.log"
    old.write_bytes(b"x")
    new = tmp_path / "prod-api-2026-12-18.log"
    new.write_bytes(b"x")

    removed = mod.prune(tmp_path, days=14, max_mb=1, today=date(2026, 12, 18))

    assert removed == [old]
    assert folder.is_dir()
    assert new.exists()


def test_a_symlink_does_not_count_its_targets_bytes_toward_the_cap(
    tmp_path: Path,
) -> None:
    """CodeRabbit: a link to a big file made prune drop real logs, then the link."""
    mod = _load()
    logs = tmp_path / "logs"
    logs.mkdir()
    target = tmp_path / "big.bin"
    target.write_bytes(b"x" * 1_500_000)
    link = logs / "prod-api-2026-12-17.log"
    link.symlink_to(target)
    real = logs / "prod-api-2026-12-16.log"
    real.write_bytes(b"x" * 15)

    removed = mod.prune(logs, days=14, max_mb=1, today=date(2026, 12, 18))

    assert removed == []
    assert link.is_symlink()
    assert real.exists()
    assert target.stat().st_size == 1_500_000


def test_restart_preserves_another_streams_committed_lines(tmp_path: Path) -> None:
    """B was already streaming when A crashed partway through its append."""
    mod = _load()
    a = tmp_path / ".prod-logs-p.a.json"
    b = tmp_path / ".prod-logs-p.b.json"
    log = tmp_path / "prod-api-2026-09-29.log"
    stamp = "2026-09-29T19:59:00Z"
    floor = mod.ns("2026-09-29T19:55:00Z")
    cursor_b = mod.Cursor.load(b, floor)
    log.write_text("earlier\n")
    mod.Cursor(floor, pending={log.name: log.stat().st_size}).save(a)
    with log.open("a") as handle:
        handle.write("partial")
    source_b = FakeLogging(mod, [_entry("b", "api", stamp, stamp, "B")])
    mod.poll(source_b, "p", "b", cursor_b, mod.ns(NOON), tmp_path, b)

    source_a = FakeLogging(mod, [_entry("a", "api", stamp, stamp, "A")])
    mod.poll(source_a, "p", "a", mod.Cursor.load(a, floor), mod.ns(NOON), tmp_path, a)

    assert _lines(log) == ["earlier", f"{stamp} B", f"{stamp} A"]
    assert mod.Cursor.load(b, floor).seen == {"b": mod.ns(stamp)}


def test_prune_cannot_unlink_during_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A size prune must wait for a writer to finish its cursor commit."""
    mod = _load()
    log = tmp_path / "prod-api-2026-09-29.log"
    log.write_text("earlier\n")
    state = tmp_path / ".prod-logs-p.vm.json"
    stamp = "2026-09-29T19:59:00Z"
    fake = FakeLogging(mod, [_entry("a", "api", stamp, stamp, "new")])
    today = date(2026, 9, 29)
    chmod = os.fchmod
    flock = fcntl.flock

    def prune_with_log_open(fd: int, mode: int) -> None:
        """Force the competing flock to report contention without waiting."""
        chmod(fd, mode)
        if os.path.samestat(os.fstat(fd), log.stat()):
            with monkeypatch.context() as contender:
                contender.setattr(
                    fcntl, "flock", lambda f, op: flock(f, op | fcntl.LOCK_NB)
                )
                with pytest.raises(BlockingIOError):
                    mod.prune(tmp_path, days=14, max_mb=0, today=today)

    monkeypatch.setattr(os, "fchmod", prune_with_log_open)
    cursor = mod.Cursor(mod.ns("2026-09-29T19:55:00Z"))
    mod.poll(fake, "p", "vm", cursor, mod.ns(NOON), tmp_path, state)

    assert _lines(log) == ["earlier", f"{stamp} new"]
    assert mod.prune(tmp_path, days=14, max_mb=0, today=today) == [log]


def test_prune_recovers_pending_bytes_before_sizing(tmp_path: Path) -> None:
    """Uncommitted bytes must not push an earlier log over the retention limit."""
    mod = _load()
    earlier = tmp_path / "prod-api-2026-09-28.log"
    earlier.write_bytes(b"x" * 600_000)
    log = tmp_path / "prod-api-2026-09-29.log"
    log.write_bytes(b"y" * 600_000)
    state = tmp_path / ".prod-logs-p.vm@us-east1-b.json"
    mod.Cursor(mod.ns(NOON), pending={log.name: 100}).save(state)

    removed = mod.prune(tmp_path, days=14, max_mb=1, today=date(2026, 9, 29))

    assert removed == []
    assert earlier.stat().st_size == 600_000
    assert log.stat().st_size == 100
    assert "pending" not in json.loads(state.read_text())


def test_recovery_ignores_obsolete_hyphenated_journals(tmp_path: Path) -> None:
    """A retired cursor's offsets no longer describe the current files."""
    mod = _load()
    log = tmp_path / "prod-api-2026-09-29.log"
    log.write_text("committed\n")
    legacy = tmp_path / ".prod-logs-p-us-east1-b-vm.json"
    mod.Cursor(mod.ns(NOON), pending={log.name: 0}).save(legacy)
    saved = legacy.read_bytes()

    mod.prune(tmp_path, days=14, max_mb=1, today=date(2026, 9, 29))

    assert log.read_text() == "committed\n"
    assert legacy.read_bytes() == saved


@pytest.mark.parametrize("name", ["api-2026-09-29.log", "prod-api-2026-09-29.log"])
def test_recovery_cannot_truncate_unrelated_files(tmp_path: Path, name: str) -> None:
    """A bad cursor entry or a symlink cannot redirect rollback to a dev log."""
    mod = _load()
    target = tmp_path / "api-2026-09-29.log"
    target.write_text("dev log\n")
    if name != target.name:
        (tmp_path / name).symlink_to(target)
    state = tmp_path / ".prod-logs-p.vm.json"
    mod.Cursor(mod.ns(NOON), pending={name: 0}).save(state)

    with pytest.raises(SystemExit, match="unreadable"):
        mod.Cursor.load(state, floor=mod.ns(NOON))

    assert target.read_text() == "dev log\n"
