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
from pathlib import Path

import httpx

from ge_api import performance
from ge_api.performance import (
    SLOW_STEP_CPU_SECONDS,
    RequestTimingMiddleware,
    TimedFastAPI,
    _count_gc,
    _TimedSteps,
    time_loop_steps,
)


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


async def test_the_request_line_carries_scrubber_and_bucket_time_and_secret_reads(
    caplog,
):
    """A request's scrubber and bucket stages and its counted vault reads reach its
    `api_request` line; a request that ran neither logs zeros."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    async def app(scope, receive, send):
        """On `/staged`, a 50 ms scrubber reading two secrets and sharing one, then a
        30 ms open."""
        if scope["path"] == "/staged":
            with performance.measure_stage("scrubber_ms"):
                performance.count_scrubber_secret()
                performance.count_scrubber_secret()
                performance.count_shared_secret()
                await asyncio.sleep(0.05)
            with performance.measure_stage("bucket_ms"):
                await asyncio.sleep(0.03)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        """Supply an empty request body."""
        return {"type": "http.request", "body": b""}

    async def send(message):
        """Discard the response; only the log line matters here."""

    middleware = RequestTimingMiddleware(app)
    for path in ("/staged", "/plain"):
        scope = {"type": "http", "method": "GET", "path": path, "query_string": b""}
        await middleware(scope, receive, send)
    staged, plain = (
        json.loads(record.message.removeprefix("api_request "))
        for record in caplog.records
        if record.name == "uvicorn.error.ge_api.performance"
    )
    assert staged["scrubber_ms"] >= 45
    assert (staged["scrubber_secrets"], staged["scrubber_shared"]) == (2, 1)
    assert staged["bucket_ms"] >= 25
    names = ("scrubber_ms", "scrubber_secrets", "scrubber_shared", "bucket_ms")
    assert [plain[name] for name in names] == [0, 0, 0, 0]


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


def _full_pass_lines(caplog) -> list[dict]:
    """The fields of each `gc_full_pass` line, in the order they were logged."""
    return [
        json.loads(record.getMessage().removeprefix("gc_full_pass "))
        for record in caplog.records
        if record.name == "uvicorn.error.ge_api.performance"
        and record.getMessage().startswith("gc_full_pass ")
    ]


def _usage(user, system, majflt, minflt, nvcsw, nivcsw, inblock):
    """One `getrusage` reading with the fields `gc_full_pass` differences."""
    return types.SimpleNamespace(
        ru_utime=user,
        ru_stime=system,
        ru_majflt=majflt,
        ru_minflt=minflt,
        ru_nvcsw=nvcsw,
        ru_nivcsw=nivcsw,
        ru_inblock=inblock,
    )


def _two_readings(monkeypatch) -> None:
    """Give the timer per-thread usage that reads two known values, one per call."""
    readings = iter(
        [_usage(1.0, 0.5, 10, 100, 3, 4, 7), _usage(1.25, 0.6, 12, 150, 6, 9, 15)]
    )
    monkeypatch.setattr(performance, "_THREAD_USAGE", 1)
    monkeypatch.setattr(
        performance,
        "resource",
        types.SimpleNamespace(getrusage=lambda _: next(readings)),
    )


async def test_a_full_collection_logs_one_gc_full_pass_line_with_its_thread_usage(
    caplog, monkeypatch
):
    """A full pass logs one `gc_full_pass` line when its step ends, with the collecting
    thread's usage across the pass; a young pass logs none."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    _two_readings(monkeypatch)
    logged_by_the_next_step: list[int] = []

    async def collects() -> None:
        """Run a young pass, then a full pass over 100 cycles, in separate steps."""
        gc.collect(0)
        await asyncio.sleep(0)
        cycles: list[list[object]] = [[] for _ in range(100)]
        for cycle in cycles:
            cycle.append(cycle)
        del cycles, cycle
        gc.collect(2)
        await asyncio.sleep(0)
        logged_by_the_next_step.append(len(_full_pass_lines(caplog)))

    gc.disable()
    stop = time_loop_steps(asyncio.get_running_loop())
    try:
        await asyncio.create_task(collects())
    finally:
        stop()
        gc.enable()
    assert logged_by_the_next_step == [1]
    (line,) = _full_pass_lines(caplog)
    assert 0 < line["wall_ms"] < 60_000
    assert line["allocated_blocks"] > 10_000
    assert line["collected"] >= 100
    del line["wall_ms"], line["allocated_blocks"], line["collected"]
    assert line == {
        "uncollectable": 0,
        "loop": True,
        "user_ms": 250.0,
        "system_ms": 100.0,
        "major_faults": 2,
        "minor_faults": 50,
        "voluntary_switches": 3,
        "involuntary_switches": 5,
        "blocks_in": 8,
    }


async def test_a_full_collection_on_another_thread_is_logged_off_the_loop(
    caplog, monkeypatch
):
    """A full pass another thread runs still holds the GIL against the loop, so it is
    logged too, flagged as not the loop's."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    _two_readings(monkeypatch)
    gc.disable()
    stop = time_loop_steps(asyncio.get_running_loop())
    try:
        await asyncio.create_task(asyncio.to_thread(gc.collect, 2))
    finally:
        stop()
        gc.enable()
    (line,) = _full_pass_lines(caplog)
    assert line["loop"] is False
    assert line["involuntary_switches"] == 5


async def test_without_per_thread_usage_a_full_pass_logs_its_usage_as_null(
    caplog, monkeypatch
):
    """Where the platform has no `RUSAGE_THREAD`, as on macOS, the line still logs the
    pass, with every usage field null."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    monkeypatch.setattr(performance, "_THREAD_USAGE", None)
    gc.disable()
    stop = time_loop_steps(asyncio.get_running_loop())
    try:
        await asyncio.create_task(asyncio.to_thread(gc.collect, 2))
    finally:
        stop()
        gc.enable()
    (line,) = _full_pass_lines(caplog)
    assert line["wall_ms"] > 0
    usage = ("user_ms", "system_ms", "major_faults", "minor_faults")
    usage += ("voluntary_switches", "involuntary_switches", "blocks_in")
    assert {name: line[name] for name in usage} == dict.fromkeys(usage)


async def test_a_full_pass_whose_start_came_before_the_timer_logs_nothing(caplog):
    """A full pass already under way when the timer was installed reaches the callback
    only at its stop; with no start to measure from, it keeps no record."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    gc.disable()
    stop = time_loop_steps(asyncio.get_running_loop())
    try:
        _count_gc("stop", {"generation": 2, "collected": 0, "uncollectable": 0})
    finally:
        stop()
        gc.enable()
    assert _full_pass_lines(caplog) == []
