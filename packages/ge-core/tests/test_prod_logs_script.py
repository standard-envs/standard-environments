"""scripts/prod_logs.py over a fake `gcloud logging read`, with entries shaped as
the main VM's gcplogs driver writes them (read back from Cloud Logging, 2026-09-29)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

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
    """Cloud Logging's contract: receive-time bounds compared as instants, results
    ordered by event timestamp, at most `--limit` of them."""

    def __init__(self, mod, entries, fail: int = 0):
        self.mod, self.entries, self.fail, self.queries = mod, entries, fail, []

    def __call__(self, args: list[str]) -> str:
        if self.fail:
            self.fail -= 1
            raise subprocess.CalledProcessError(1, ["gcloud"], "", "token expired")
        query = args[2]
        self.queries.append(query)
        after = self.mod.ns(query.split('receiveTimestamp>"')[1].split('"')[0])
        until = self.mod.ns(query.split('receiveTimestamp<="')[1].split('"')[0])
        limit = int(next(a for a in args if a.startswith("--limit="))[8:])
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

    cursor = mod.poll(
        fake, "p", "ge-dev-main", mod.ns("2026-09-29T19:00:00Z"), mod.ns(NOON), tmp_path
    )

    api = (tmp_path / "prod-api-2026-09-29.log").read_text()
    assert api == (
        "2026-09-29T19:34:54.6Z "
        'INFO:     127.0.0.1:35500 - "GET /runs HTTP/1.1" 200 OK\n'
    )
    assert _lines(tmp_path / "prod-worker-2026-09-29.log") == [
        "2026-09-29T19:59:40.9Z claimed job 1"
    ]
    assert cursor == mod.ns("2026-09-29T19:59:50Z")  # now minus the lag
    assert 'jsonPayload.instance.name="ge-dev-main"' in fake.queries[0]


def test_a_late_entry_with_an_earlier_timestamp_is_still_written(
    tmp_path: Path,
) -> None:
    mod = _load()
    fake = FakeLogging(
        mod,
        [_entry("a", "api", "2026-09-29T19:00:10Z", "2026-09-29T19:00:11Z", "first")],
    )
    start = mod.ns("2026-09-29T19:00:00Z")
    cursor = mod.poll(fake, "p", "vm", start, mod.ns("2026-09-29T19:00:25Z"), tmp_path)
    # Stamped before `first` but received after it: a timestamp cursor loses this one.
    fake.entries.append(
        _entry("b", "api", "2026-09-29T19:00:05Z", "2026-09-29T19:00:20Z", "late")
    )

    mod.poll(fake, "p", "vm", cursor, mod.ns("2026-09-29T19:00:40Z"), tmp_path)

    assert _lines(tmp_path / "prod-api-2026-09-29.log") == [
        "2026-09-29T19:00:10Z first",
        "2026-09-29T19:00:05Z late",
    ]


def test_a_full_page_never_skips_an_entry_received_earlier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review P1: the page is ordered by timestamp, so with the limit reached the
    entry left out can carry an earlier receive time than the page's last."""
    mod = _load()
    monkeypatch.setattr(mod, "PAGE", 2)
    fake = FakeLogging(
        mod,
        [
            _entry("a", "api", "2026-09-29T19:00:01Z", "2026-09-29T19:00:30Z", "a"),
            _entry("b", "api", "2026-09-29T19:00:02Z", "2026-09-29T19:00:31Z", "b"),
            _entry("c", "api", "2026-09-29T19:00:03Z", "2026-09-29T19:00:04Z", "c"),
        ],
    )
    cursor = mod.ns("2026-09-29T19:00:00Z")
    while cursor < mod.ns("2026-09-29T19:00:50Z"):
        cursor = mod.poll(fake, "p", "vm", cursor, mod.ns(NOON), tmp_path)

    assert sorted(_lines(tmp_path / "prod-api-2026-09-29.log")) == [
        "2026-09-29T19:00:01Z a",
        "2026-09-29T19:00:02Z b",
        "2026-09-29T19:00:03Z c",
    ]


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
    mod.poll(fake, "p", "vm", mod.ns("2026-09-29T19:34:00Z"), mod.ns(NOON), tmp_path)
    mod.poll(fake, "p", "vm", mod.ns("2026-09-29T19:35:00Z"), mod.ns(NOON), tmp_path)

    assert _lines(tmp_path / "prod-api-2026-09-29.log") == [
        "2026-09-29T19:34:54Z 1",
        "2026-09-29T19:34:55Z 2",
    ]


def test_a_failed_read_is_retried_from_the_same_cursor(tmp_path: Path) -> None:
    """Review P2: a gcloud blip (token refresh, network) must not end the stream."""
    mod = _load()
    fake = FakeLogging(
        mod,
        [_entry("a", "api", "2026-09-29T19:00:01Z", "2026-09-29T19:00:02Z", "kept")],
        fail=1,
    )
    naps: list[float] = []

    mod.stream(
        fake, "p", "vm", mod.ns("2026-09-29T19:00:00Z"), tmp_path,
        interval=5.0, passes=2, sleep=naps.append,
    )  # fmt: skip

    assert _lines(tmp_path / "prod-api-2026-09-29.log") == ["2026-09-29T19:00:01Z kept"]
    assert naps == [5.0]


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
