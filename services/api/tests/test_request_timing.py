"""Request timing stays isolated and never buffers a streaming response."""

import asyncio
import copy
import gc
import json
import logging
import subprocess
import sys
import time
import types
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask
from starlette.responses import Response

from ge_api import leaderboard_admission
from ge_api.db.tables import User
from ge_api.performance import (
    SLOW_STEP_CPU_SECONDS,
    RequestTimingMiddleware,
    TimedFastAPI,
    _count_gc,
    _TimedSteps,
    _timings,
    measure_stage,
    time_loop_steps,
)
from ge_api.testing import as_user


@pytest.mark.parametrize("retry", [False, True])
async def test_pool_timeout_records_wait_once_and_preserves_failure(
    database_url, monkeypatch, caplog, retry
):
    """A real exhausted pool records failed wait and a retry's acquisition once each."""
    from ge_api import performance
    from ge_api.db import session as database
    from ge_api.settings import ApiSettings

    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    create_engine = database.create_async_engine
    clock_seconds = 0.0
    measured_failures = []

    def create(url, **kwargs):
        """Use production engine wiring with a short test-only pool deadline."""
        return create_engine(url, pool_timeout=0.02, **kwargs)

    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_cloud_sql", None)
    monkeypatch.setattr(database, "create_async_engine", create)
    engine = database.get_engine(
        ApiSettings(
            _env_file=None,
            database_url=database_url,
            database_pool_size=1,
            database_max_overflow=0,
            cloud_sql_instance="",
        )
    )
    try:
        async with engine.connect() as held:
            acquire = engine.sync_engine.pool._do_get

            def checkout():
                """Advance a deterministic clock around real pool acquisition."""
                nonlocal clock_seconds
                try:
                    result = acquire()
                except sa.exc.TimeoutError:
                    clock_seconds += 0.25
                    raise
                clock_seconds += 0.125
                return result

            monkeypatch.setattr(performance, "perf_counter", lambda: clock_seconds)
            monkeypatch.setattr(engine.sync_engine.pool, "_do_get", checkout)

            async def app(scope, receive, send):
                """Let timeout escape, or release the slot and retry this session."""
                async with AsyncSession(engine) as session:
                    try:
                        await session.execute(sa.text("SELECT 1"))
                    except sa.exc.TimeoutError:
                        measured_failures.append(
                            performance._timings.get().db_connect_ms
                        )
                        if not retry:
                            raise
                        await held.close()
                        assert await session.scalar(sa.text("SELECT 1")) == 1
                await send(
                    {"type": "http.response.start", "status": 200, "headers": []}
                )
                await send({"type": "http.response.body", "body": b"ok"})

            async def receive():
                """Supply an empty body."""
                return {"type": "http.request", "body": b""}

            async def send(message):
                """Discard responses; the request log is the metric contract."""

            middleware = RequestTimingMiddleware(app)
            if retry:
                await middleware({"type": "http", "method": "GET"}, receive, send)
            else:
                with pytest.raises(sa.exc.TimeoutError, match="QueuePool limit"):
                    await middleware({"type": "http", "method": "GET"}, receive, send)
        line = _request_line(caplog)
        assert measured_failures == [250.0]
        assert line["db_connect_ms"] == (375.0 if retry else 250.0)
        assert line["status"] == (200 if retry else 500)
        assert line["db_queries"] == (1 if retry else 0)
    finally:
        await engine.dispose()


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


def _slow_steps(caplog) -> list[dict]:
    """The fields of each `loop_slow_step` line, in the order they were logged."""
    return [
        json.loads(record.getMessage().removeprefix("loop_slow_step "))
        for record in caplog.records
        if record.name == "uvicorn.error.ge_api.performance"
        and record.getMessage().startswith("loop_slow_step ")
    ]


def _hold_the_loop(seconds: float) -> None:
    """Spend *seconds* of this thread's CPU without yielding to the loop."""
    until = time.thread_time() + seconds
    while time.thread_time() < until:
        pass


async def test_a_step_that_holds_the_loop_logs_one_line_naming_its_coroutine(caplog):
    """A task step over `SLOW_STEP_CPU_SECONDS` of CPU logs one `loop_slow_step` line
    naming its coroutine and where it stopped; the task's fast last step logs none."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    async def busy() -> None:
        """Hold the loop past the threshold, then end in a fast step."""
        _hold_the_loop(SLOW_STEP_CPU_SECONDS + 0.05)
        await asyncio.sleep(0)

    stop = time_loop_steps(asyncio.get_running_loop())
    try:
        await asyncio.create_task(busy(), name="busy-task")
    finally:
        stop()
    (line,) = _slow_steps(caplog)
    assert set(line) == {"cpu_ms", "wall_ms", "gc_ms", "task", "route", "coro", "at"}
    assert line["task"] == "busy-task"
    assert line["coro"].endswith(".busy")
    assert ".busy:" in line["at"][0]
    assert line["cpu_ms"] >= (SLOW_STEP_CPU_SECONDS + 0.05) * 1000
    assert line["route"] is None


async def test_steps_under_the_threshold_log_nothing_however_many_there_are(caplog):
    """Five steps of 0.3 x the threshold each log nothing, though together they pass
    it, since the line measures one step, never a task's total."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    async def steady() -> None:
        """Compute in five short steps, yielding to the loop between them."""
        for _ in range(5):
            _hold_the_loop(SLOW_STEP_CPU_SECONDS * 0.3)
            await asyncio.sleep(0)

    stop = time_loop_steps(asyncio.get_running_loop())
    try:
        await asyncio.create_task(steady())
    finally:
        stop()
    assert _slow_steps(caplog) == []


async def test_a_collection_inside_a_slow_step_is_counted_in_its_gc_ms(caplog):
    """A GC pass the loop thread runs inside a slow step counts in that step's `gc_ms`,
    so the line shows when the collector caused a stall."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    collected_ms: list[float] = []

    async def collects() -> None:
        """Make cyclic garbage, collect it, then hold the loop past the threshold."""
        garbage: list[list[object]] = [[] for _ in range(200_000)]
        for item in garbage:
            item.append(item)
        del garbage
        started = time.perf_counter()
        gc.collect()
        collected_ms.append((time.perf_counter() - started) * 1000)
        _hold_the_loop(SLOW_STEP_CPU_SECONDS + 0.05)
        await asyncio.sleep(0)

    stop = time_loop_steps(asyncio.get_running_loop())
    try:
        await asyncio.create_task(collects())
    finally:
        stop()
    (line,) = _slow_steps(caplog)
    assert line["gc_ms"] >= collected_ms[0] * 0.8 > 0


async def test_a_slow_step_inside_a_request_names_its_route_template(caplog):
    """A slow step in a request's task carries the route template, never the path, so
    the line names no id the URL held."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    app = TimedFastAPI()

    @app.get("/things/{thing_id}")
    async def thing(thing_id: str) -> dict[str, str]:
        """Hold the loop past the threshold, as a slow handler would."""
        _hold_the_loop(SLOW_STEP_CPU_SECONDS + 0.05)
        await asyncio.sleep(0)
        return {"thing": thing_id}

    stop = time_loop_steps(asyncio.get_running_loop())
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Uvicorn runs each request in a task of its own, as this does.
            response = await asyncio.create_task(client.get("/things/thing-7f3a"))
    finally:
        stop()
    assert response.status_code == 200
    (line,) = _slow_steps(caplog)
    assert line["route"] == "/things/{thing_id}"
    assert "thing-7f3a" not in json.dumps(line)


async def test_a_slow_step_that_ends_its_request_still_names_its_route(caplog):
    """A handler that computes and returns without awaiting ends its slow step after the
    middleware's `finally`, so the request's route must outlive that `finally`."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    app = TimedFastAPI()

    @app.get("/sums/{sum_id}")
    async def total(sum_id: str) -> dict[str, str]:
        """Hold the loop past the threshold and return without yielding."""
        _hold_the_loop(SLOW_STEP_CPU_SECONDS + 0.05)
        return {"sum": sum_id}

    stop = time_loop_steps(asyncio.get_running_loop())
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await asyncio.create_task(client.get("/sums/sum-9c1d"))
    finally:
        stop()
    assert response.status_code == 200
    (line,) = _slow_steps(caplog)
    assert line["route"] == "/sums/{sum_id}"


async def test_a_task_factory_set_before_the_timer_still_builds_tasks_and_comes_back(
    caplog,
):
    """The timer hands each wrapped coroutine to a factory set before it, and stopping
    the timer restores that factory instead of clearing it."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    loop = asyncio.get_running_loop()
    built: list[object] = []

    def factory(loop, coro, **kwargs):
        """Record each coroutine it is handed, then build the task as asyncio would."""
        built.append(coro)
        return asyncio.Task(coro, loop=loop, **kwargs)

    async def busy() -> None:
        """Hold the loop past the threshold in one step."""
        _hold_the_loop(SLOW_STEP_CPU_SECONDS + 0.05)

    loop.set_task_factory(factory)
    try:
        stop = time_loop_steps(loop)
        await asyncio.create_task(busy())
        stop()
        assert loop.get_task_factory() is factory
    finally:
        loop.set_task_factory(None)
    assert [type(coro) for coro in built] == [_TimedSteps]
    (line,) = _slow_steps(caplog)
    assert line["coro"].endswith(".busy")
    # busy() ended in its slow step, so no suspended frame is left to name.
    assert line["at"] == []


async def test_a_slow_step_that_stops_in_a_generator_coroutine_names_its_frame(caplog):
    """The frame chain follows a generator-based coroutine too, so `at` ends where the
    task really stopped."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    @types.coroutine
    def pause():
        """Yield to the loop once, as a generator-based coroutine does."""
        yield

    async def busy() -> None:
        """Hold the loop past the threshold, then stop inside `pause`."""
        _hold_the_loop(SLOW_STEP_CPU_SECONDS + 0.05)
        await pause()

    stop = time_loop_steps(asyncio.get_running_loop())
    try:
        await asyncio.create_task(busy())
    finally:
        stop()
    (line,) = _slow_steps(caplog)
    assert ".busy:" in line["at"][0]
    assert ".pause:" in line["at"][-1]


def test_copying_a_timed_coroutine_does_not_recurse():
    """`copy.copy` asks a fresh instance, its slot still unset, for `__setstate__`; the
    wrapper must answer with AttributeError, not recurse."""

    async def idle() -> None:
        """Do nothing; only its frame matters here."""

    coro = idle()
    try:
        copied = copy.copy(_TimedSteps(coro))
        assert copied.cr_frame is coro.cr_frame
    finally:
        coro.close()


async def test_a_second_timer_on_one_loop_leaves_the_first_in_charge(caplog):
    """Two lifespans on one loop install the timer twice; the second adds nothing, so a
    slow step logs one line and the GC callback is registered once."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    loop = asyncio.get_running_loop()

    async def busy() -> None:
        """Hold the loop past the threshold in one step."""
        _hold_the_loop(SLOW_STEP_CPU_SECONDS + 0.05)

    stop_first = time_loop_steps(loop)
    try:
        stop_second = time_loop_steps(loop)
        try:
            await asyncio.create_task(busy())
            assert gc.callbacks.count(_count_gc) == 1
        finally:
            stop_second()
    finally:
        stop_first()
    assert len(_slow_steps(caplog)) == 1
    assert loop.get_task_factory() is None
    assert _count_gc not in gc.callbacks


def _users_shape(*features: str) -> str:
    """A typed users read, named from the model rather than from SQL text."""
    return " ".join(("select", User.__table__.fullname, *features))


def _api_lines(caplog) -> list[tuple[logging.LogRecord, dict]]:
    """Each `api_request` record and the object it logged."""
    lines = []
    for record in caplog.records:
        if record.name != "uvicorn.error.ge_api.performance":
            continue
        if record.message.startswith("api_request "):
            lines.append(
                (record, json.loads(record.message.removeprefix("api_request ")))
            )
    return lines


def _assert_ledger_row(row: dict, *, sqlstate: str | None = None) -> None:
    """One shape carries the ledger fields and a UTC interval, never a wait."""
    keys = [
        "shape",
        "count",
        "total_ms",
        "longest_ms",
        "started_at",
        "ended_at",
        "backend_pid",
    ]
    if sqlstate is not None:
        keys.append("sqlstate")
    assert list(row) == keys
    assert isinstance(row["count"], int) and row["count"] >= 1
    assert isinstance(row["total_ms"], int | float)
    assert isinstance(row["longest_ms"], int | float)
    assert isinstance(row["backend_pid"], int)
    assert row["started_at"].endswith("Z") and "+00:00" not in row["started_at"]
    assert row["ended_at"].endswith("Z") and "+00:00" not in row["ended_at"]
    assert row["started_at"] <= row["ended_at"]
    assert row["total_ms"] + 0.05 >= row["longest_ms"]
    if sqlstate is None:
        assert "sqlstate" not in row
    else:
        assert row["sqlstate"] == sqlstate


def _assert_timing_header(messages: list[dict]) -> None:
    """Server-Timing stays the five durations and carries no statement text."""
    header = dict(messages[0]["headers"])[b"server-timing"].decode()
    names = [part.split(";dur=")[0] for part in header.split(", ")]
    assert names == ["api", "db", "db_connect", "auth", "queue"]
    assert "db_statements" not in header
    assert "select" not in header


def _header_db_ms(messages: list[dict]) -> float:
    """The db duration captured when response headers were sent."""
    header = dict(messages[0]["headers"])[b"server-timing"].decode()
    for part in header.split(", "):
        name, _, value = part.partition(";dur=")
        if name == "db":
            return float(value)
    raise AssertionError(header)


async def _ok(send) -> None:
    """Close a probe response."""
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def _one_request(app) -> list[dict]:
    """Run one middleware request and return its response messages."""
    messages: list[dict] = []

    async def receive():
        """Supply an empty request body."""
        return {"type": "http.request", "body": b""}

    async def send(message):
        """Retain the emitted response messages."""
        messages.append(message)

    await RequestTimingMiddleware(app)(
        {
            "type": "http",
            "method": "GET",
            "path": "/probe",
            "query_string": b"",
            "route": SimpleNamespace(path="/probe"),
        },
        receive,
        send,
    )
    return messages


async def test_a_slow_request_groups_statement_shapes_and_the_next_keeps_its_own(
    engine, caplog
):
    """A slow request groups shapes; the next slow request keeps its own counts."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    users = _users_shape()
    locked = _users_shape("for_update", "nowait")

    async def grouped(scope, receive, send):
        """Three user reads, one lock, and a sleep that crosses one second."""
        async with AsyncSession(engine) as session:
            for _ in range(3):
                await session.execute(
                    sa.select(User.user_id).where(User.user_id == "missing-ledger-user")
                )
            await session.execute(
                sa.select(User.user_id)
                .where(User.user_id == "missing-ledger-user")
                .with_for_update(nowait=True)
            )
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))
        await _ok(send)

    async def alone(scope, receive, send):
        """One user read and a sleep, with none of the previous request's locks."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "missing-ledger-user")
            )
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))
        await _ok(send)

    first_messages = await _one_request(grouped)
    second_messages = await _one_request(alone)
    (first_record, first), (second_record, second) = _api_lines(caplog)
    assert first["db_queries"] == 5
    assert second["db_queries"] == 2
    assert first["db_ms"] >= 1000
    assert second["db_ms"] >= 1000
    assert "db_statements" in first
    assert "db_statements" in second
    first_rows = first["db_statements"]
    second_rows = second["db_statements"]
    assert first_rows[0]["shape"] == "unclassified"
    assert first_rows[0]["total_ms"] > max(row["total_ms"] for row in first_rows[1:])
    assert {row["shape"]: row["count"] for row in first_rows} == {
        "unclassified": 1,
        users: 3,
        locked: 1,
    }
    assert {row["shape"]: row["count"] for row in second_rows} == {
        "unclassified": 1,
        users: 1,
    }
    for row in (*first_rows, *second_rows):
        _assert_ledger_row(row)
    for line, rows in ((first, first_rows), (second, second_rows)):
        assert abs(sum(row["total_ms"] for row in rows) - line["db_ms"]) < 1
    _assert_timing_header(first_messages)
    _assert_timing_header(second_messages)
    assert "pg_sleep" not in first_record.message
    assert "pg_sleep" not in second_record.message
    assert "SELECT" not in first_record.message
    assert "SELECT" not in second_record.message


async def test_the_statement_ledger_hides_bind_literal_and_error_text(engine, caplog):
    """A slow request's line has shapes and none of the bind, literal, or error text."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    bind = "ledger-bind-9f3c1a"
    literal = "ledger-literal-9f3c1a"
    error = "ledger-error-9f3c1a"

    async def app(scope, receive, send):
        """Read with a bind and a literal, sleep, then fail a cast of the sentinel."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id, sa.literal(literal)).where(User.user_id == bind)
            )
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))
            try:
                await session.execute(
                    sa.text("SELECT CAST('ledger-error-9f3c1a' AS integer)")
                )
            except sa.exc.DBAPIError:
                await session.rollback()
        await _ok(send)

    await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 3
    assert line["db_ms"] >= 1000
    assert "db_statements" in line
    rows = {row["shape"]: row for row in line["db_statements"]}
    assert rows[_users_shape()]["count"] == 1
    assert rows["unclassified"]["count"] == 2
    for row in line["db_statements"]:
        _assert_ledger_row(row)
        assert row.get("sqlstate") != "22P02"
    for secret in (
        bind,
        literal,
        error,
        "22P02",
        "invalid input syntax",
        "SELECT",
        "pg_sleep",
    ):
        assert secret not in record.message


async def test_overlapping_statement_ledgers_stay_separate(engine, caplog):
    """Two requests open together each keep the user reads they started."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    users = _users_shape()

    async def read(count: int) -> None:
        """Read users `count` times, then sleep past the threshold."""

        async def app(scope, receive, send):
            """Run this request's own statements."""
            async with AsyncSession(engine) as session:
                for _ in range(count):
                    await session.execute(
                        sa.select(User.user_id).where(User.user_id == "overlap-user")
                    )
                await session.execute(sa.text("SELECT pg_sleep(1.05)"))
            await _ok(send)

        await _one_request(app)

    await asyncio.gather(read(2), read(5))
    lines = _api_lines(caplog)
    assert len(lines) == 2
    counts = []
    for record, line in lines:
        assert line["db_queries"] in (3, 6)
        assert "db_statements" in line
        assert line["db_ms"] >= 1000
        rows = line["db_statements"]
        assert {row["shape"]: row["count"] for row in rows}[users] in (2, 5)
        assert {row["shape"]: row["count"] for row in rows}["unclassified"] == 1
        for row in rows:
            _assert_ledger_row(row)
        counts.append(next(row["count"] for row in rows if row["shape"] == users))
        assert "SELECT" not in record.message
        assert "pg_sleep" not in record.message
        assert line["db_queries"] == counts[-1] + 1
    assert sorted(counts) == [2, 5]


async def test_an_ordinary_request_omits_the_statement_ledger(engine, caplog):
    """A request under the driver threshold logs no statement ledger."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    async def app(scope, receive, send):
        """Read one user and answer."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "ordinary-user")
            )
        await _ok(send)

    messages = await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 1
    assert line["db_ms"] < 1000
    assert "db_statements" not in line
    assert "db_statements" not in record.message
    _assert_timing_header(messages)


async def test_a_lock_refusal_records_sqlstate_and_a_successful_wait_records_neither(
    engine, caplog
):
    """A refused lock records 55P03; a finished wait records neither."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    key = 3232323232323
    advisory = "select pg_advisory_lock"

    async with engine.connect() as holder:
        await holder.execute(sa.text("SELECT pg_advisory_lock(:k)"), {"k": key})
        try:

            async def refused(scope, receive, send):
                """Sleep, then hit the held advisory lock under a short timeout."""
                async with AsyncSession(engine) as session:
                    await session.execute(sa.text("SELECT pg_sleep(1.05)"))
                    await session.execute(sa.text("SET lock_timeout = '200ms'"))
                    try:
                        await session.execute(sa.select(sa.func.pg_advisory_lock(key)))
                    except sa.exc.DBAPIError:
                        await session.rollback()
                await _ok(send)

            await _one_request(refused)
            (refused_record, refused_line) = _api_lines(caplog)[0]
            assert refused_line["db_queries"] == 3
            assert refused_line["db_ms"] >= 1000
            assert "db_statements" in refused_line
            refused_rows = {row["shape"]: row for row in refused_line["db_statements"]}
            assert refused_rows["unclassified"]["count"] == 2
            _assert_ledger_row(refused_rows["unclassified"])
            _assert_ledger_row(refused_rows[advisory], sqlstate="55P03")
            assert refused_rows[advisory]["count"] == 1
            assert "wait_ms" not in refused_record.message
            assert str(key) not in refused_record.message
            assert "SELECT" not in refused_record.message
            assert "pg_sleep" not in refused_record.message
            assert (
                "canceling statement due to lock timeout" not in refused_record.message
            )

            async def waited(scope, receive, send):
                """Wait out the advisory lock with no timeout, then sleep."""
                async with AsyncSession(engine) as session:
                    await session.execute(sa.text("SET lock_timeout = 0"))
                    await session.execute(sa.select(sa.func.pg_advisory_lock(key)))
                    await session.execute(sa.text("SELECT pg_sleep(1.05)"))
                await _ok(send)

            async def release() -> None:
                """Unlock on the holder after the waiter has blocked."""
                await asyncio.sleep(0.3)
                await holder.execute(
                    sa.text("SELECT pg_advisory_unlock(:k)"), {"k": key}
                )

            async def waited_request() -> None:
                """The request that blocks on the advisory lock."""
                await _one_request(waited)

            await asyncio.gather(waited_request(), release())

        finally:
            await holder.execute(sa.text("SELECT pg_advisory_unlock_all()"))

    waited_record, waited_line = _api_lines(caplog)[1]
    assert waited_line["db_queries"] == 3
    assert waited_line["db_ms"] >= 1000
    assert "db_statements" in waited_line
    waited_rows = {row["shape"]: row for row in waited_line["db_statements"]}
    assert waited_rows["unclassified"]["count"] == 2
    assert waited_rows[advisory]["count"] == 1
    _assert_ledger_row(waited_rows["unclassified"])
    _assert_ledger_row(waited_rows[advisory])
    assert "sqlstate" not in waited_rows[advisory]
    assert "wait_ms" not in waited_record.message
    assert str(key) not in waited_record.message


async def test_sql_after_the_final_body_cannot_open_the_statement_ledger(
    engine, caplog
):
    """SQL after the final body cannot open a ledger; counters still include it."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    async def slow() -> None:
        """Sleep after the response body has already been sent."""
        async with AsyncSession(engine) as session:
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))

    async def app(scope, receive, send):
        """Read one user, answer, then let the background sleep run."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "post-body-user")
            )
        await Response(b"ok", background=BackgroundTask(slow))(scope, receive, send)

    messages = await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 2
    assert line["db_ms"] >= 1000
    assert "db_statements" not in line
    assert "db_statements" not in record.message
    assert "SELECT" not in record.message
    assert "pg_sleep" not in record.message
    _assert_timing_header(messages)
    assert _header_db_ms(messages) < 1000


async def test_a_slow_response_freezes_its_ledger_before_later_sql(engine, caplog):
    """Rows freeze on the final body; a background read cannot join them."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    users = _users_shape()

    async def later() -> None:
        """Read one more user after the body has been sent."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "frozen-user")
            )

    async def app(scope, receive, send):
        """Sleep past the threshold, answer, then read once more in the background."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "frozen-user")
            )
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "frozen-user")
            )
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))
        await Response(b"ok", background=BackgroundTask(later))(scope, receive, send)

    messages = await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 4
    assert line["db_ms"] >= 1000
    assert "db_statements" in line
    rows = {row["shape"]: row for row in line["db_statements"]}
    assert rows[users]["count"] == 2
    assert rows["unclassified"]["count"] == 1
    assert set(rows) == {users, "unclassified"}
    for row in line["db_statements"]:
        _assert_ledger_row(row)
    _assert_timing_header(messages)
    assert _header_db_ms(messages) >= 1000
    assert "SELECT" not in record.message
    assert "pg_sleep" not in record.message


async def test_a_detached_task_finds_the_statement_ledger_closed_and_empty(
    engine, caplog
):
    """A task created during the request finds the ledger closed and empty."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    users = _users_shape()

    async def phase(slow: bool) -> dict:
        """Record two calls, detach a third, and return that request's log line."""
        release = asyncio.Event()
        box: dict = {}

        async def later() -> None:
            """Read once more only after the caller releases this task."""
            await release.wait()
            async with AsyncSession(engine) as session:
                await session.execute(
                    sa.select(User.user_id).where(User.user_id == "detach-user")
                )
            box["ran"] = True

        async def app(scope, receive, send):
            """Record two driver calls, detach the third read, then finish or abort."""
            async with AsyncSession(engine) as session:
                await session.execute(
                    sa.select(User.user_id).where(User.user_id == "detach-user")
                )
                if slow:
                    await session.execute(sa.text("SELECT pg_sleep(1.05)"))
                else:
                    await session.execute(
                        sa.select(User.user_id).where(User.user_id == "detach-user")
                    )
            box["timings"] = _timings.get()
            box["task"] = asyncio.create_task(later())
            if slow:
                raise RuntimeError("abort-ledger")
            await _ok(send)

        timings = None
        try:
            if slow:
                with pytest.raises(RuntimeError, match="abort-ledger"):
                    await _one_request(app)
            else:
                await _one_request(app)
            timings = box["timings"]
            assert getattr(timings, "ledger_closed", False) is True
            assert timings.statements == {}
        finally:
            release.set()
            await box["task"]
        assert box["ran"] is True
        assert timings is not None
        assert timings.statements == {}
        return _api_lines(caplog)[-1][1]

    quiet = await phase(False)
    assert quiet["db_queries"] == 2
    assert quiet["db_ms"] < 1000
    assert "db_statements" not in quiet

    aborted = await phase(True)
    assert aborted["db_queries"] == 2
    assert aborted["db_ms"] >= 1000
    assert "db_statements" in aborted
    counts = {row["shape"]: row["count"] for row in aborted["db_statements"]}
    assert counts[users] == 1
    assert counts["unclassified"] == 1
    for row in aborted["db_statements"]:
        _assert_ledger_row(row)
