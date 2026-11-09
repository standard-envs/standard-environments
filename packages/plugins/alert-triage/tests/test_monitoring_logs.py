import json
import re
from datetime import UTC, datetime

import httpx
import pytest
from alert_triage.monitoring.logs import LoggingClient, LoggingError, merge_continuations
from at_support import DATA

PROBES = DATA / "logging"
PROJECT = "general-envs-poc-20260824"
BASE = "https://logging.test"
GE_RECORD_START = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} [A-Z]+ ")
START = datetime(2026, 11, 5, 18, 54, tzinfo=UTC)
END = datetime(2026, 11, 5, 19, 4, tzinfo=UTC)


def _body(name: str) -> dict:
    """A recorded Logging API response by file name."""
    return json.loads((PROBES / name).read_text())


def _client(handler, seen: list[httpx.Request] | None = None) -> LoggingClient:
    """A Logging client that sends every request through `handler`, and into `seen` when given."""

    def record(request: httpx.Request) -> httpx.Response:
        """Remember the request in `seen`, if any, and answer it with `handler`."""
        if seen is not None:
            seen.append(request)
        return handler(request)

    return LoggingClient(PROJECT, token=lambda: "tok", base_url=BASE, transport=httpx.MockTransport(record))


def test_entries_parse_the_recorded_error_lines():
    """Entries parse the recorded error lines."""
    client = _client(lambda r: httpx.Response(200, json=_body("error-lines-2026-11-05T1854.json")))
    entries = client.entries('logName="x"', start=START, end=END)
    assert len(entries) == 3
    first = entries[0]
    assert first.service == "finish-worker"
    assert first.timestamp == datetime(2026, 11, 5, 19, 1, 18, 925037, tzinfo=UTC)
    assert first.message.startswith("2026-11-05 19:01:18,923 ERROR [ge_worker.service] ingest failed")
    assert first.container_id


def test_entries_send_the_window_and_follow_the_page_token():
    """Entries send the window and follow the page token."""
    first = _body("finish-worker-context-2026-11-05T190117.json")
    first["nextPageToken"] = "page-2"
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the second page when the request asks for it, the first page otherwise."""
        sent = json.loads(request.content)
        if sent.get("pageToken") == "page-2":
            return httpx.Response(200, json=_body("error-lines-2026-11-05T1854.json"))
        return httpx.Response(200, json=first)

    entries = _client(handler, seen).entries('logName="x"', start=START, end=END)
    assert len(entries) == 28 + 3
    sent = json.loads(seen[0].content)
    assert str(seen[0].url) == f"{BASE}/v2/entries:list"
    assert sent["resourceNames"] == [f"projects/{PROJECT}"]
    assert sent["filter"] == (
        '(logName="x") AND timestamp>="2026-11-05T18:54:00Z" AND timestamp<="2026-11-05T19:04:00Z"'
    )
    assert sent["orderBy"] == "timestamp asc"
    assert seen[0].headers["authorization"] == "Bearer tok"


def test_a_traceback_split_one_line_per_entry_merges_into_its_record():
    """A traceback split one line per entry merges into its record."""
    client = _client(lambda r: httpx.Response(200, json=_body("finish-worker-context-2026-11-05T190117.json")))
    records = merge_continuations(client.entries('logName="x"', start=START, end=END), GE_RECORD_START)
    assert len(records) == 2
    error, warning = records
    assert error.message.splitlines()[0].endswith("ingest failed for job 3da263b1-7026-4b60-b65b-8aca1e586243")
    assert error.message.endswith("exceeds 33554432 bytes")
    assert len(error.message.splitlines()) == 27
    assert " WARNING [ge_api.db.session] job failed " in warning.message


def test_an_invalid_filter_raises_with_the_api_message():
    """An invalid filter raises with the api message."""
    client = _client(lambda r: httpx.Response(400, json=_body("invalid-filter.json")))
    with pytest.raises(LoggingError, match="Unparseable filter"):
        client.entries("jsonPayload.message=~(", start=START, end=END)


def test_naive_datetimes_are_refused():
    """Naive datetimes are refused."""
    client = _client(lambda r: httpx.Response(200, json={}))
    with pytest.raises(ValueError, match="timezone"):
        client.entries('logName="x"', start=datetime(2026, 11, 5), end=END)


def test_plain_text_entries_without_a_container_are_never_merged():
    """Plain text entries without a container are never merged."""
    body = _body("text-payload-mixed-sources-2026-11-05T1900.json")
    last_page: dict = {}
    client = _client(lambda r: httpx.Response(200, json=last_page if b"pageToken" in r.content else body))
    entries = client.entries("textPayload:*", start=START, end=END)
    assert entries[0].message == "ping" and entries[0].container_id == ""
    assert merge_continuations(entries, GE_RECORD_START) == entries
