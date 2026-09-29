"""scripts/prod_logs.py over a fake `gcloud logging read`, with entries shaped as
the main VM's gcplogs driver writes them (read back from Cloud Logging, 2026-09-29)."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import date
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"


def _load():
    spec = importlib.util.spec_from_file_location("prod_logs", SCRIPTS / "prod_logs.py")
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
    """Answers `logging read` with the entries received after the query's cursor."""

    def __init__(self, entries):
        self.entries = entries
        self.queries: list[str] = []

    def __call__(self, args: list[str]) -> str:
        query = args[2]
        self.queries.append(query)
        cursor = query.rsplit('receiveTimestamp>"', 1)[1].rstrip('"')
        return json.dumps([e for e in self.entries if e["receiveTimestamp"] > cursor])


def test_each_service_gets_its_own_dated_file_like_the_dev_logs(tmp_path: Path) -> None:
    mod = _load()
    fake = FakeLogging(
        [
            _entry("a", "api", "2026-09-29T19:34:54.6Z", "2026-09-29T19:34:55.6Z",
                   'INFO:     127.0.0.1:35500 - "GET /runs HTTP/1.1" 200 OK'),
            _entry("b", "worker", "2026-09-29T23:59:59.9Z", "2026-09-30T00:00:00.1Z",
                   "claimed job 1\n"),
        ]
    )  # fmt: skip

    cursor, _ = mod.poll(
        fake, "p", "ge-dev-main", "2026-09-29T19:00:00Z", set(), tmp_path
    )

    api = (tmp_path / "prod-api-2026-09-29.log").read_text()
    assert api == (
        "2026-09-29T19:34:54.6Z "
        'INFO:     127.0.0.1:35500 - "GET /runs HTTP/1.1" 200 OK\n'
    )
    assert (tmp_path / "prod-worker-2026-09-29.log").read_text() == (
        "2026-09-29T23:59:59.9Z claimed job 1\n"
    )
    assert cursor == "2026-09-30T00:00:00.1Z"
    assert 'jsonPayload.instance.name="ge-dev-main"' in fake.queries[0]


def test_a_late_entry_with_an_earlier_timestamp_is_still_written(
    tmp_path: Path,
) -> None:
    mod = _load()
    fake = FakeLogging(
        [_entry("a", "api", "2026-09-29T19:00:10Z", "2026-09-29T19:00:11Z", "first")]
    )
    cursor, seen = mod.poll(fake, "p", "vm", "2026-09-29T19:00:00Z", set(), tmp_path)
    # Stamped before `first` but received after it: a timestamp cursor loses this one.
    fake.entries.append(
        _entry("b", "api", "2026-09-29T19:00:05Z", "2026-09-29T19:00:20Z", "late")
    )

    mod.poll(fake, "p", "vm", cursor, seen, tmp_path)

    lines = (tmp_path / "prod-api-2026-09-29.log").read_text().splitlines()
    assert lines == ["2026-09-29T19:00:10Z first", "2026-09-29T19:00:05Z late"]


def test_entries_at_the_cursor_are_written_once(tmp_path: Path) -> None:
    mod = _load()
    same = "2026-09-29T19:00:11Z"
    fake = FakeLogging([_entry("a", "api", "2026-09-29T19:00:10Z", same, "one")])
    cursor, seen = mod.poll(fake, "p", "vm", "2026-09-29T19:00:00Z", set(), tmp_path)
    fake.entries.append(_entry("b", "api", "2026-09-29T19:00:10Z", same, "two"))

    # A query at the cursor's exact receive time may return that entry again.

    def at_cursor(args: list[str]) -> str:
        return json.dumps(fake.entries)

    mod.poll(at_cursor, "p", "vm", cursor, seen, tmp_path)
    mod.poll(at_cursor, "p", "vm", cursor, seen | {"b"}, tmp_path)

    lines = (tmp_path / "prod-api-2026-09-29.log").read_text().splitlines()
    assert lines == ["2026-09-29T19:00:10Z one", "2026-09-29T19:00:10Z two"]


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
        "api-2026-09-01.log",
        "prod-api-2026-09-29.log",
        "prod-worker-2026-09-28.log",
    ]
