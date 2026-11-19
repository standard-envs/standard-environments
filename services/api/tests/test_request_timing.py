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

from ge_api import leaderboard_admission
from ge_api.performance import (
    SLOW_STEP_CPU_SECONDS,
    RequestTimingMiddleware,
    TimedFastAPI,
    _count_gc,
    _TimedSteps,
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
