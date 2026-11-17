"""Request timing stays isolated and never buffers a streaming response."""

import asyncio
import json
import logging
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import leaderboard_admission
from ge_api.performance import RequestTimingMiddleware, measure_stage
from ge_api.testing import as_user


def test_timing_logs_are_emitted_with_default_uvicorn_configuration():
    """The deployment's default server logging must retain timing records."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import uvicorn; from ge_api.performance import logger; "
            "uvicorn.Config('ge_api.main:app'); logger.info('api_request probe')",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "api_request probe" in result.stderr


@pytest.mark.parametrize(
    "route_template",
    ["/tasks/{task_id}", "/datasets/{dataset_id}/leaderboard"],
)
async def test_real_app_reports_route_template_and_timings(
    client, api_app, users, caplog, monkeypatch, route_template
):
    """Required and optional authentication dependencies report their measured wait."""
    from ge_api import performance

    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    clock_seconds = 0.0
    original_authenticate = api_app.state.services.identity.authenticate

    def clock():
        """Read the controlled clock without depending on authentication speed."""
        return clock_seconds

    async def authenticate(headers):
        """Advance 125 ms inside the real dependency's identity call."""
        nonlocal clock_seconds
        principal = await original_authenticate(headers)
        clock_seconds += 0.125
        return principal

    monkeypatch.setattr(performance, "perf_counter", clock)
    api_app.state.services = replace(
        api_app.state.services, identity=SimpleNamespace(authenticate=authenticate)
    )
    resource_id = "00000000-0000-0000-0000-000000000001"
    path = route_template.format(task_id=resource_id, dataset_id=resource_id)
    response = await client.get(path, headers=as_user("dev-admin"))
    assert response.status_code == 404
    for stage in ("api", "db", "db_connect", "auth", "queue"):
        assert f"{stage};dur=" in response.headers["server-timing"]
    assert "auth;dur=125.00" in response.headers["server-timing"]
    [record] = [
        record
        for record in caplog.records
        if record.name == "uvicorn.error.ge_api.performance"
    ]
    timing = json.loads(record.message.removeprefix("api_request "))
    assert timing["route"] == route_template
    assert timing["status"] == 404
    assert timing["db_queries"] > 0
    assert timing["auth_ms"] == 125.0
    assert timing["duration_ms"] == 125.0
    assert resource_id not in record.message


@pytest.mark.parametrize(
    ("headers", "user"),
    [
        (as_user("dev-admin"), "dev-admin"),
        ({"Authorization": "Bearer ge-sk-dev-contributor"}, "dev-contributor"),
        (as_user("nobody-at-all"), None),
    ],
)
async def test_the_request_line_names_its_caller(client, users, caplog, headers, user):
    """A browser session or an API key logs its account's id; an unknown caller, null.
    The dev provider falls back to a fixture with no header, so it names one."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    resource_id = "00000000-0000-0000-0000-000000000001"
    await client.get(f"/datasets/{resource_id}/leaderboard", headers=headers)
    [record] = [
        record
        for record in caplog.records
        if record.name == "uvicorn.error.ge_api.performance"
    ]
    assert json.loads(record.message.removeprefix("api_request "))["user"] == user


def _request_line(caplog) -> dict:
    """The one `api_request` line a request logged."""
    [record] = [
        record
        for record in caplog.records
        if record.name == "uvicorn.error.ge_api.performance"
    ]
    return json.loads(record.message.removeprefix("api_request "))


@pytest.mark.parametrize(
    ("headers", "page", "view"),
    [
        (
            {"x-ge-page": "/benchmarks/custom/abc", "x-ge-view": "leaderboard"},
            "/benchmarks/custom/abc",
            "leaderboard",
        ),
        ({}, None, None),
        ({"x-ge-page": "/runs?view=runs", "x-ge-view": "runs"}, None, "runs"),
        ({"x-ge-page": "/runs#top", "x-ge-view": "runs"}, None, "runs"),
        ({"x-ge-page": "runs", "x-ge-view": "runs"}, None, "runs"),
        ({"x-ge-page": "/runs", "x-ge-view": "Leaderboard"}, "/runs", None),
        ({"x-ge-page": "/runs", "x-ge-view": "two words"}, "/runs", None),
    ],
)
async def test_the_request_line_names_the_page_that_asked(
    client, users, caplog, headers, page, view
):
    """Well-formed bridge labels reach the line; any other value logs null."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    await client.get(
        "/datasets/00000000-0000-0000-0000-000000000001/leaderboard",
        headers={**as_user("dev-admin"), **headers},
    )
    line = _request_line(caplog)
    assert (line["page"], line["view"]) == (page, view)


def test_the_page_labels_use_the_shapes_the_web_registry_names():
    """The API's two shapes are the registry's, so bridge and API cannot drift."""
    from ge_api.performance import PAGE_SHAPE, VIEW_SHAPE

    registry = json.loads(
        (Path(__file__).parents[3] / "web/src/lib/page-reads.json").read_text()
    )
    assert (PAGE_SHAPE.pattern, VIEW_SHAPE.pattern) == (
        registry["page"],
        registry["view"],
    )


async def test_concurrent_requests_keep_separate_sql_timings(engine, caplog):
    """Each log contains only that request's queries and a route template."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    async def app(scope, receive, send):
        """Interleave independent database requests."""
        async with AsyncSession(engine) as session:
            with measure_stage("auth_ms"):
                await asyncio.sleep(0.001)
            for _ in range(scope["query_count"]):
                await session.execute(sa.text("SELECT pg_sleep(0.001)"))
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

    middleware = RequestTimingMiddleware(app)

    async def request(count):
        """Capture one request without an HTTP client's own scheduling."""
        messages = []

        async def receive():
            """Supply an empty request body."""
            return {"type": "http.request", "body": b""}

        async def send(message):
            """Retain the emitted response messages."""
            messages.append(message)

        await middleware(
            {
                "type": "http",
                "method": "GET",
                "path": "/probe/private-identifier",
                "query_string": b"secret=never-log",
                "query_count": count,
                "route": SimpleNamespace(path="/probe/{id}"),
            },
            receive,
            send,
        )
        return messages

    responses = await asyncio.gather(request(1), request(3))
    logs = [
        json.loads(record.message.removeprefix("api_request "))
        for record in caplog.records
        if record.name == "uvicorn.error.ge_api.performance"
    ]
    assert sorted(log["db_queries"] for log in logs) == [1, 3]
    assert all(log["route"] == "/probe/{id}" and log["db_ms"] > 0 for log in logs)
    assert all(log["auth_ms"] > 0 and log["db_connect_ms"] > 0 for log in logs)
    assert "private-identifier" not in caplog.text
    assert "never-log" not in caplog.text
    for messages in responses:
        assert b"server-timing" in dict(messages[0]["headers"])


async def test_the_request_line_counts_the_cpu_the_event_loop_spent(caplog):
    """`loop_cpu_ms` counts the loop thread's CPU while a request is open, so computing
    shows in it and waiting on a timer or the database does not."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    async def app(scope, receive, send):
        """Spin the CPU for 50 ms, or wait 50 ms on a timer."""
        if scope["path"] == "/busy":
            until = time.thread_time() + 0.05
            while time.thread_time() < until:
                pass
        else:
            await asyncio.sleep(0.05)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        """Supply an empty request body."""
        return {"type": "http.request", "body": b""}

    async def send(message):
        """Discard the response; only the log line matters here."""

    middleware = RequestTimingMiddleware(app)
    for path in ("/busy", "/waiting"):
        scope = {"type": "http", "method": "GET", "path": path, "query_string": b""}
        await middleware(scope, receive, send)
    busy, waiting = (
        json.loads(record.message.removeprefix("api_request "))["loop_cpu_ms"]
        for record in caplog.records
        if record.name == "uvicorn.error.ge_api.performance"
    )
    assert busy >= 45
    assert waiting < 20


async def test_timing_forwards_stream_chunks_before_completion():
    """Instrumentation must not wait for the entire SSE body before sending bytes."""
    messages = []

    async def app(scope, receive, send):
        """Check delivery while the response is still open."""
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"first", "more_body": True})
        assert messages[-1]["body"] == b"first"
        await send({"type": "http.response.body", "body": b"last"})

    async def receive():
        """Supply an empty request body."""
        return {"type": "http.request", "body": b""}

    async def send(message):
        """Deliver immediately into the recipient's buffer."""
        messages.append(message)

    await RequestTimingMiddleware(app)({"type": "http", "method": "GET"}, receive, send)
    assert [message.get("body") for message in messages[1:]] == [b"first", b"last"]


async def test_failed_sql_is_counted_and_request_context_is_reset(engine, caplog):
    """A database error is measured without leaking its SQL or the next operation."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    async def app(scope, receive, send):
        """Turn a failed database read into a normal error response."""
        async with AsyncSession(engine) as session:
            try:
                await session.execute(sa.text("SELECT 1 / 0"))
            except sa.exc.DBAPIError:
                await session.rollback()
        await send({"type": "http.response.start", "status": 503, "headers": []})
        await send({"type": "http.response.body", "body": b"unavailable"})

    async def receive():
        """Supply an empty body."""
        return {"type": "http.request", "body": b""}

    async def send(message):
        """Consume the error response."""
        pass

    await RequestTimingMiddleware(app)({"type": "http", "method": "GET"}, receive, send)
    async with engine.connect() as connection:
        await connection.execute(sa.text("SELECT 1"))
    [record] = [
        record
        for record in caplog.records
        if record.name == "uvicorn.error.ge_api.performance"
    ]
    timing = json.loads(record.message.removeprefix("api_request "))
    assert timing["db_queries"] == 1
    assert timing["db_ms"] > 0
    assert timing["status"] == 503
    assert "SELECT" not in record.message


async def test_unhandled_error_response_keeps_timings(api_app, caplog):
    """Unhandled failures keep the application's error body and request timings."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    @api_app.get("/timing-failure")
    async def fail():
        """Raise through the application's registered server error handler."""
        raise RuntimeError("private failure details")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        response = await client.get("/timing-failure")
    assert response.status_code == 500
    assert "private failure details" not in response.text
    assert "api;dur=" in response.headers["server-timing"]
    [record] = [
        record
        for record in caplog.records
        if record.name == "uvicorn.error.ge_api.performance"
    ]
    timing = json.loads(record.message.removeprefix("api_request "))
    assert timing["status"] == 500
    assert timing["route"] == "/timing-failure"
    assert timing["headers_ms"] > 0


@pytest.mark.parametrize("blocked_slot", ["principal", "process"])
async def test_leaderboard_queue_timing_measures_admission_only(
    client, users, monkeypatch, caplog, blocked_slot
):
    """Admission waits count toward queue time, while the following read does not."""
    from ge_api import performance
    from ge_api.routers import datasets

    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    clock_seconds = 0.0
    waiting = asyncio.Event()
    occupied_slot = asyncio.Semaphore(0)
    original_acquire = occupied_slot.acquire

    def clock():
        """Read the test-controlled performance clock."""
        return clock_seconds

    async def acquire():
        """Signal that the HTTP request reached the occupied admission slot."""
        waiting.set()
        return await original_acquire()

    async def missing_publication(_session, _dataset_id):
        """Spend one simulated second reading after admission."""
        nonlocal clock_seconds
        clock_seconds += 1.0
        return False

    monkeypatch.setattr(performance, "perf_counter", clock)
    monkeypatch.setattr(occupied_slot, "acquire", acquire)
    monkeypatch.setattr(datasets, "publication_exists", missing_publication)
    monkeypatch.setattr(leaderboard_admission, "PROCESS_SLOTS", asyncio.Semaphore(1))
    monkeypatch.setattr(leaderboard_admission, "PRINCIPAL_SLOTS", {})
    if blocked_slot == "principal":
        leaderboard_admission.PRINCIPAL_SLOTS["dev-admin"] = occupied_slot
    else:
        monkeypatch.setattr(leaderboard_admission, "PROCESS_SLOTS", occupied_slot)
    request = asyncio.create_task(
        client.get(
            "/datasets/00000000-0000-0000-0000-000000000001/leaderboard",
            headers=as_user("dev-admin"),
        )
    )
    await asyncio.wait_for(waiting.wait(), timeout=5)
    clock_seconds = 0.25
    occupied_slot.release()
    response = await request
    assert response.status_code == 404
    assert "queue;dur=250.00" in response.headers["server-timing"]
    [record] = [
        record
        for record in caplog.records
        if record.name == "uvicorn.error.ge_api.performance"
    ]
    timing = json.loads(record.message.removeprefix("api_request "))
    assert timing["queue_ms"] == 250.0
    assert timing["duration_ms"] == 1250.0
