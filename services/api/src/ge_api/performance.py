"""Per-request timings, the caller and the asking page, and event-loop steps that hold
the loop; never SQL, a query string or an argument."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import re
import resource
import sys
import threading
from collections.abc import Callable, Coroutine, Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import perf_counter, thread_time
from typing import Any, Literal

from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import AsyncAdaptedQueuePool, PoolProxiedConnection
from sqlalchemy.sql.dml import Delete, Insert, Update
from sqlalchemy.sql.elements import (
    BindParameter,
    ClauseElement,
    ColumnClause,
    TextClause,
)
from sqlalchemy.sql.functions import Function
from sqlalchemy.sql.schema import Table
from sqlalchemy.sql.selectable import CompoundSelect, ForUpdateArg, Select
from sqlalchemy.sql.visitors import iterate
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

#: 2026-11-19 POST `/forks/{fork_task_id}/update` status 200 `db_ms` p50 110.08 ms
#: against status 201 `db_ms` p50 8094.92 ms (n=73, queries p50 142).
STATEMENT_LEDGER_DB_MS = 1000.0

_LOCK_SQLSTATES = frozenset({"40P01", "55P03"})
_ADVISORY = frozenset(
    {
        "pg_advisory_lock",
        "pg_advisory_lock_shared",
        "pg_try_advisory_lock",
        "pg_try_advisory_lock_shared",
        "pg_advisory_xact_lock",
        "pg_advisory_xact_lock_shared",
        "pg_try_advisory_xact_lock",
        "pg_try_advisory_xact_lock_shared",
    }
)
_COMPOUND = {
    "UNION": "union",
    "UNION ALL": "union_all",
    "EXCEPT": "except",
    "EXCEPT ALL": "except_all",
    "INTERSECT": "intersect",
    "INTERSECT ALL": "intersect_all",
}
_known_tables: frozenset[int] | None = None


@dataclass
class _StatementTally:
    """One shape's calls and its longest interval, kept only on the request."""

    count: int
    total_ms: float
    longest_ms: float
    started_at: datetime
    ended_at: datetime
    backend_pid: int | None
    sqlstate: str | None


@dataclass
class _OpenInterval:
    """One driver call for this request.
    The clause stays until that call folds."""

    statement: Any
    finished: bool = False
    elapsed: float = 0.0
    started_at: datetime | None = None
    backend_pid: int | None = None
    sqlstate: str | None = None


@dataclass
class RequestTimings:
    """Counters shared only by tasks belonging to one HTTP request.
    A finished call stays raw until driver time passes the ledger threshold."""

    db_ms: float = 0.0
    db_queries: int = 0
    db_connect_ms: float = 0.0
    auth_ms: float = 0.0
    scrubber_ms: float = 0.0
    scrubber_secrets: int = 0
    scrubber_shared: int = 0
    bucket_ms: float = 0.0
    completion_outcome: str | None = None
    completion_stored_page_ms: float = 0.0
    completion_gap_ms: float = 0.0
    completion_source_job_ms: float = 0.0
    completion_agent_credential_ms: float = 0.0
    artifacts_outputs: bool | None = None
    artifacts_task_log: bool = False
    artifacts_paged: bool = False
    reader_ms: float = 0.0
    outputs_manifest_ms: float = 0.0
    outputs_dir_ms: float = 0.0
    outputs_sniff_ms: float = 0.0
    archive_scan_ms: float = 0.0
    output_files_count: int = 0
    output_archives_count: int = 0
    output_archives_bytes: int = 0
    output_refused_count: int = 0
    user_id: str | None = None
    statements: dict[str, _StatementTally] = field(default_factory=dict)
    ledger_closed: bool = False
    ledger_rows: list[dict[str, Any]] | None = None
    intervals: list[_OpenInterval] = field(default_factory=list)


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


def count_scrubber_secret() -> None:
    """Count one vault read a scrubber build made in this request."""
    timings = _timings.get()
    if timings is not None:
        timings.scrubber_secrets += 1


def count_shared_secret() -> None:
    """Count one saved key a scrubber build took from another build's running read."""
    timings = _timings.get()
    if timings is not None:
        timings.scrubber_shared += 1


def record_completion_outcome(outcome: str) -> None:
    """Name this completion preview's outcome in the request's `api_request` line."""
    timings = _timings.get()
    if timings is not None:
        timings.completion_outcome = outcome


def record_artifact_list_request(*, outputs: bool, task_log: bool, paged: bool) -> None:
    """Mark an artifact-listing request's flags on the `api_request` line."""
    timings = _timings.get()
    if timings is not None:
        timings.artifacts_outputs = outputs
        timings.artifacts_task_log = task_log
        timings.artifacts_paged = paged


def record_output_counts(
    *,
    files: int = 0,
    archives: int = 0,
    archive_bytes: int = 0,
    refused: int = 0,
) -> None:
    """Add unmasked output counts and archive bytes to this request's timings."""
    timings = _timings.get()
    if timings is not None:
        timings.output_files_count += files
        timings.output_archives_count += archives
        timings.output_archives_bytes += archive_bytes
        timings.output_refused_count += refused


@contextmanager
def measure_stage(
    name: Literal[
        "auth_ms",
        "scrubber_ms",
        "bucket_ms",
        "completion_stored_page_ms",
        "completion_gap_ms",
        "completion_source_job_ms",
        "completion_agent_credential_ms",
        "reader_ms",
        "outputs_manifest_ms",
        "outputs_dir_ms",
        "outputs_sniff_ms",
        "archive_scan_ms",
    ],
) -> Iterator[None]:
    """Add a stage's wall time to the current request."""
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
    """Mark one running driver call and hold its clause while the ledger is open."""
    timings = _timings.get()
    if timings is None:
        return
    context._ge_query_started = perf_counter()
    context._ge_query_wall = datetime.now(UTC)
    context._ge_open_interval = None
    if timings.ledger_closed or timings.ledger_rows is not None:
        return
    interval = _OpenInterval(statement=_compiled_statement(context))
    timings.intervals.append(interval)
    context._ge_open_interval = interval


@event.listens_for(Engine, "after_cursor_execute")
def _finish_query(
    conn: Any, cursor: Any, statement: Any, parameters: Any, context: Any, many: Any
) -> None:
    """Accumulate completed driver execution for this request."""
    _record_query(context, connection=conn)


@event.listens_for(Engine, "handle_error")
def _failed_query(context: Any) -> None:
    """Include failed driver calls, including statement timeouts."""
    _record_query(
        context.execution_context,
        connection=context.connection,
        sqlstate=_lock_sqlstate(context),
    )


def _record_query(
    context: Any, connection: Any = None, sqlstate: str | None = None
) -> None:
    """Keep one finished call raw until driver time passes the ledger threshold.
    A closed ledger still adds driver time and skips the shape."""
    started = getattr(context, "_ge_query_started", None)
    timings = _timings.get()
    if started is None or timings is None:
        return
    elapsed = (perf_counter() - started) * 1000
    started_at = getattr(context, "_ge_query_wall", None)
    timings.db_queries += 1
    timings.db_ms += elapsed
    context._ge_query_started = None
    context._ge_query_wall = None
    interval = getattr(context, "_ge_open_interval", None)
    context._ge_open_interval = None
    if timings.ledger_closed or timings.ledger_rows is not None:
        if interval is not None:
            timings.intervals = [
                item for item in timings.intervals if item is not interval
            ]
        return
    if interval is None:
        interval = _OpenInterval(statement=_compiled_statement(context))
        timings.intervals.append(interval)
    interval.finished = True
    interval.elapsed = elapsed
    interval.started_at = started_at
    interval.backend_pid = _backend_pid(connection) if connection is not None else None
    interval.sqlstate = sqlstate
    # Review finding shown invalid: no count cap, because this buffer is the request,
    # it clears at close and folds once db_ms reaches STATEMENT_LEDGER_DB_MS.
    # A held clause is the compiled cache's one statement for that shape, so each
    # interval is one small record, counted by that threshold over the per-query floor.
    if timings.db_ms >= STATEMENT_LEDGER_DB_MS:
        _fold_finished(timings)


def _fold_finished(timings: RequestTimings) -> None:
    """Project each finished call once driver time passed the threshold.
    A call still running keeps its clause."""
    kept: list[_OpenInterval] = []
    for interval in timings.intervals:
        if not interval.finished:
            kept.append(interval)
            continue
        _note_statement(
            timings,
            _shape(interval.statement),
            interval.elapsed,
            interval.started_at,
            interval.backend_pid,
            interval.sqlstate,
        )
        interval.statement = None
    timings.intervals = kept


def _lock_sqlstate(context: Any) -> str | None:
    """Lock SQLSTATE 40P01 or 55P03, or None. Never the message."""
    for exc in (
        getattr(context, "original_exception", None),
        getattr(context, "sqlalchemy_exception", None),
    ):
        if exc is None:
            continue
        code = getattr(exc, "sqlstate", None)
        if not isinstance(code, str):
            orig = getattr(exc, "orig", None)
            code = getattr(orig, "sqlstate", None) if orig is not None else None
        if code in _LOCK_SQLSTATES:
            return code
    return None


def _known_table_ids() -> frozenset[int]:
    """Identity of schema tables, cached for the process; a failed import retries."""
    global _known_tables
    if _known_tables is None:
        from ge_api.db.tables import Base

        found = frozenset(id(table) for table in Base.metadata.tables.values())
        _known_tables = found
    return _known_tables


def _compiled_statement(context: Any) -> Any:
    """The compiled clause, or None for raw SQL and anything unreadable."""
    try:
        compiled = getattr(context, "compiled", None)
        statement = getattr(compiled, "statement", None)
        if isinstance(statement, TextClause):
            return None
        return statement
    except Exception:
        return None


def _shape(statement: Any) -> str:
    """A safe shape for one compiled statement, or unclassified."""
    try:
        if statement is None:
            return "unclassified"
        return _project(statement)
    except Exception:
        return "unclassified"


def _verb(statement: Any) -> str | None:
    """The root statement's verb, or None when the root is not a known shape."""
    if isinstance(statement, TextClause):
        return None
    if isinstance(statement, CompoundSelect):
        keyword = getattr(statement.keyword, "value", statement.keyword)
        if not isinstance(keyword, str):
            return None
        return _COMPOUND.get(keyword)
    if isinstance(statement, Select):
        return "select"
    if isinstance(statement, Insert):
        return "insert"
    if isinstance(statement, Update):
        return "update"
    if isinstance(statement, Delete):
        return "delete"
    return None


def _lock_features(clause: ForUpdateArg) -> set[str]:
    """Lock mode and wait flags, never the OF columns."""
    if clause.read and clause.key_share:
        mode = "for_key_share"
    elif clause.read:
        mode = "for_share"
    elif clause.key_share:
        mode = "for_no_key_update"
    else:
        mode = "for_update"
    features = {mode}
    if clause.nowait:
        features.add("nowait")
    if clause.skip_locked:
        features.add("skip_locked")
    return features


def _multi_row_hides_expression(statement: Insert) -> bool:
    """True when a multi-row insert value is SQL rather than a bind.
    iterate does not visit those cells, so the check reads them itself."""
    for batch in statement._multi_values:
        for row in batch:
            cells = row.values() if isinstance(row, dict) else row
            for value in cells:
                if isinstance(value, ClauseElement) and not isinstance(
                    value, BindParameter
                ):
                    return True
    return False


def _project(statement: Any) -> str:
    """Verb, known tables, and recognized features; unclassified on any raw SQL.
    An ORM annotated table matches the schema table it copies."""
    verb = _verb(statement)
    if verb is None:
        return "unclassified"
    if isinstance(statement, Insert) and _multi_row_hides_expression(statement):
        return "unclassified"
    tables: set[str] = set()
    features: set[str] = set()
    known = _known_table_ids()
    for element in iterate(statement):
        if isinstance(element, TextClause):
            return "unclassified"
        if isinstance(element, ColumnClause) and element.is_literal:
            return "unclassified"
        if isinstance(element, Table):
            # ORM walks an annotated copy. Deannotation is the schema table,
            # and only that table is known; anything else stays unclassified.
            plain = element._deannotate()
            if not isinstance(plain, Table) or id(plain) not in known:
                return "unclassified"
            tables.add(plain.fullname)
        elif isinstance(element, Function):
            name = element.name
            if name in _ADVISORY:
                features.add(name)
        elif isinstance(element, ForUpdateArg):
            features.update(_lock_features(element))
    return " ".join((verb, *sorted(tables), *sorted(features)))


def _backend_pid(connection: Any) -> int | None:
    """The backend pid from get_server_pid, or None when it is unavailable."""
    try:
        pid = connection.connection.driver_connection.get_server_pid()
    except Exception:
        return None
    return pid if isinstance(pid, int) else None


def _note_statement(
    timings: RequestTimings,
    shape: str,
    elapsed: float,
    started_at: datetime | None,
    backend_pid: int | None,
    sqlstate: str | None,
) -> None:
    """Add one finished interval; the first lock SQLSTATE on a shape stays.
    Nothing more is recorded once the ledger rows are set."""
    if timings.ledger_rows is not None:
        return
    tally = timings.statements.get(shape)
    ended = (
        started_at + timedelta(milliseconds=elapsed)
        if started_at is not None
        else datetime.now(UTC)
    )
    if tally is None:
        timings.statements[shape] = _StatementTally(
            count=1,
            total_ms=elapsed,
            longest_ms=elapsed,
            started_at=started_at or ended,
            ended_at=ended,
            backend_pid=backend_pid,
            sqlstate=sqlstate,
        )
        return
    tally.count += 1
    tally.total_ms += elapsed
    if sqlstate is not None and tally.sqlstate is None:
        tally.sqlstate = sqlstate
    if elapsed > tally.longest_ms:
        tally.longest_ms = elapsed
        tally.started_at = started_at or tally.started_at
        tally.ended_at = ended
        tally.backend_pid = backend_pid


def _utc_stamp(moment: datetime) -> str:
    """UTC timestamp with a Z suffix and millisecond precision."""
    return moment.isoformat(timespec="milliseconds").removesuffix("+00:00") + "Z"


def _statement_rows(timings: RequestTimings) -> list[dict[str, Any]]:
    """Shapes ranked by unrounded driver time, rounded only in the log line."""
    ranked = sorted(
        timings.statements.items(),
        key=lambda item: (-item[1].total_ms, item[0]),
    )
    rows: list[dict[str, Any]] = []
    for shape, tally in ranked:
        row: dict[str, Any] = {
            "shape": shape,
            "count": tally.count,
            "total_ms": round(tally.total_ms, 1),
            "longest_ms": round(tally.longest_ms, 1),
            "started_at": _utc_stamp(tally.started_at),
            "ended_at": _utc_stamp(tally.ended_at),
        }
        if tally.backend_pid is not None:
            row["backend_pid"] = tally.backend_pid
        if tally.sqlstate is not None:
            row["sqlstate"] = tally.sqlstate
        rows.append(row)
    return rows


def _freeze_ledger(timings: RequestTimings) -> None:
    """Freeze this response's threshold and rows so later SQL cannot join.
    Rows come from tallies folded once driver time passed the threshold."""
    if timings.ledger_closed or timings.ledger_rows is not None:
        return
    timings.ledger_closed = True
    if timings.db_ms >= STATEMENT_LEDGER_DB_MS:
        timings.ledger_rows = _statement_rows(timings)
    else:
        timings.ledger_rows = []


def _close_ledger(timings: RequestTimings) -> list[dict[str, Any]]:
    """Freeze if still open, then drop the request's shape rows."""
    _freeze_ledger(timings)
    rows = list(timings.ledger_rows or [])
    timings.statements.clear()
    timings.intervals.clear()
    timings.ledger_rows = None
    timings.ledger_closed = True
    return rows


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
    """Start the fallback session timer for pools without checkout instrumentation."""
    if transaction.parent is None and _timings.get() is not None:
        session.info["_ge_connect_started"] = perf_counter()


@event.listens_for(Session, "after_begin")
def _finish_connection(session: Session, transaction: Any, connection: Any) -> None:
    """Record acquisition and transaction setup for an uninstrumented pool."""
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
                # Review note: scrubber and bucket time stay off this header by design;
                # they are read from the api_request line.
                timing = (
                    f"api;dur={headers_ms:.2f}, db;dur={timings.db_ms:.2f}, "
                    f"db_connect;dur={timings.db_connect_ms:.2f}, "
                    f"auth;dur={timings.auth_ms:.2f}"
                )
                message = {
                    **message,
                    "headers": [
                        *message.get("headers", []),
                        (b"server-timing", timing.encode("ascii")),
                    ],
                }
            if message["type"] == "http.response.body" and not message.get("more_body"):
                _freeze_ledger(timings)
            await send(message)

        try:
            await self.app(scope, receive, timed_send)
        finally:
            _timings.reset(token)
            route = _route(scope)
            payload: dict[str, Any] = {
                "route": route,
                "method": scope["method"],
                "status": status,
                "duration_ms": round((perf_counter() - started) * 1000, 2),
                "headers_ms": round(headers_ms, 2),
                "db_ms": round(timings.db_ms, 2),
                "db_queries": timings.db_queries,
                "db_connect_ms": round(timings.db_connect_ms, 2),
                "auth_ms": round(timings.auth_ms, 2),
                "scrubber_ms": round(timings.scrubber_ms, 2),
                "scrubber_secrets": timings.scrubber_secrets,
                "scrubber_shared": timings.scrubber_shared,
                "bucket_ms": round(timings.bucket_ms, 2),
                "loop_cpu_ms": round((thread_time() - loop_cpu_started) * 1000, 2),
                "user": timings.user_id,
                "page": _label(scope, b"x-ge-page", PAGE_SHAPE),
                "view": _label(scope, b"x-ge-view", VIEW_SHAPE),
            }
            if timings.completion_outcome is not None:
                payload["completion_outcome"] = timings.completion_outcome
                payload["completion_stored_page_ms"] = round(
                    timings.completion_stored_page_ms, 2
                )
                payload["completion_gap_ms"] = round(timings.completion_gap_ms, 2)
                payload["completion_source_job_ms"] = round(
                    timings.completion_source_job_ms, 2
                )
                payload["completion_agent_credential_ms"] = round(
                    timings.completion_agent_credential_ms, 2
                )
            if timings.artifacts_outputs is not None:
                payload["artifacts_outputs"] = timings.artifacts_outputs
                payload["artifacts_task_log"] = timings.artifacts_task_log
                payload["artifacts_paged"] = timings.artifacts_paged
                payload["reader_ms"] = round(timings.reader_ms, 2)
                payload["outputs_manifest_ms"] = round(timings.outputs_manifest_ms, 2)
                payload["outputs_dir_ms"] = round(timings.outputs_dir_ms, 2)
                payload["outputs_sniff_ms"] = round(timings.outputs_sniff_ms, 2)
                payload["archive_scan_ms"] = round(timings.archive_scan_ms, 2)
                payload["output_files_count"] = timings.output_files_count
                payload["output_archives_count"] = timings.output_archives_count
                payload["output_archives_bytes"] = timings.output_archives_bytes
                payload["output_refused_count"] = timings.output_refused_count
            rows = _close_ledger(timings)
            if rows:
                payload["db_statements"] = rows
            logger.info("api_request %s", json.dumps(payload))


class TimedFastAPI(FastAPI):
    """Include server-generated error responses in request instrumentation."""

    def build_middleware_stack(self) -> ASGIApp:
        """Measure the full stack, including Starlette's outer error handler."""
        return RequestTimingMiddleware(super().build_middleware_stack())


# Seconds the loop thread has spent in GC passes since `time_loop_steps` began.
_gc_seconds = 0.0
_gc_started = 0.0
_loop_thread: int | None = None

#: `getrusage`'s calling-thread target, which only Linux has; None on macOS.
_THREAD_USAGE: int | None = getattr(resource, "RUSAGE_THREAD", None)
#: `gc_full_pass` count fields, each the change in one `getrusage` field across a pass.
_USAGE_COUNTS = {
    "major_faults": "ru_majflt",
    "minor_faults": "ru_minflt",
    "voluntary_switches": "ru_nvcsw",
    "involuntary_switches": "ru_nivcsw",
    "blocks_in": "ru_inblock",
}
# The open full pass's start, and the passes the loop's next task step logs.
_full_pass_started: float | None = None
_full_pass_usage: Any = None
# Review finding shown invalid: only the loop thread drains this list (task steps and
# the timer's stop, from the lifespan), and the GIL build runs one collection at a time.
_full_passes: list[dict[str, Any]] = []


def _usage_change(before: Any, after: Any) -> dict[str, float | int | None]:
    """The collecting thread's CPU split, faults, switches and block reads between two
    `getrusage` readings; every field null where the platform has none."""
    if before is None or after is None:
        return {"user_ms": None, "system_ms": None, **dict.fromkeys(_USAGE_COUNTS)}
    return {
        "user_ms": round((after.ru_utime - before.ru_utime) * 1000, 2),
        "system_ms": round((after.ru_stime - before.ru_stime) * 1000, 2),
        **{
            name: getattr(after, field) - getattr(before, field)
            for name, field in _USAGE_COUNTS.items()
        },
    }


def _keep_full_pass(phase: str, info: dict[str, int]) -> None:
    """Keep a full GC pass's wall time and usage for `_log_full_passes`; never log here,
    where a write could re-enter the stream whose allocation set off the pass."""
    global _full_pass_started, _full_pass_usage
    usage = None if _THREAD_USAGE is None else resource.getrusage(_THREAD_USAGE)
    if phase == "start":
        _full_pass_started, _full_pass_usage = perf_counter(), usage
        return
    # A pass under way when the timer was installed has no start to measure from.
    started, _full_pass_started = _full_pass_started, None
    if started is None:
        return
    _full_passes.append(
        {
            "wall_ms": round((perf_counter() - started) * 1000, 2),
            **_usage_change(_full_pass_usage, usage),
            "collected": info["collected"],
            "uncollectable": info["uncollectable"],
            "allocated_blocks": sys.getallocatedblocks(),
            "loop": threading.get_ident() == _loop_thread,
        }
    )


def _log_full_passes() -> None:
    """Write one `gc_full_pass` line for each full GC pass kept so far, oldest first."""
    while _full_passes:
        logger.info("gc_full_pass %s", json.dumps(_full_passes.pop(0)))


def _count_gc(phase: str, info: dict[str, int]) -> None:
    """Add each GC pass the loop thread runs to `_gc_seconds`; a pass on another thread
    is not counted. A full pass on any thread is kept for its `gc_full_pass` line."""
    global _gc_seconds, _gc_started
    if info["generation"] == 2:
        _keep_full_pass(phase, info)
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
            # Review finding shown invalid: handlers catch their own errors and these
            # fields always serialize, so this cannot replace the step's result.
            if _full_passes:
                _log_full_passes()


def time_loop_steps(loop: asyncio.AbstractEventLoop) -> Callable[[], None]:
    """Time every step of each task *loop* starts from now on, and the loop thread's GC
    passes; the call it returns undoes both."""
    if _count_gc in gc.callbacks:
        # The GC count and loop thread are module state, so the first timer in a process
        # stays in charge, as when a test runs two lifespans on one loop.
        def leave_it() -> None:
            """Leave the timer to the caller that installed it."""

        return leave_it
    global _loop_thread, _full_pass_started
    _loop_thread = threading.get_ident()
    _full_pass_started = None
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
        """Restore the factory set before, stop counting GC passes and log the full
        passes no step has logged yet."""
        loop.set_task_factory(previous)
        gc.callbacks.remove(_count_gc)
        _log_full_passes()

    return stop
