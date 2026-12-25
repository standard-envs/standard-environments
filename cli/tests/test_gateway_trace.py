"""`se trace`: live gateway-call tracing over the stored SE key."""

from __future__ import annotations

import json
from collections.abc import Iterator

import httpx
import pytest
from test_push import KEY, URL, login, mock_platform  # noqa: F401
from typer.testing import CliRunner

from ge_cli import _gateway_trace
from ge_cli.main import app

runner = CliRunner()
PREFIX = httpx.URL(URL).path
USER = "dev-contributor"
SECRET = KEY.split(".", 1)[1]


def _record(call_id: str, created_at: str, **over: object) -> dict:
    """One indexed call record, trimmed to the fields the CLI prints."""
    row = {
        "call_id": call_id,
        "key_kind": "se",
        "se_key_prefix": "0123456789ab",
        "saved_key": "anthropic",
        "session": "sess-1",
        "model": "claude-sonnet-5-5",
        "status": "success",
        "error_code": None,
        "started_at": created_at,
        "first_token_at": created_at,
        "duration_ms": 800,
        "prompt_tokens": 10,
        "completion_tokens": 4,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "cost_usd": 0.01,
        "created_at": created_at,
    }
    row.update(over)
    return row


def _page(*rows: dict, cursor: str | None = None) -> httpx.Response:
    """A records or sessions page holding *rows*."""
    return httpx.Response(
        200, json={"items": list(rows), "limit": 50, "next_cursor": cursor}
    )


class _Script:
    """Answers each request from a list, recording the order they arrived."""

    def __init__(self, answers: list) -> None:
        """*answers* holds responses or callables of the request."""
        self.answers = list(answers)
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer *request* with the next scripted response."""
        self.seen.append(request)
        answer = self.answers.pop(0)
        return answer(request) if callable(answer) else answer


def _paths(script: _Script) -> list[str]:
    """The API paths *script* saw, without the bridge prefix."""
    return [request.url.path.removeprefix(PREFIX) for request in script.seen]


def _sse(*frames: str, headers: dict[str, str] | None = None) -> httpx.Response:
    """One SSE response whose body is *frames* joined."""
    return httpx.Response(200, headers=headers, text="".join(frames))


def test_success_does_not_buffer_the_stream() -> None:
    """A 200 is accepted before its body is read, so an open stream stays open."""
    request = httpx.Request("GET", "https://ge.test/live/stream")
    response = httpx.Response(200, request=request)
    reads = 0

    def read() -> bytes:
        """Count a full-body read the live stream must not make."""
        nonlocal reads
        reads += 1
        return b""

    response.read = read  # type: ignore[method-assign]

    _gateway_trace._refuse(response)

    assert reads == 0


def test_a_refused_trace_names_its_field_in_words() -> None:
    """A list detail reads in words; a body with no detail keeps the reason phrase."""
    field = {
        "type": "value_error",
        "loc": ["body", "timezone"],
        "msg": "Value error, use a time zone name such as Europe/London",
        "input": "nowhere",
    }
    refused = httpx.Response(422, json={"detail": [field]})
    with pytest.raises(_gateway_trace.TraceRefused) as caught:
        _gateway_trace._refuse(refused)
    assert str(caught.value) == (
        "the platform refused (422): "
        "timezone: use a time zone name such as Europe/London"
    )
    plain = httpx.Response(404, text="gone")
    with pytest.raises(_gateway_trace.TraceRefused) as caught:
        _gateway_trace._refuse(plain)
    assert str(caught.value) == "the platform refused (404): Not Found"


def test_subject_matches_the_list_not_a_prefix(login, monkeypatch) -> None:  # noqa: F811
    """A wake fires when the subject's list contains this user, not a longer id."""
    row = _record("c1", "2026-12-11T00:00:01Z")
    script = _Script(
        [
            _sse(
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n',
                f'data: ["gateway_calls:{USER}0"]\n\n',
                f'data: ["gateway_calls:{USER}"]\n\n',
            ),
            _page(row),
            _page(row),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)

    found = _gateway_trace.follow(login, _gateway_trace.Filters())
    lines = [next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["c1"]
    records = [seen for seen in script.seen if seen.url.path.endswith("/records")]
    assert len(records) == 2


def test_a_closed_stream_reconnects(login, monkeypatch) -> None:  # noqa: F811
    """A stream that ends on its own waits and opens again, instead of stopping."""
    row = _record("c1", "2026-12-11T00:00:01Z")
    waits: list[float] = []
    monkeypatch.setattr(_gateway_trace.time, "sleep", waits.append)
    script = _Script(
        [
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(row),
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(row),
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(row),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    with pytest.raises(_gateway_trace.TraceRefused):
        list(_gateway_trace.follow(login, _gateway_trace.Filters()))

    assert waits[:2] == [2.0, 2.0]
    records = [seen for seen in script.seen if seen.url.path.endswith("/records")]
    assert [request.url.params["order"] for request in records[:2]] == ["desc", "asc"]


def test_a_reconnect_reads_forward_from_the_watermark(login, monkeypatch) -> None:  # noqa: F811
    """The second ready reads calls after the first window, not a new tail page."""
    first = _record("c1", "2026-12-11T00:00:40Z")
    later = _record("c2", "2026-12-11T00:01:30Z")
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)
    script = _Script(
        [
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(first),
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(later),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters())
    lines = [next(found), next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["c1", "c2"]
    refetch = script.seen[3]
    assert refetch.url.params["order"] == "asc"
    assert refetch.url.params["created_after"] == "2026-12-11T00:00:30Z"


def test_a_bad_since_exits_2(login, monkeypatch) -> None:  # noqa: F811
    """A `--since` that is neither a time nor a duration is a refusal, exit 2."""
    mock_platform(monkeypatch, _Script([]))

    result = runner.invoke(app, ["trace", "ls", "--since", "yesterday"])

    assert result.exit_code == 2
    assert "ISO-8601" in result.stderr
    assert "Traceback" not in result.stderr + result.stdout


def test_rows_print_in_time_order() -> None:
    """A whole-second timestamp prints before a later fraction of that second."""
    window = _gateway_trace._Window()
    rows = [
        _record("fraction", "2026-12-11T00:00:05.500000Z"),
        _record("whole", "2026-12-11T00:00:05Z"),
    ]

    taken = window.take(rows, anchor=True)

    assert [row["call_id"] for row in taken] == ["whole", "fraction"]


def test_a_string_cost_renders() -> None:
    """A cost the API sends as a string still prints, with no traceback."""
    row = _record("c1", "2026-12-11T00:00:01Z", cost_usd="0.5")

    line = _gateway_trace.render(row, as_json=False)
    grouped = _gateway_trace.render_session(
        {
            "se_key_prefix": "0123456789ab",
            "session": "sess-1",
            "call_count": 1,
            "cost_usd": "0.5",
            "started_at": "2026-12-11T00:00:00Z",
            "ended_at": "2026-12-11T00:05:00Z",
        },
        as_json=False,
    )

    assert "0.5000" in line
    assert "$0.5000" in grouped


def test_a_zero_limit_exits_2(login, monkeypatch) -> None:  # noqa: F811
    """`--limit 0` is refused before a request, for both pages of calls."""
    script = _Script([])
    mock_platform(monkeypatch, script)

    listed = runner.invoke(app, ["trace", "ls", "--limit", "0"])
    grouped = runner.invoke(app, ["trace", "sessions", "--limit", "0"])

    assert listed.exit_code == 2
    assert grouped.exit_code == 2
    assert "limit" in listed.stderr
    assert "limit" in grouped.stderr
    assert script.seen == []


def test_a_negative_tail_exits_2(login, monkeypatch) -> None:  # noqa: F811
    """`--tail` below zero is refused before a request."""
    script = _Script([])
    mock_platform(monkeypatch, script)

    result = runner.invoke(app, ["trace", "live", "--tail", "-1"])

    assert result.exit_code == 2
    assert "tail" in result.stderr
    assert script.seen == []


def test_a_huge_since_exits_2(login, monkeypatch) -> None:  # noqa: F811
    """A duration past what a timestamp can hold is a refusal, exit 2."""
    mock_platform(monkeypatch, _Script([]))

    result = runner.invoke(app, ["trace", "ls", "--since", "999999999999d"])

    assert result.exit_code == 2
    assert "ISO-8601" in result.stderr
    assert "Traceback" not in result.stderr + result.stdout


def test_a_since_past_the_int_digit_limit_exits_2(login, monkeypatch) -> None:  # noqa: F811
    """A duration whose digits int() refuses is a refusal, not a traceback."""
    mock_platform(monkeypatch, _Script([]))

    result = runner.invoke(app, ["trace", "ls", "--since", f"{'9' * 5000}d"])

    assert result.exit_code == 2
    assert "ISO-8601" in result.stderr
    assert "Traceback" not in result.stderr + result.stdout


def test_sse_parser_frames() -> None:
    """Events dispatch on the blank line, joining multi-line data and skipping
    comments."""
    lines: Iterator[str] = iter(
        [
            "event: ready",
            'data: ["gateway_calls:u1"]',
            "",
            ": keep-alive",
            "data: first",
            "data: second",
            "",
            "event: heartbeat",
            "data: {}",
            "",
            "event: resync",
            "data: {}",
            "",
            "data: trailing",
        ]
    )

    assert list(_gateway_trace.iter_sse_events(lines)) == [
        ("ready", '["gateway_calls:u1"]'),
        ("message", "first\nsecond"),
        ("heartbeat", "{}"),
        ("resync", "{}"),
    ]


def test_an_empty_ready_waits_for_the_subject(login, monkeypatch) -> None:  # noqa: F811
    """A ready that omits this subject does not snapshot or reset the wait."""
    row = _record("c1", "2026-12-11T00:00:01Z")
    waits: list[float] = []
    monkeypatch.setattr(_gateway_trace.time, "sleep", waits.append)
    script = _Script(
        [
            _sse(
                "event: ready\ndata: []\n\n",
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n',
            ),
            _page(row),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters())
    lines = [next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["c1"]
    records = [seen for seen in script.seen if seen.url.path.endswith("/records")]
    assert len(records) == 1
    assert waits == [2.0]


def test_an_empty_snapshot_waits_for_a_server_timestamp(login, monkeypatch) -> None:  # noqa: F811
    """No rows leave the watermark unset, so the next wake sends no created_after."""
    later = _record("c2", "2026-12-11T00:01:30Z")
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)
    script = _Script(
        [
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(),
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(later),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters())
    lines = [next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["c2"]
    assert "created_after" not in script.seen[3].url.params


def test_an_empty_zero_tail_uses_the_server_date(login, monkeypatch) -> None:  # noqa: F811
    """`--tail 0` remembers the overlap once from Date, and the wake starts there."""
    already = _record("old", "2026-12-11T00:00:35Z")
    later = _record("c2", "2026-12-11T00:01:30Z")
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)
    script = _Script(
        [
            _sse(
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n',
                headers={"date": "Fri, 11 Dec 2026 00:00:40 GMT"},
            ),
            _page(already),
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(already, later),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=0))
    lines = [next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["c2"]
    overlap = script.seen[1]
    assert overlap.url.params["order"] == "asc"
    assert overlap.url.params["created_after"] == "2026-12-11T00:00:30Z"
    assert script.seen[3].url.params["created_after"] == "2026-12-11T00:00:30Z"


def test_a_zero_tail_follows_the_overlap_cursor(login, monkeypatch) -> None:  # noqa: F811
    """`--tail 0` remembers every overlap page, so the second page does not reprint."""
    first = _record("old", "2026-12-11T00:00:31Z")
    second = _record("older", "2026-12-11T00:00:39Z")
    later = _record("c2", "2026-12-11T00:01:30Z")
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)
    script = _Script(
        [
            _sse(
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n',
                headers={"date": "Fri, 11 Dec 2026 00:00:40 GMT"},
            ),
            _page(first, cursor="more"),
            _page(second),
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(first, second, later),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=0))
    lines = [next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["c2"]
    assert script.seen[2].url.params["cursor"] == "more"


def test_a_failed_overlap_page_keeps_the_seen_set_empty(login, monkeypatch) -> None:  # noqa: F811
    """A 503 on a later overlap page stores nothing from the page before it."""
    first = _record("old", "2026-12-11T00:00:31Z")
    waits: list[float] = []
    monkeypatch.setattr(_gateway_trace.time, "sleep", waits.append)
    script = _Script(
        [
            _sse(
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n',
                headers={"date": "Fri, 11 Dec 2026 00:00:40 GMT"},
            ),
            _page(first, cursor="more"),
            httpx.Response(503),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=0))
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert waits[0] == 2.0
    records = [seen for seen in script.seen if seen.url.path.endswith("/records")]
    assert len(records) == 2


def test_a_retry_keeps_the_first_date_anchor(login, monkeypatch) -> None:  # noqa: F811
    """A later ready keeps the first Date, so its later header does not move it."""
    later = _record("c2", "2026-12-11T00:00:35Z")
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)
    script = _Script(
        [
            _sse(
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n',
                headers={"date": "Fri, 11 Dec 2026 00:00:40 GMT"},
            ),
            httpx.Response(503),
            _sse(
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n',
                headers={"date": "Fri, 11 Dec 2026 00:01:40 GMT"},
            ),
            _page(),
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(later),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=0))
    lines = [next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["c2"]
    assert script.seen[3].url.params["created_after"] == "2026-12-11T00:00:30Z"


def test_an_empty_zero_tail_without_a_date_sends_no_bound(login, monkeypatch) -> None:  # noqa: F811
    """`--tail 0` with no Date header leaves the next wake unbounded."""
    later = _record("c2", "2026-12-11T00:01:30Z")
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)
    script = _Script(
        [
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(later),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=0))
    lines = [next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["c2"]
    assert "created_after" not in script.seen[2].url.params


def test_stream_subscribes_before_snapshot(login, monkeypatch) -> None:  # noqa: F811
    """The live stream opens and reaches `ready` before the first records read."""
    order: list[str] = []
    row = _record("c1", "2026-12-11T00:00:01Z")

    def answer(request: httpx.Request) -> httpx.Response:
        """Record which route was hit, and end the stream after one frame."""
        order.append(request.url.path.removeprefix(PREFIX))
        if request.url.path.endswith("/live/stream"):
            if order.count("/live/stream") > 1:
                return httpx.Response(401)
            return _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n')
        return _page(row)

    mock_platform(monkeypatch, answer)
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=20))
    lines = [next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert order[0] == "/live/stream"
    assert order[0] == "/live/stream" and "/records" not in order[0]
    assert order.index("/live/stream") < order.index("/settings/gateway-calls/records")
    assert [line["call_id"] for line in lines] == ["c1"]


def test_stream_dedups_the_overlap_window(login, monkeypatch) -> None:  # noqa: F811
    """A wake refetches from the watermark minus 10s and skips call ids already
    shown."""
    first = _record("c1", "2026-12-11T00:00:40Z")
    second = _record("c2", "2026-12-11T00:00:50Z")
    script = _Script(
        [
            _sse(
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n',
                f'data: ["gateway_calls:{USER}"]\n\n',
            ),
            _page(second, first),
            _page(first, second),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=20))
    lines = [next(found), next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["c1", "c2"]
    refetch = script.seen[2]
    assert refetch.url.params["order"] == "asc"
    assert refetch.url.params["created_after"] == "2026-12-11T00:00:40Z"


def test_seen_drops_ids_older_than_the_overlap() -> None:
    """A call behind the watermark by more than 10s leaves the dedup set."""
    window = _gateway_trace._Window()
    window.take([_record("old", "2026-12-11T00:00:40Z")], anchor=True)
    window.take([_record("new", "2026-12-11T00:01:30Z")], anchor=False)

    assert set(window.seen) == {"new"}
    again = window.take([_record("old", "2026-12-11T00:00:40Z")], anchor=False)
    assert [row["call_id"] for row in again] == ["old"]
    edge = window.take([_record("edge", "2026-12-11T00:01:19.400Z")], anchor=False)
    assert [row["call_id"] for row in edge] == ["edge"]
    assert "edge" in window.seen


def test_a_full_tail_stays_out_of_the_next_wake(login, monkeypatch) -> None:  # noqa: F811
    """A truncated tail walks older rows from its cursor, and the wake skips them."""
    older = _record("old", "2026-12-11T00:00:39Z")
    newest = _record("new", "2026-12-11T00:00:40Z")
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)
    script = _Script(
        [
            _sse(
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'
                f'data: ["gateway_calls:{USER}"]\n\n'
            ),
            _page(newest, cursor="older"),
            _page(older, newest),
            _page(older, newest),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=1))
    lines = [next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["new"]
    overlap = script.seen[2]
    assert overlap.url.params["order"] == "desc"
    assert overlap.url.params["cursor"] == "older"


def test_a_newer_row_on_the_overlap_page_is_printed(login, monkeypatch) -> None:  # noqa: F811
    """A call at 00:00:41 after a 00:00:40 tail is not on the older walk, and prints."""
    newest = _record("new", "2026-12-11T00:00:40Z")
    older = _record("old", "2026-12-11T00:00:39Z")
    arrived = _record("arrived", "2026-12-11T00:00:41Z")
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)
    script = _Script(
        [
            _sse(
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'
                f'data: ["gateway_calls:{USER}"]\n\n'
            ),
            _page(newest, cursor="older"),
            _page(older),
            _page(arrived),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=1))
    lines = [next(found), next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["new", "arrived"]


def test_a_row_indexed_after_the_snapshot_is_printed(login, monkeypatch) -> None:  # noqa: F811
    """A call indexed after the snapshot prints, even with an earlier time."""
    newest = _record("new", "2026-12-11T00:00:40Z")
    late = _record("late", "2026-12-11T00:00:39Z")
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)
    script = _Script(
        [
            _sse(
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'
                f'data: ["gateway_calls:{USER}"]\n\n'
            ),
            _page(newest, cursor="older"),
            _page(newest),
            _page(late),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=1))
    lines = [next(found), next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["new", "late"]


def test_the_floored_overlap_is_held(login, monkeypatch) -> None:  # noqa: F811
    """A row in the second the wake floors into is held, so it does not reprint."""
    newest = _record("new", "2026-12-11T00:00:40.400Z")
    sliver = _record("sliver", "2026-12-11T00:00:30.100Z")
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)
    script = _Script(
        [
            _sse(
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'
                f'data: ["gateway_calls:{USER}"]\n\n'
            ),
            _page(newest, cursor="older"),
            _page(sliver, newest),
            _page(sliver, newest),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=1))
    lines = [next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["new"]


def test_a_failed_overlap_lookup_retries_the_snapshot(login, monkeypatch) -> None:  # noqa: F811
    """A 503 while reading the overlap page leaves the snapshot unstarted."""
    newest = _record("new", "2026-12-11T00:00:40Z")
    older = _record("old", "2026-12-11T00:00:39Z")
    waits: list[float] = []
    monkeypatch.setattr(_gateway_trace.time, "sleep", waits.append)
    script = _Script(
        [
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(newest, cursor="older"),
            httpx.Response(503),
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(newest, cursor="older"),
            _page(older),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=1))
    lines = [next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["new"]
    assert waits[0] == 2.0


def test_snapshot_reads_one_page(login, monkeypatch) -> None:  # noqa: F811
    """The first window asks for one page of `--tail` rows and stops there."""
    row = _record("c1", "2026-12-11T00:00:01Z")
    script = _Script(
        [
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(row),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=7))
    lines = [next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["c1"]
    records = [seen for seen in script.seen if seen.url.path.endswith("/records")]
    assert len(records) == 1
    assert records[0].url.params["limit"] == "7"
    assert records[0].url.params["order"] == "desc"


def test_a_trimmed_tail_row_stays_out_of_the_wake(login, monkeypatch) -> None:  # noqa: F811
    """A short page's extra rows are remembered, so the wake skips them."""
    newest = _record("new", "2026-12-11T00:00:40Z")
    middle = _record("mid", "2026-12-11T00:00:39Z")
    kept = _record("kept", "2026-12-11T00:00:38Z")
    trimmed = _record("trim", "2026-12-11T00:00:37Z")
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)
    script = _Script(
        [
            _sse(
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'
                f'data: ["gateway_calls:{USER}"]\n\n'
            ),
            _page(newest, middle, cursor="older"),
            _page(kept, trimmed),
            _page(trimmed),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=3))
    lines = [next(found), next(found), next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["kept", "mid", "new"]


def test_a_follow_up_page_asks_only_for_the_rest(login, monkeypatch) -> None:  # noqa: F811
    """A short page asks the next one for the rows still missing from `--tail`."""
    newest = _record("new", "2026-12-11T00:00:40Z")
    middle = _record("mid", "2026-12-11T00:00:30Z")
    oldest = _record("old", "2026-12-11T00:00:20Z")
    script = _Script(
        [
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(newest, middle, cursor="older"),
            _page(oldest),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=3))
    lines = []
    with pytest.raises(_gateway_trace.TraceRefused):
        lines.extend(found)

    assert [line["call_id"] for line in lines] == ["old", "mid", "new"]
    assert script.seen[2].url.params["limit"] == "1"


def test_a_short_page_keeps_filling_the_tail(login, monkeypatch) -> None:  # noqa: F811
    """A page shorter than `--tail` follows the cursor until the tail is full."""
    newest = _record("new", "2026-12-11T00:00:40Z")
    middle = _record("mid", "2026-12-11T00:00:30Z")
    oldest = _record("old", "2026-12-11T00:00:20Z")
    script = _Script(
        [
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(newest, middle, cursor="older"),
            _page(oldest),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=3))
    lines = []
    with pytest.raises(_gateway_trace.TraceRefused):
        lines.extend(found)

    assert [line["call_id"] for line in lines] == ["old", "mid", "new"]


def test_wake_pages_until_the_cursor_ends(login, monkeypatch) -> None:  # noqa: F811
    """A wake follows `next_cursor` until a page names none."""
    rows = [_record(f"c{i}", f"2026-12-11T00:00:{i:02d}Z") for i in (1, 2)]
    script = _Script(
        [
            _sse(
                f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n',
                f'data: ["gateway_calls:{USER}"]\n\n',
            ),
            _page(),
            _page(rows[0], cursor="page-2"),
            _page(rows[1]),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)

    found = _gateway_trace.follow(login, _gateway_trace.Filters(tail=1))
    lines = [next(found), next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert [line["call_id"] for line in lines] == ["c1", "c2"]
    assert script.seen[3].url.params["cursor"] == "page-2"


def test_stream_stops_on_401_without_retrying(login, monkeypatch) -> None:  # noqa: F811
    """A revoked key fails at once: one request, no reconnect."""
    script = _Script([httpx.Response(401)])
    mock_platform(monkeypatch, script)

    with pytest.raises(_gateway_trace.TraceRefused, match="401"):
        list(_gateway_trace.follow(login, _gateway_trace.Filters()))

    assert len(script.seen) == 1


def test_stream_backs_off_after_503_then_recovers(login, monkeypatch) -> None:  # noqa: F811
    """A 503 reconnects once, after the first backoff step, and a later ready resets
    it."""
    waits: list[float] = []
    monkeypatch.setattr(_gateway_trace.time, "sleep", waits.append)
    row = _record("c1", "2026-12-11T00:00:01Z")
    script = _Script(
        [
            httpx.Response(503),
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(row),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)

    found = _gateway_trace.follow(login, _gateway_trace.Filters())
    lines = [next(found)]
    with pytest.raises(_gateway_trace.TraceRefused):
        next(found)

    assert waits == [2.0, 2.0]
    assert [line["call_id"] for line in lines] == ["c1"]


def test_stream_backs_off_when_the_stream_drops(login, monkeypatch) -> None:  # noqa: F811
    """A stream that dies before `ready` waits, then doubles the wait on the next
    drop."""

    def drop(request: httpx.Request) -> httpx.Response:
        """Close the socket mid-response."""
        raise httpx.ReadError("reset", request=request)

    waits: list[float] = []
    monkeypatch.setattr(_gateway_trace.time, "sleep", waits.append)
    script = _Script([drop, drop, httpx.Response(401)])
    mock_platform(monkeypatch, script)

    with pytest.raises(_gateway_trace.TraceRefused):
        list(_gateway_trace.follow(login, _gateway_trace.Filters()))

    assert waits == [2.0, 4.0]


def test_this_key_sends_the_prefix_and_never_the_secret(login, monkeypatch) -> None:  # noqa: F811
    """`--this-key` filters on the 12 hex chars and neither request nor output holds
    the secret."""
    script = _Script(
        [
            httpx.Response(200, json={"record": True}),
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)

    result = runner.invoke(app, ["trace", "live", "--this-key"])

    assert result.exit_code == 2, result.output
    records = next(r for r in script.seen if r.url.path.endswith("/records"))
    assert records.url.params["se_key_prefix"] == "0123456789ab"
    assert SECRET not in str(records.url)
    assert SECRET not in result.output
    assert KEY not in result.output


def test_live_warns_when_recording_is_off(login, monkeypatch) -> None:  # noqa: F811
    """A caller whose recording switch is off hears so before the stream."""
    script = _Script(
        [
            httpx.Response(200, json={"record": False}),
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)

    result = runner.invoke(app, ["trace", "live"])

    assert result.exit_code == 2, result.output
    assert "se trace recording on" in result.stderr


def test_live_json_prints_one_object_per_call(login, monkeypatch) -> None:  # noqa: F811
    """`--json` writes NDJSON holding the call id and nothing of the key."""
    row = _record("c1", "2026-12-11T00:00:01Z")
    script = _Script(
        [
            httpx.Response(200, json={"record": True}),
            _sse(f'event: ready\ndata: ["gateway_calls:{USER}"]\n\n'),
            _page(row),
            httpx.Response(401),
        ]
    )
    mock_platform(monkeypatch, script)
    monkeypatch.setattr(_gateway_trace.time, "sleep", lambda _wait: None)

    result = runner.invoke(app, ["trace", "live", "--json"])

    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["call_id"] == "c1"


def test_ls_sends_filters_and_one_page(login, monkeypatch) -> None:  # noqa: F811
    """`se trace ls` carries every filter and prints one page plus its cursor."""
    rows = [
        _record("c1", "2026-12-11T00:00:02Z"),
        _record("c2", "2026-12-11T00:00:01Z"),
    ]
    script = _Script([_page(rows[0], cursor="next")])
    mock_platform(monkeypatch, script)

    result = runner.invoke(
        app,
        [
            "trace",
            "ls",
            "--key-kind",
            "se",
            "--session",
            "sess-1",
            "--saved-key",
            "anthropic",
            "--model",
            "sonnet",
            "--status",
            "success",
            "--since",
            "15m",
            "--limit",
            "1",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert [json.loads(line)["call_id"] for line in result.stdout.splitlines()] == [
        "c1"
    ]
    assert "next cursor: next" in result.stderr
    first = script.seen[0].url.params
    assert f"next page: --since {first['started_after']}" in result.stderr
    assert first["key_kind"] == "se"
    assert first["session"] == "sess-1"
    assert first["saved_key"] == "anthropic"
    assert first["model"] == "sonnet"
    assert first["status"] == "success"
    assert first["limit"] == "1"
    assert "started_after" in first
    assert len(script.seen) == 1


def test_a_fractional_since_keeps_its_microseconds(login, monkeypatch) -> None:  # noqa: F811
    """`--since` with a fraction of a second is sent whole, not floored."""
    script = _Script([_page()])
    mock_platform(monkeypatch, script)

    result = runner.invoke(
        app, ["trace", "ls", "--since", "2026-12-11T00:00:40.400000Z"]
    )

    assert result.exit_code == 0, result.output
    assert (
        script.seen[0].url.params["started_after"] == "2026-12-11T00:00:40.400000+00:00"
    )


def test_sessions_lists_groups(login, monkeypatch) -> None:  # noqa: F811
    """`se trace sessions` reads the sessions route and prints each group's count."""
    script = _Script(
        [
            httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "se_key_prefix": "0123456789ab",
                            "session": "sess-1",
                            "call_count": 3,
                            "cost_usd": 0.5,
                            "started_at": "2026-12-11T00:00:00Z",
                            "ended_at": "2026-12-11T00:05:00Z",
                            "last_created_at": "2026-12-11T00:05:00Z",
                        }
                    ],
                    "limit": 50,
                    "next_cursor": "sess-next",
                },
            )
        ]
    )
    mock_platform(monkeypatch, script)

    result = runner.invoke(app, ["trace", "sessions", "--key-prefix", "0123456789ab"])

    assert result.exit_code == 0, result.output
    assert "sess-1" in result.stdout
    assert "3" in result.stdout
    assert "next cursor: sess-next" in result.stderr
    assert script.seen[0].url.params["se_key_prefix"] == "0123456789ab"


def test_recording_reads_and_sets(login, monkeypatch) -> None:  # noqa: F811
    """`recording` reads the switch, and `on`/`off` write it."""
    script = _Script(
        [
            httpx.Response(200, json={"record": True}),
            httpx.Response(200, json={"record": False}),
            httpx.Response(200, json={"record": True}),
        ]
    )
    mock_platform(monkeypatch, script)

    status = runner.invoke(app, ["trace", "recording"])
    off = runner.invoke(app, ["trace", "recording", "off"])
    on = runner.invoke(app, ["trace", "recording", "on"])

    assert status.exit_code == off.exit_code == on.exit_code == 0
    assert "on" in status.stdout
    assert "off" in off.stdout
    assert [request.method for request in script.seen] == ["GET", "PUT", "PUT"]
    assert json.loads(script.seen[1].content) == {"record": False}
    assert json.loads(script.seen[2].content) == {"record": True}


def test_a_non_json_body_exits_2(login, monkeypatch) -> None:  # noqa: F811
    """A 200 whose body is not JSON is a refusal, with no traceback."""
    script = _Script([httpx.Response(200, text="<html>down</html>")])
    mock_platform(monkeypatch, script)

    result = runner.invoke(app, ["trace", "recording"])

    assert result.exit_code == 2
    assert "not JSON" in result.stderr
    assert "Traceback" not in result.stderr + result.stdout


def test_a_wrong_shape_exits_2(login, monkeypatch) -> None:  # noqa: F811
    """A 200 whose JSON lacks the expected fields is a refusal, with no traceback."""
    script = _Script(
        [
            httpx.Response(200, json={}),
            httpx.Response(200, json={"record": "false"}),
            httpx.Response(200, json=[]),
            httpx.Response(200, json={"items": {}}),
        ]
    )
    mock_platform(monkeypatch, script)

    recording = runner.invoke(app, ["trace", "recording"])
    string_record = runner.invoke(app, ["trace", "recording"])
    deletion = runner.invoke(app, ["trace", "delete", "--status"])
    page = runner.invoke(app, ["trace", "ls"])

    for result in (recording, string_record, deletion, page):
        assert result.exit_code == 2, result.output
        assert "Traceback" not in result.stderr + result.stdout


def test_delete_status_reads_without_posting(login, monkeypatch) -> None:  # noqa: F811
    """`delete --status` reads the deletion and never requests one."""
    script = _Script([httpx.Response(200, json={"requested": False, "pending": False})])
    mock_platform(monkeypatch, script)

    result = runner.invoke(app, ["trace", "delete", "--status"])

    assert result.exit_code == 0, result.output
    assert "not requested" in result.stdout
    assert script.seen[0].method == "GET"


def test_delete_requires_yes_when_not_interactive(login, monkeypatch) -> None:  # noqa: F811
    """Without `--yes` and without a terminal, deletion is refused and nothing is
    posted."""
    script = _Script([])
    mock_platform(monkeypatch, script)

    result = runner.invoke(app, ["trace", "delete"])

    assert result.exit_code == 1
    assert script.seen == []


def test_delete_yes_posts(login, monkeypatch) -> None:  # noqa: F811
    """`--yes` requests deletion and reports it pending."""
    script = _Script([httpx.Response(200, json={"requested": True, "pending": True})])
    mock_platform(monkeypatch, script)

    result = runner.invoke(app, ["trace", "delete", "--yes"])

    assert result.exit_code == 0, result.output
    assert "pending" in result.stdout
    assert script.seen[0].method == "POST"


def test_parse_se_key_prefix() -> None:
    """The prefix is the 12 hex chars, and anything else parses to nothing."""
    assert _gateway_trace.parse_se_key_prefix(KEY) == "0123456789ab"
    assert (
        _gateway_trace.parse_se_key_prefix("ge-sk-ABCDEF012345.secret")
        == "abcdef012345"
    )
    assert _gateway_trace.parse_se_key_prefix("sk-other") is None
    assert _gateway_trace.parse_se_key_prefix("ge-sk-short.secret") is None
