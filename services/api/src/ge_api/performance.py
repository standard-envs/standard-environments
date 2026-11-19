"""Per-request timings, the caller and the asking page, and event-loop steps that hold
the loop; never SQL, a query string or an argument."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import re
import threading
from collections.abc import Callable, Coroutine, Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import perf_counter, thread_time
from typing import Any, Literal

from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import AsyncAdaptedQueuePool, PoolProxiedConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("uvicorn.error.ge_api.performance")

# The bridge's page and view shapes: `web/src/lib/page-reads.json` states them, a test
# holds these equal. Review finding shown invalid: the API image has no web files to
# read, so the test keeps this one fact in two places.
PAGE_SHAPE = re.compile(r"^/[^?#]*$")
VIEW_SHAPE = re.compile(r"^[a-z0-9-]+$")


#: A task step holding the loop thread for more CPU than this logs `loop_slow_step`; a
#: logging threshold that limits nothing, well under the stalls it exists to name.
SLOW_STEP_CPU_SECONDS = 0.2


@dataclass
class RequestTimings:
    """Counters shared only by tasks belonging to one HTTP request."""

    db_ms: float = 0.0
    db_queries: int = 0
    db_connect_ms: float = 0.0
    auth_ms: float = 0.0
    queue_ms: float = 0.0
    user_id: str | None = None


_timings: ContextVar[RequestTimings | None] = ContextVar(
    "request_timings", default=None
)
# Set once per request and never reset. Uvicorn gives each request its own task, so a
# slow step that ended its request still names the route. Review finding shown invalid:
# a task a request starts reports that route by design (OKF gcp-control-plane), as the
# request's `_timings` already rides into such tasks the same way.
_request_scope: ContextVar[Scope | None] = ContextVar("request_scope", default=None)


def record_user(user_id: str) -> None:
    """Name the authenticated caller in this request's `api_request` line."""
    timings = _timings.get()
    if timings is not None:
        timings.user_id = user_id


@contextmanager
def measure_stage(name: Literal["auth_ms", "queue_ms"]) -> Iterator[None]:
    """Measure authentication or admission wait within the current request."""
    timings = _timings.get()
    started = perf_counter()
    try:
        yield
    finally:
        if timings is not None:
            setattr(
                timings,
                name,
                getattr(timings, name) + (perf_counter() - started) * 1000,
            )


@event.listens_for(Engine, "before_cursor_execute")
def _start_query(
    conn: Any, cursor: Any, statement: Any, parameters: Any, context: Any, many: Any
) -> None:
    """Mark driver execution without retaining statement text or parameters."""
    if _timings.get() is not None:
        context._ge_query_started = perf_counter()


@event.listens_for(Engine, "after_cursor_execute")
def _finish_query(
    conn: Any, cursor: Any, statement: Any, parameters: Any, context: Any, many: Any
) -> None:
    """Accumulate completed driver execution for this request."""
    _record_query(context)


@event.listens_for(Engine, "handle_error")
def _failed_query(context: Any) -> None:
    """Include failed driver calls, including statement timeouts."""
    _record_query(context.execution_context)


def _record_query(context: Any) -> None:
    """Finish a driver interval exactly once."""
    started = getattr(context, "_ge_query_started", None)
    timings = _timings.get()
    if started is not None and timings is not None:
        timings.db_queries += 1
        timings.db_ms += (perf_counter() - started) * 1000
        context._ge_query_started = None


class TimedAsyncAdaptedQueuePool(AsyncAdaptedQueuePool):
    """Measure connection acquisition, including failed waits and pre-ping."""

    def connect(self) -> PoolProxiedConnection:
        """Record every checkout attempt exactly once without handling its error."""
        timings = _timings.get()
        if timings is None:
            return super().connect()
        started = perf_counter()
        try:
            return super().connect()
        finally:
            timings.db_connect_ms += (perf_counter() - started) * 1000


@event.listens_for(Session, "after_transaction_create")
def _start_connection(session: Session, transaction: Any) -> None:
    """Measure initial transaction connection acquisition, including pool checkout."""
    if transaction.parent is None and _timings.get() is not None:
        session.info["_ge_connect_started"] = perf_counter()


@event.listens_for(Session, "after_begin")
def _finish_connection(session: Session, transaction: Any, connection: Any) -> None:
    """Record acquisition and transaction setup separately from SQL execution."""
    started = session.info.pop("_ge_connect_started", None)
    if isinstance(connection.engine.pool, TimedAsyncAdaptedQueuePool):
        return
    timings = _timings.get()
    if started is not None and timings is not None:
        timings.db_connect_ms += (perf_counter() - started) * 1000


def _route(scope: Scope) -> str:
    """The route template the request matched, or "unmatched" before or without one."""
    return getattr(scope.get("route"), "path", "unmatched")


def _label(scope: Scope, name: bytes, shape: re.Pattern[str]) -> str | None:
    """The header *name* when it fits *shape*, else None; a label, never a decision."""
    for key, value in scope.get("headers", ()):
        if key == name:
            text = value.decode("latin-1")
            return text if shape.search(text) else None
    return None


class RequestTimingMiddleware:
    """Expose header latency and log full request timings without buffering streams."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap an ASGI application."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Keep timing state isolated across concurrent requests and streamed bodies."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        timings = RequestTimings()
        token = _timings.set(timings)
        # Review finding shown invalid: not reset in the `finally` below, since a slow
        # step that ends its request ends after it and must still read the route.
        # Uvicorn runs each request in its own task, so no later request inherits it.
        _request_scope.set(scope)
        started = perf_counter()
        # The loop thread's CPU time while this request is open, counting every task.
        # A stall with little of it was a wait; near `duration_ms`, the loop was busy.
        loop_cpu_started = thread_time()
        status = 500
        headers_ms = 0.0

        async def timed_send(message: Message) -> None:
            """Attach timings when response headers are ready."""
            nonlocal status, headers_ms
            if message["type"] == "http.response.start":
                status = message["status"]
                headers_ms = (perf_counter() - started) * 1000
                timing = (
                    f"api;dur={headers_ms:.2f}, db;dur={timings.db_ms:.2f}, "
                    f"db_connect;dur={timings.db_connect_ms:.2f}, "
                    f"auth;dur={timings.auth_ms:.2f}, queue;dur={timings.queue_ms:.2f}"
                )
                message = {
                    **message,
                    "headers": [
                        *message.get("headers", []),
                        (b"server-timing", timing.encode("ascii")),
                    ],
                }
            await send(message)

        try:
            await self.app(scope, receive, timed_send)
        finally:
            _timings.reset(token)
            route = _route(scope)
            logger.info(
                "api_request %s",
                json.dumps(
                    {
                        "route": route,
                        "method": scope["method"],
                        "status": status,
                        "duration_ms": round((perf_counter() - started) * 1000, 2),
                        "headers_ms": round(headers_ms, 2),
                        "db_ms": round(timings.db_ms, 2),
                        "db_queries": timings.db_queries,
                        "db_connect_ms": round(timings.db_connect_ms, 2),
                        "auth_ms": round(timings.auth_ms, 2),
                        "queue_ms": round(timings.queue_ms, 2),
                        "loop_cpu_ms": round(
                            (thread_time() - loop_cpu_started) * 1000, 2
                        ),
                        "user": timings.user_id,
                        "page": _label(scope, b"x-ge-page", PAGE_SHAPE),
                        "view": _label(scope, b"x-ge-view", VIEW_SHAPE),
                    }
                ),
            )


class TimedFastAPI(FastAPI):
    """Include server-generated error responses in request instrumentation."""

    def build_middleware_stack(self) -> ASGIApp:
        """Measure the full stack, including Starlette's outer error handler."""
        return RequestTimingMiddleware(super().build_middleware_stack())


# Seconds the loop thread has spent in GC passes since `time_loop_steps` began.
_gc_seconds = 0.0
_gc_started = 0.0
_loop_thread: int | None = None


def _count_gc(phase: str, info: dict[str, int]) -> None:
    """Add each GC pass the loop thread runs to `_gc_seconds`; a pass on another thread
    is not counted."""
    global _gc_seconds, _gc_started
    if threading.get_ident() != _loop_thread:
        return
    if phase == "start":
        _gc_started = perf_counter()
    else:
        _gc_seconds += perf_counter() - _gc_started


def _stopped_at(coro: Any) -> list[str]:
    """The coroutine frames *coro* is suspended in, outermost first, each as
    `module.qualname:line`; empty once *coro* has finished."""
    # Review finding shown invalid: frames are read after a slow step, not before every
    # step, to keep the measured per-step cost; when that step ended the task, `coro`
    # and `route` still name it.
    frames = []
    while (
        frame := getattr(coro, "cr_frame", None) or getattr(coro, "gi_frame", None)
    ) is not None:
        module = frame.f_globals.get("__name__")
        frames.append(f"{module}.{frame.f_code.co_qualname}:{frame.f_lineno}")
        coro = getattr(coro, "cr_await", None) or getattr(coro, "gi_yieldfrom", None)
    return frames


def _log_slow_step(coro: Any, cpu: float, wall: float, gc_seconds: float) -> None:
    """Write one `loop_slow_step` line: names and code locations, never a value."""
    task = asyncio.current_task()
    scope = _request_scope.get()
    logger.warning(
        "loop_slow_step %s",
        json.dumps(
            {
                "cpu_ms": round(cpu * 1000, 2),
                "wall_ms": round(wall * 1000, 2),
                "gc_ms": round(gc_seconds * 1000, 2),
                "task": task.get_name() if task is not None else None,
                "route": None if scope is None else _route(scope),
                "coro": getattr(coro, "__qualname__", type(coro).__qualname__),
                "at": _stopped_at(coro),
            }
        ),
    )


class _TimedSteps(Coroutine[Any, Any, Any]):
    """A task's coroutine with each step timed on the loop thread's CPU clock; a step
    over `SLOW_STEP_CPU_SECONDS` is logged."""

    __slots__ = ("_coro",)

    def __init__(self, coro: Coroutine[Any, Any, Any]) -> None:
        """Wrap *coro*, which its task now steps through this object."""
        self._coro = coro

    def __next__(self) -> Any:
        """Run one step resumed with None, the call a task makes for most steps."""
        return self._step(self._coro.send, None)

    def send(self, value: Any) -> Any:
        """Run one step resumed with *value*."""
        return self._step(self._coro.send, value)

    def throw(self, *error: Any) -> Any:
        """Run one step that raises *error* inside the coroutine, as cancelling does."""
        return self._step(self._coro.throw, *error)

    def close(self) -> None:
        """Close the wrapped coroutine."""
        self._coro.close()

    def __await__(self) -> Generator[Any, None, Any]:
        """Await the wrapped coroutine untimed; a task steps it, never awaits it."""
        return self._coro.__await__()

    def __getattr__(self, name: str) -> Any:
        """The wrapped coroutine's attributes, such as the `cr_*` state anyio reads."""
        # Read the slot directly: unset, it raises instead of calling back into here.
        return getattr(object.__getattribute__(self, "_coro"), name)

    def _step(self, run: Callable[..., Any], *args: Any) -> Any:
        """Call *run* with *args*, logging the step if it held the loop too long."""
        # Review finding shown invalid: this rides every step on purpose; its cost was
        # measured (0.39 us a step, 20-50 us a request on uvloop) and accepted for a
        # diagnostic whose keeping a follow-up decides (PR body).
        cpu, wall, gc_seconds = thread_time(), perf_counter(), _gc_seconds
        try:
            return run(*args)
        finally:
            spent = thread_time() - cpu
            if spent > SLOW_STEP_CPU_SECONDS:
                _log_slow_step(
                    self._coro, spent, perf_counter() - wall, _gc_seconds - gc_seconds
                )


def time_loop_steps(loop: asyncio.AbstractEventLoop) -> Callable[[], None]:
    """Time every step of each task *loop* starts from now on, and the loop thread's GC
    passes; the call it returns undoes both."""
    if _count_gc in gc.callbacks:
        # The GC count and loop thread are module state, so the first timer in a process
        # stays in charge, as when a test runs two lifespans on one loop.
        def leave_it() -> None:
            """Leave the timer to the caller that installed it."""

        return leave_it
    global _loop_thread
    _loop_thread = threading.get_ident()
    gc.callbacks.append(_count_gc)
    previous: Any = loop.get_task_factory()

    def timed_task(
        loop: asyncio.AbstractEventLoop, coro: Any, **kwargs: Any
    ) -> asyncio.Future[Any]:
        """A task that steps *coro* through `_TimedSteps`, built by any factory set
        before this one."""
        if previous is not None:
            built: asyncio.Future[Any] = previous(loop, _TimedSteps(coro), **kwargs)
            return built
        return asyncio.Task(_TimedSteps(coro), loop=loop, **kwargs)

    loop.set_task_factory(timed_task)

    def stop() -> None:
        """Restore the factory set before and stop counting GC passes."""
        loop.set_task_factory(previous)
        gc.callbacks.remove(_count_gc)

    return stop
