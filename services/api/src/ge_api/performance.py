"""Per-request timings, the caller and the asking page; never SQL or a query string."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import perf_counter, thread_time
from typing import Any, Literal

from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("uvicorn.error.ge_api.performance")

# The bridge's page and view shapes: `web/src/lib/page-reads.json` states them, a test
# holds these equal. Review finding shown invalid: the API image has no web files to
# read, so the test keeps this one fact in two places.
PAGE_SHAPE = re.compile(r"^/[^?#]*$")
VIEW_SHAPE = re.compile(r"^[a-z0-9-]+$")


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


@event.listens_for(Session, "after_transaction_create")
def _start_connection(session: Session, transaction: Any) -> None:
    """Measure initial transaction connection acquisition, including pool checkout."""
    if transaction.parent is None and _timings.get() is not None:
        session.info["_ge_connect_started"] = perf_counter()


@event.listens_for(Session, "after_begin")
def _finish_connection(session: Session, transaction: Any, connection: Any) -> None:
    """Record acquisition and transaction setup separately from SQL execution."""
    started = session.info.pop("_ge_connect_started", None)
    timings = _timings.get()
    if started is not None and timings is not None:
        timings.db_connect_ms += (perf_counter() - started) * 1000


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
            route = getattr(scope.get("route"), "path", "unmatched")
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
