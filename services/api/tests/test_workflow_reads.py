"""Live workflow run reads and session SSE stream: pagination, parent links, wakes."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import operators

from ge_api import deps
from ge_api.db.tables import TraceRun, TraceSession
from ge_api.routers import workflows
from ge_api.services import trace_ingest, trace_reads
from ge_api.services.task_qa_commands import command_wakes
from ge_api.services.trace_ingest import SessionBatch
from ge_api.services.worker_wakes import worker_wakes
from ge_core import live_relay
from ge_core.config import IdentityBackend
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live_relay import workflow_batch_name
from ge_core.ports.identity import Principal, Role

WORKFLOW = UUID(int=1)
OTHER_WORKFLOW = UUID(int=2)
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
SHAREE = Principal(user_id="sharee", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
T0 = datetime(2026, 12, 22, 1, 0, 0, tzinfo=UTC)


def _make_run(
    run_id: UUID,
    *,
    workflow_id: UUID = WORKFLOW,
    lane: str = "default",
    name: str = "run-1",
    folder: str | None = None,
    source_url: str | None = None,
    started_at: datetime = T0,
    last_event_at: datetime | None = None,
    ended_at: datetime | None = None,
) -> TraceRun:
    """Build an in-memory `TraceRun` row matching database defaults."""
    return TraceRun(
        run_id=run_id,
        workflow_id=workflow_id,
        lane=lane,
        name=name,
        folder=folder or f"{started_at:%Y-%m-%d-%H%M%S}-{str(run_id)[:8]}",
        source_url=source_url,
        started_at=started_at,
        last_event_at=last_event_at or started_at,
        ended_at=ended_at,
    )


def _make_session(
    session_id: UUID,
    run_id: UUID,
    *,
    cli: str = "claude-code",
    cli_session_id: str = "cli-1",
    parent_cli_session_id: str | None = None,
    seat: str | None = "builder",
    se_key_prefix: str | None = "ge-sk-secretprefix",
    last_batch: int = 0,
    step_count: int = 0,
    total_tokens: int | None = None,
    estimated_cost_usd: float | None = None,
    model_name: str | None = None,
    byte_count: int = 0,
    metrics: dict[str, Any] | None = None,
    trace_group_id: UUID | None = None,
    started_at: datetime = T0,
    last_event_at: datetime | None = None,
    ended_at: datetime | None = None,
) -> TraceSession:
    """Build an in-memory `TraceSession` row matching database defaults."""
    return TraceSession(
        session_id=session_id,
        run_id=run_id,
        cli=cli,
        cli_session_id=cli_session_id,
        parent_cli_session_id=parent_cli_session_id,
        seat=seat,
        se_key_prefix=se_key_prefix,
        last_batch=last_batch,
        step_count=step_count,
        total_tokens=total_tokens,
        estimated_cost_usd=estimated_cost_usd,
        model_name=model_name,
        byte_count=byte_count,
        metrics=metrics,
        trace_group_id=trace_group_id,
        started_at=started_at,
        last_event_at=last_event_at or started_at,
        ended_at=ended_at,
    )


class _SpyStore(LocalNamedObjectStore):
    """Local named store that records whether anyone closed it."""

    def __init__(self, root: Path) -> None:
        """Wrap *root* and start unclosed."""
        super().__init__(root)
        self.closed = False

    async def close(self) -> None:
        """Record a close call so tests catch accidental singleton teardown."""
        self.closed = True


@dataclass
class _FakeWorkflowDb:
    """In-memory workflow rows answering `trace_reads` SQL statements accurately."""

    owner_id: str = OWNER.user_id
    readers: set[str] = field(default_factory=lambda: {OWNER.user_id})
    runs: dict[UUID, TraceRun] = field(default_factory=dict)
    sessions: dict[UUID, TraceSession] = field(default_factory=dict)
    gateway: dict[tuple[str, str, str], tuple[Decimal, int, int]] = field(
        default_factory=dict
    )
    gateway_reads: int = 0
    read_session_calls: int = 0
    closed_count: int = 0

    @property
    def session(self) -> AsyncSession:
        """Pass the fake to readers that accept a SQLAlchemy session."""
        return cast(AsyncSession, self)

    @asynccontextmanager
    async def __call__(self):
        """Yield this fake session."""
        yield self

    async def close(self) -> None:
        """Count explicit closes so tests confirm the request session is released."""
        self.closed_count += 1

    async def commit(self) -> None:
        """No-op commit."""

    async def rollback(self) -> None:
        """No-op rollback."""

    def _compile(self, statement: Any) -> tuple[str, dict[str, Any]]:
        """Compile *statement* to PostgreSQL SQL and extract bind parameters."""
        compiled = statement.compile(dialect=postgresql.dialect())
        return str(compiled), dict(compiled.params)

    async def execute(self, statement: Any) -> Any:
        """Answer anchor lookups, grouped session aggregates, and stream resolution."""
        sql, params = self._compile(statement)
        if "FROM gateway_key_runs" in sql:
            self.gateway_reads += 1
            prefixes, ids = (v for v in params.values() if isinstance(v, list))
            pairs = set(zip(prefixes, ids, strict=True))
            return SimpleNamespace(
                all=lambda: [
                    (prefix, key, *values)
                    for (owner, prefix, key), values in self.gateway.items()
                    if owner == params["user_id_1"] and (prefix, key) in pairs
                ]
            )
        if "GROUP BY trace_sessions.run_id" in sql:
            price_count = statement.selected_columns[5]
            assert price_count.name == "count"
            (price_column,) = price_count.clauses
            run_ids = set(next(v for v in params.values() if isinstance(v, list)))
            by_run: dict[UUID, list[TraceSession]] = {}
            for one in self.sessions.values():
                if one.run_id in run_ids:
                    by_run.setdefault(one.run_id, []).append(one)
            rows = []
            for rid, items in by_run.items():
                tokens = [s.total_tokens for s in items if s.total_tokens is not None]
                costs = [
                    s.estimated_cost_usd
                    for s in items
                    if s.estimated_cost_usd is not None
                ]
                projected = []
                if "jsonb_agg" in sql:
                    projected.append(
                        [
                            [
                                str(s.session_id),
                                s.cli,
                                s.cli_session_id,
                                s.parent_cli_session_id,
                                s.se_key_prefix,
                                s.last_batch,
                                # PostgreSQL jsonb expands a whole float like 1e308
                                # to an integer literal before Python decodes it.
                                int(Decimal(str(s.estimated_cost_usd)))
                                if s.estimated_cost_usd is not None
                                and s.estimated_cost_usd.is_integer()
                                else s.estimated_cost_usd,
                            ]
                            for s in items
                        ]
                    )
                rows.append(
                    (
                        rid,
                        len(items),
                        sum(s.step_count for s in items),
                        sum(tokens) if tokens else None,
                        sum(costs) if costs else None,
                        sum(getattr(s, price_column.key) is not None for s in items),
                        *projected,
                    )
                )
            return SimpleNamespace(all=lambda: rows)
        lane_window = "OVER (PARTITION BY trace_runs.lane)"
        if (
            "DISTINCT ON (trace_runs.lane)" in sql
            and f"count(*) {lane_window}" in sql
            and f"bool_or(trace_runs.ended_at IS NULL) {lane_window}" in sql
        ):
            matching_runs = [
                r
                for r in self.runs.values()
                if r.workflow_id == params["workflow_id_1"]
            ]
            # DISTINCT ON keeps each lane's first row in the statement's ORDER BY.
            # Review, shown invalid: "an ascending ORDER BY would pass". These rows
            # are sorted by the statement's clauses, so the newest-run asserts fail.
            for clause in reversed(statement._order_by_clauses):
                column = getattr(clause, "element", clause)
                matching_runs.sort(
                    key=lambda run: getattr(run, column.key),
                    reverse=getattr(clause, "modifier", None) is operators.desc_op,
                )
            first: dict[str, TraceRun] = {}
            for candidate in matching_runs:
                first.setdefault(candidate.lane, candidate)
            counts = Counter(candidate.lane for candidate in matching_runs)
            open_lanes = {r.lane for r in matching_runs if r.ended_at is None}
            return SimpleNamespace(
                all=lambda: [
                    (run, counts[lane], lane in open_lanes)
                    for lane, run in first.items()
                ]
            )
        if "FROM trace_sessions JOIN trace_runs" in sql:
            wf_id = params.get("workflow_id_1")
            sess_id = params.get("session_id_1")
            found = self.sessions.get(sess_id) if isinstance(sess_id, UUID) else None
            run = self.runs.get(found.run_id) if found is not None else None
            if run is None or found is None or run.workflow_id != wf_id:
                return SimpleNamespace(one_or_none=lambda: None)
            row = (self.owner_id, run.run_id, run.lane, run.folder, found.session_id)
            return SimpleNamespace(one_or_none=lambda: row)
        if "SELECT trace_runs.started_at, trace_runs.run_id" in sql:
            wf_id = params.get("workflow_id_1")
            run_id = params.get("run_id_1")
            lane = params.get("lane_1")
            run = self.runs.get(run_id) if isinstance(run_id, UUID) else None
            if (
                run is None
                or run.workflow_id != wf_id
                or (lane is not None and run.lane != lane)
            ):
                return SimpleNamespace(one_or_none=lambda: None)
            return SimpleNamespace(one_or_none=lambda: (run.started_at, run.run_id))
        raise AssertionError(f"Unexpected execute SQL: {sql}")

    async def scalar(self, statement: Any) -> Any:
        """Answer who opens the workflow, and single-row run and session lookups."""
        sql, params = self._compile(statement)
        if "FROM trace_folders" in sql:
            user = params["owner_id_1"]
            allowed = user == self.owner_id or (
                "trace_folder_shares" in sql and user in self.readers
            )
            if allowed and params["folder_id_1"] == WORKFLOW:
                return user == self.owner_id
            return None
        if "FROM trace_sessions JOIN trace_runs" in sql:
            self.read_session_calls += 1
            wf_id = params.get("workflow_id_1")
            sess_id = params.get("session_id_1")
            one = self.sessions.get(sess_id) if isinstance(sess_id, UUID) else None
            run = self.runs.get(one.run_id) if one is not None else None
            if run is None or one is None or run.workflow_id != wf_id:
                return None
            return one
        if "SELECT trace_sessions.session_id" in sql:
            run_id = params.get("run_id_1")
            cli = params.get("cli_1")
            cli_session_id = params.get("cli_session_id_1")
            for one in self.sessions.values():
                if (
                    one.run_id == run_id
                    and one.cli == cli
                    and one.cli_session_id == cli_session_id
                ):
                    return one.session_id
            return None
        if "FROM trace_runs" in sql:
            wf_id = params.get("workflow_id_1")
            run_id = params.get("run_id_1")
            run = self.runs.get(run_id) if isinstance(run_id, UUID) else None
            return run if run is not None and run.workflow_id == wf_id else None
        raise AssertionError(f"Unexpected scalar SQL: {sql}")

    async def scalars(self, statement: Any) -> list[Any]:
        """Answer folder authorization, paginated run lists, and ordered sessions."""
        sql, params = self._compile(statement)
        if "FROM trace_folders" in sql:
            requested = set(next(v for v in params.values() if isinstance(v, list)))
            user_id = params.get("owner_id_1")
            if user_id not in self.readers:
                return []
            return [fid for fid in requested if fid == WORKFLOW]
        if "FROM trace_runs" in sql:
            wf_id = params.get("workflow_id_1")
            lane = params.get("lane_1")
            anchor_ts = params.get("started_at_1")
            anchor_id = params.get("run_id_1")
            limit = params.get("param_1")
            matches = [
                r
                for r in self.runs.values()
                if r.workflow_id == wf_id and (lane is None or r.lane == lane)
            ]
            if anchor_ts is not None and anchor_id is not None:
                matches = [
                    r
                    for r in matches
                    if r.started_at < anchor_ts
                    or (r.started_at == anchor_ts and r.run_id > anchor_id)
                ]
            matches.sort(key=lambda r: (-r.started_at.timestamp(), r.run_id))
            return matches[:limit] if isinstance(limit, int) else matches
        if "FROM trace_sessions" in sql:
            run_id = params.get("run_id_1")
            matches_s = [s for s in self.sessions.values() if s.run_id == run_id]
            matches_s.sort(key=lambda s: (s.started_at, s.session_id))
            return matches_s
        raise AssertionError(f"Unexpected scalars SQL: {sql}")


async def _write_batch(
    store: LocalNamedObjectStore,
    db: _FakeWorkflowDb,
    run: TraceRun,
    session: TraceSession,
    batch_num: int,
    *step_ids: int,
    text: str = "hello",
    total_tokens: int | None = None,
    notify: bool = True,
) -> None:
    """Write a real `LiveStepBatch` object, advance the session row, and wake."""
    batch = SessionBatch(
        lane=run.lane,
        run=run.name,
        cli=session.cli,
        session=session.cli_session_id,
        batch=batch_num,
        steps=[{"step_id": i, "source": "agent", "message": text} for i in step_ids],
        total_tokens=total_tokens,
    )
    record, body, _priced = trace_ingest._stored_form(batch, session.step_count)
    name = workflow_batch_name(
        db.owner_id,
        run.workflow_id,
        run.lane,
        run.folder,
        session.session_id,
        batch_num,
    )
    assert await store.write_new(name, body)
    session.last_batch = batch_num
    session.step_count = record.last_step_id
    session.last_event_at = session.last_event_at + timedelta(seconds=1)
    run.last_event_at = session.last_event_at
    if total_tokens is not None:
        session.total_tokens = total_tokens
    if notify:
        worker_wakes.receive(
            None, 0, "ge_live_changes", f"trace_session:{session.session_id}"
        )


def _services(
    principal: Principal = OWNER,
    *,
    backend: IdentityBackend = IdentityBackend.DEV_HEADER,
    principal_for: Any = None,
    authenticate_for_stream: Any = None,
) -> Any:
    """Build a minimal services object for stream and router tests."""

    async def _default_principal_for(_uid: str) -> Principal | None:
        """Return *principal* unchanged."""
        return principal

    lookup = principal_for or _default_principal_for

    async def _default_auth(_headers: Any) -> Principal | None:
        """Authenticate using *lookup* by default."""
        return await lookup(principal.user_id)

    auth = authenticate_for_stream or _default_auth
    return SimpleNamespace(
        settings=SimpleNamespace(
            identity=SimpleNamespace(api_key_prefix="ge-sk-", backend=backend)
        ),
        identity=SimpleNamespace(
            principal_for=lookup,
            authenticate=auth,
            authenticate_for_stream=auth,
        ),
        runner=None,
        runners={},
    )


def _stream_request(
    db: _FakeWorkflowDb,
    *,
    last_event_id: str | None = None,
    authorization: str | None = None,
    shutdown: asyncio.Event | None = None,
    listener: Any = None,
    disconnected: bool = False,
) -> Request:
    """Build a lightweight request object to drive `stream_workflow_session` live."""
    headers: dict[str, str] = {}
    if last_event_id is not None:
        headers["last-event-id"] = last_event_id
    if authorization is not None:
        headers["authorization"] = authorization
    state = SimpleNamespace(
        sessionmaker=db,
        stream_shutdown=shutdown,
        trial_stream_authorization_listener=listener,
    )
    return cast(
        Request,
        SimpleNamespace(
            app=SimpleNamespace(state=state),
            headers=headers,
            is_disconnected=AsyncMock(return_value=disconnected),
        ),
    )


def _parse_frame(chunk: str | bytes) -> tuple[str | None, str, dict[str, Any]]:
    """Decode one SSE frame chunk into `(event_id, event_name, payload)`."""
    text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
    event_id: str | None = None
    event_name = "message"
    data_lines: list[str] = []
    for line in text.strip().splitlines():
        if line.startswith("id:"):
            event_id = line[3:].strip()
        elif line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())
    return event_id, event_name, json.loads("\n".join(data_lines))


async def _next_frames(
    iterator: Any, count: int
) -> list[tuple[str | None, str, dict[str, Any]]]:
    """Pull *count* frames from a streaming response's body iterator."""
    out: list[tuple[str | None, str, dict[str, Any]]] = []
    for _ in range(count):
        chunk = await asyncio.wait_for(anext(iterator), timeout=1.0)
        out.append(_parse_frame(chunk))
    return out


async def _drain_closed(iterator: Any) -> list[str | bytes]:
    """Verify the stream closes promptly and return any trailing chunks."""
    chunks: list[str | bytes] = []

    async def _collect() -> None:
        async for chunk in iterator:
            chunks.append(chunk)

    await asyncio.wait_for(_collect(), timeout=1.0)
    return chunks


def _build_app(
    db: _FakeWorkflowDb,
    store: LocalNamedObjectStore,
    *,
    principal: Principal = OWNER,
    listener: Any = None,
) -> FastAPI:
    """Mount `workflows.router` for HTTP status and JSON contract tests."""
    app = FastAPI()
    app.include_router(workflows.router)
    app.state.sessionmaker = db
    if listener is not None:
        app.state.trial_stream_authorization_listener = listener
    app.state.services = _services(principal)

    async def get_db():
        """Lend the fake DB session."""
        yield db

    app.dependency_overrides[deps.get_current_user] = lambda: principal
    app.dependency_overrides[deps.get_workflow_trace_store] = lambda: store
    app.dependency_overrides[deps.get_session] = get_db
    return app


async def test_stream_empty_batch_one_then_step_one_resumes_via_last_event_id(
    tmp_path: Path,
) -> None:
    """Empty batch 1 then step 1 emits no reset, and Last-Event-ID resumes."""
    db = _FakeWorkflowDb()
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=100), lane="mac", name="nightly")
    sess = _make_session(UUID(int=10), run.run_id, cli_session_id="lead-1")
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    await _write_batch(store, db, run, sess, 1, notify=False)

    shutdown = asyncio.Event()
    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db, shutdown=shutdown),
        OWNER,
        cast(Any, db),
        _services(OWNER),
        store,
    )
    assert resp.media_type == "text/event-stream"
    assert db.closed_count == 1
    it = aiter(resp.body_iterator)
    try:
        initial = await _next_frames(it, 1)
        assert initial[0][0] is None
        assert initial[0][1] == "state"
        assert initial[0][2]["step_count"] == 0
        assert "se_key_prefix" not in initial[0][2]

        await _write_batch(store, db, run, sess, 2, 1, 2, total_tokens=42)
        live = await _next_frames(it, 3)
        assert [f[1] for f in live] == ["step", "step", "state"]
        assert [f[0] for f in live] == ["1", "2", None]
        assert [f[2]["step_id"] for f in live[:2]] == [1, 2]
        assert live[2][2]["step_count"] == 2
        assert live[2][2]["total_tokens"] == 42
    finally:
        shutdown.set()
        await _drain_closed(it)

    # Reconnect after step 1: only step 2 arrives, with no duplicate step 1.
    shutdown2 = asyncio.Event()
    resp2 = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db, last_event_id="1", shutdown=shutdown2),
        OWNER,
        cast(Any, db),
        _services(OWNER),
        store,
    )
    it2 = aiter(resp2.body_iterator)
    try:
        got = await _next_frames(it2, 2)
        assert [f[1] for f in got] == ["step", "state"]
        assert got[0][0] == "2" and got[0][2]["step_id"] == 2
    finally:
        shutdown2.set()
        await _drain_closed(it2)

    assert store.closed is False


async def test_stream_catches_up_past_batch_page_limit_without_a_wake(
    tmp_path: Path,
) -> None:
    """More batches than one page stream before waiting, reauthorizing per page."""
    total = live_relay.MAX_BATCHES_PER_READ + 3
    db = _FakeWorkflowDb()
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=101))
    sess = _make_session(UUID(int=11), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    for idx in range(1, total + 1):
        await _write_batch(store, db, run, sess, idx, idx, notify=False)

    shutdown = asyncio.Event()
    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db, shutdown=shutdown),
        OWNER,
        cast(Any, db),
        _services(OWNER),
        store,
    )
    it = aiter(resp.body_iterator)
    try:
        frames = await _next_frames(it, total + 1)
    finally:
        shutdown.set()
        await _drain_closed(it)

    step_frames = [f for f in frames if f[1] == "step"]
    state_frames = [f for f in frames if f[1] == "state"]
    assert [f[2]["step_id"] for f in step_frames] == list(range(1, total + 1))
    assert len(state_frames) == 1
    # 67 batches / 64 per page = at least 2 reads, each reauthorizing before yielding.
    assert db.read_session_calls >= 2


async def test_stream_reauthorizes_between_catch_up_pages(tmp_path: Path) -> None:
    """Losing access after page 1 stops page 2 from streaming."""
    total = live_relay.MAX_BATCHES_PER_READ + 2
    db = _FakeWorkflowDb(readers={OWNER.user_id, SHAREE.user_id})
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=109))
    sess = _make_session(UUID(int=19), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    for idx in range(1, total + 1):
        await _write_batch(store, db, run, sess, idx, idx, notify=False)

    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db),
        SHAREE,
        cast(Any, db),
        _services(SHAREE),
        store,
    )
    it = aiter(resp.body_iterator)
    page1 = await _next_frames(it, live_relay.MAX_BATCHES_PER_READ + 1)
    assert [f[2]["step_id"] for f in page1 if f[1] == "step"] == list(
        range(1, live_relay.MAX_BATCHES_PER_READ + 1)
    )
    db.readers.discard(SHAREE.user_id)
    assert await _drain_closed(it) == []


async def test_stream_catches_up_past_read_byte_budget_without_a_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stored batches crossing MAX_READ_BYTES all stream without waiting for a wake."""
    monkeypatch.setattr(live_relay, "MAX_READ_BYTES", 10)
    db = _FakeWorkflowDb()
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=102))
    sess = _make_session(UUID(int=12), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    for idx in range(1, 4):
        await _write_batch(store, db, run, sess, idx, idx, text="x" * 64, notify=False)

    shutdown = asyncio.Event()
    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db, shutdown=shutdown),
        OWNER,
        cast(Any, db),
        _services(OWNER),
        store,
    )
    it = aiter(resp.body_iterator)
    try:
        frames = await _next_frames(it, 4)
    finally:
        shutdown.set()
        await _drain_closed(it)

    assert [f[2]["step_id"] for f in frames if f[1] == "step"] == [1, 2, 3]
    assert db.read_session_calls >= 3


async def test_stream_does_not_spin_on_stalled_unreadable_batch(
    tmp_path: Path,
) -> None:
    """An unreadable batch waits for a wake instead of spinning the catch-up loop."""
    db = _FakeWorkflowDb()
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=103))
    sess = _make_session(UUID(int=13), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    await _write_batch(store, db, run, sess, 1, 1, notify=False)
    corrupt_name = workflow_batch_name(
        db.owner_id, run.workflow_id, run.lane, run.folder, sess.session_id, 2
    )
    assert await store.write_new(corrupt_name, b"{not json")

    shutdown = asyncio.Event()
    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db, shutdown=shutdown),
        OWNER,
        cast(Any, db),
        _services(OWNER),
        store,
    )
    it = aiter(resp.body_iterator)
    try:
        frames = await _next_frames(it, 2)
        assert [f[1] for f in frames] == ["step", "state"]

        # Advance the generator into its wake wait, then verify no spin happens.
        async def _pull() -> Any:
            """Await the next SSE frame from the iterator."""
            return await anext(it)

        pending: asyncio.Task[Any] = asyncio.create_task(_pull())
        for _ in range(10):
            await asyncio.sleep(0)
        assert not pending.done()
        calls_while_waiting = db.read_session_calls
        for _ in range(10):
            await asyncio.sleep(0)
        assert db.read_session_calls == calls_while_waiting
        shutdown.set()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pending, timeout=1.0)
    finally:
        shutdown.set()


async def test_stream_stays_open_after_session_end_and_streams_late_batch(
    tmp_path: Path,
) -> None:
    """Ending a session emits updated state and keeps streaming late batches."""
    db = _FakeWorkflowDb()
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=104))
    sess = _make_session(UUID(int=14), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    await _write_batch(store, db, run, sess, 1, 1, notify=False)

    shutdown = asyncio.Event()
    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db, shutdown=shutdown),
        OWNER,
        cast(Any, db),
        _services(OWNER),
        store,
    )
    it = aiter(resp.body_iterator)
    try:
        initial = await _next_frames(it, 2)
        assert initial[1][2]["ended_at"] is None

        sess.ended_at = T0 + timedelta(seconds=30)
        worker_wakes.receive(
            None, 0, "ge_live_changes", f"trace_session:{sess.session_id}"
        )
        ended = await _next_frames(it, 1)
        assert ended[0][1] == "state" and ended[0][2]["ended_at"] is not None

        await _write_batch(store, db, run, sess, 2, 2)
        late = await _next_frames(it, 2)
        assert late[0][1] == "step" and late[0][2]["step_id"] == 2
        assert late[1][1] == "state" and late[1][2]["step_count"] == 2
    finally:
        shutdown.set()
        await _drain_closed(it)


async def test_stream_closes_on_share_revocation_without_emitting_new_steps(
    tmp_path: Path,
) -> None:
    """Unsharing wakes on `trace_folder:<id>` and closes without new steps."""
    db = _FakeWorkflowDb(readers={OWNER.user_id, SHAREE.user_id})
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=105))
    sess = _make_session(UUID(int=15), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    await _write_batch(store, db, run, sess, 1, 1, notify=False)

    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db),
        SHAREE,
        cast(Any, db),
        _services(SHAREE),
        store,
    )
    it = aiter(resp.body_iterator)
    await _next_frames(it, 2)

    # Park the generator in its wait, then revoke share and write batch 2.
    waiting = asyncio.create_task(_drain_closed(it))
    await asyncio.sleep(0)
    await _write_batch(store, db, run, sess, 2, 2, notify=False)
    db.readers.discard(SHAREE.user_id)
    worker_wakes.receive(None, 0, "ge_live_changes", f"trace_folder:{WORKFLOW}")
    assert await waiting == []


async def test_stream_closes_on_oidc_user_hint_revocation(tmp_path: Path) -> None:
    """On OIDC, a `user:` hint refreshing to inactive closes the stream immediately."""
    db = _FakeWorkflowDb(readers={OWNER.user_id, SHAREE.user_id})
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=106))
    sess = _make_session(UUID(int=16), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    active_user: list[Principal | None] = [SHAREE]

    async def lookup(_uid: str) -> Principal | None:
        """Return the current OIDC account state."""
        return active_user[0]

    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db),
        SHAREE,
        cast(Any, db),
        _services(SHAREE, backend=IdentityBackend.OIDC, principal_for=lookup),
        store,
    )
    it = aiter(resp.body_iterator)
    await _next_frames(it, 1)

    waiting = asyncio.create_task(_drain_closed(it))
    await asyncio.sleep(0)
    active_user[0] = None
    command_wakes.receive(None, 0, "ge_task_qa_commands", f"user:{SHAREE.user_id}")
    assert await waiting == []


async def test_stream_listener_disconnect_closes_and_refuses_new_connections(
    tmp_path: Path,
) -> None:
    """A disconnected listener refuses new streams with 503 and closes open ones."""
    db = _FakeWorkflowDb()
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=107))
    sess = _make_session(UUID(int=17), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    listener = SimpleNamespace(connected=False)

    with pytest.raises(HTTPException) as exc:
        await workflows.stream_workflow_session(
            WORKFLOW,
            sess.session_id,
            _stream_request(db, listener=listener),
            OWNER,
            cast(Any, db),
            _services(OWNER),
            store,
        )
    assert exc.value.status_code == 503

    listener.connected = True
    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db, listener=listener),
        OWNER,
        cast(Any, db),
        _services(OWNER),
        store,
    )
    it = aiter(resp.body_iterator)
    await _next_frames(it, 1)
    waiting = asyncio.create_task(_drain_closed(it))
    await asyncio.sleep(0)
    listener.connected = False
    worker_wakes.disconnect()
    assert await waiting == []


async def test_stream_enforces_monotonic_cursor_and_ignores_malformed_last_event_id(
    tmp_path: Path,
) -> None:
    """Malformed Last-Event-ID starts at 0; higher cursor suppresses lower steps."""
    db = _FakeWorkflowDb()
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=108))
    sess = _make_session(UUID(int=18), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    await _write_batch(store, db, run, sess, 1, notify=False)

    # Bogus Last-Event-ID 5 before batch 2 triggers reader.restarted on step 1;
    # monotonic cursor must still suppress steps <= 5.
    shutdown = asyncio.Event()
    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db, last_event_id="5", shutdown=shutdown),
        OWNER,
        cast(Any, db),
        _services(OWNER),
        store,
    )
    it = aiter(resp.body_iterator)
    try:
        await _next_frames(it, 1)
        await _write_batch(store, db, run, sess, 2, 1, 2, 3, 4, 5, 6)
        got = await _next_frames(it, 2)
        assert [f[1] for f in got] == ["step", "state"]
        assert got[0][0] == "6" and got[0][2]["step_id"] == 6
    finally:
        shutdown.set()
        await _drain_closed(it)

    shutdown2 = asyncio.Event()
    resp2 = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db, last_event_id="not-an-int", shutdown=shutdown2),
        OWNER,
        cast(Any, db),
        _services(OWNER),
        store,
    )
    it2 = aiter(resp2.body_iterator)
    try:
        got2 = await _next_frames(it2, 7)
        assert [f[2]["step_id"] for f in got2 if f[1] == "step"] == [1, 2, 3, 4, 5, 6]
    finally:
        shutdown2.set()
        await _drain_closed(it2)


async def test_list_runs_orders_newest_first_paginates_filters_lane_and_sums_counts(
    tmp_path: Path,
) -> None:
    """`GET /workflows/{id}/runs` orders `(started_at DESC, run_id ASC)` and sums."""
    db = _FakeWorkflowDb(readers={OWNER.user_id, SHAREE.user_id})
    store = _SpyStore(tmp_path)
    # Two runs share the newest timestamp to verify `run_id ASC` tie-breaking.
    r_tie_a = _make_run(
        UUID(int=201), lane="mac", name="tie-a", started_at=T0 + timedelta(minutes=5)
    )
    r_tie_b = _make_run(
        UUID(int=202), lane="mac", name="tie-b", started_at=T0 + timedelta(minutes=5)
    )
    r_old = _make_run(
        UUID(int=203),
        lane="mac",
        name="old",
        started_at=T0,
        source_url="https://example.com/pr/1",
    )
    r_other_lane = _make_run(
        UUID(int=204),
        lane="linux",
        name="linux-run",
        started_at=T0 + timedelta(minutes=10),
    )
    for run in (r_tie_a, r_tie_b, r_old, r_other_lane):
        db.runs[run.run_id] = run
    db.sessions[UUID(int=301)] = _make_session(
        UUID(int=301), r_tie_a.run_id, step_count=4, total_tokens=100
    )
    db.sessions[UUID(int=302)] = _make_session(
        UUID(int=302),
        r_tie_a.run_id,
        cli_session_id="cli-2",
        step_count=6,
        total_tokens=250,
    )
    db.sessions[UUID(int=303)] = _make_session(
        UUID(int=303), r_tie_b.run_id, step_count=2, total_tokens=None
    )

    app = _build_app(db, store, principal=SHAREE)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        page1 = await client.get(f"/workflows/{WORKFLOW}/runs?lane=mac&limit=2")
        assert page1.status_code == 200
        runs1 = page1.json()["runs"]
        assert [r["run_id"] for r in runs1] == [
            str(r_tie_a.run_id),
            str(r_tie_b.run_id),
        ]
        assert (
            runs1[0]["session_count"],
            runs1[0]["step_count"],
            runs1[0]["total_tokens"],
        ) == (2, 10, 350)
        db.sessions[UUID(int=301)].estimated_cost_usd = 0.02
        db.sessions[UUID(int=302)].last_batch = 1
        mixed = await client.get(f"/workflows/{WORKFLOW}/runs?lane=mac&limit=2")
        partial = mixed.json()["runs"][0]
        assert partial["estimated_cost_usd"] == 0.02
        assert (partial["priced_sessions"], partial["total_sessions"]) == (1, 2)
        db.sessions[UUID(int=302)].estimated_cost_usd = 0.03
        both = await client.get(f"/workflows/{WORKFLOW}/runs?lane=mac&limit=2")
        assert both.json()["runs"][0]["estimated_cost_usd"] == pytest.approx(0.05)
        assert both.json()["runs"][0]["priced_sessions"] == 2
        db.sessions[UUID(int=301)].estimated_cost_usd = 1e308
        db.sessions[UUID(int=302)].estimated_cost_usd = 1e308
        overflow = await client.get(f"/workflows/{WORKFLOW}/runs?lane=mac&limit=2")
        overflowed = overflow.json()["runs"][0]
        assert overflowed["estimated_cost_usd"] is None
        assert (
            overflowed["session_count"],
            overflowed["step_count"],
            overflowed["total_tokens"],
        ) == (2, 10, 350)
        assert (
            runs1[1]["session_count"],
            runs1[1]["step_count"],
            runs1[1]["total_tokens"],
        ) == (1, 2, None)

        page2 = await client.get(
            f"/workflows/{WORKFLOW}/runs?lane=mac&limit=2&before={r_tie_a.run_id}"
        )
        assert page2.status_code == 200
        runs2 = page2.json()["runs"]
        assert [r["run_id"] for r in runs2] == [str(r_tie_b.run_id), str(r_old.run_id)]
        assert (
            runs2[1]["session_count"],
            runs2[1]["step_count"],
            runs2[1]["total_tokens"],
            runs2[1]["source_url"],
        ) == (0, 0, None, "https://example.com/pr/1")

        unknown_before = await client.get(
            f"/workflows/{WORKFLOW}/runs?before={UUID(int=999)}"
        )
        assert unknown_before.status_code == 200
        assert unknown_before.json() == {"runs": []}


_LEAD = (
    "owner",
    "key1",
    "058cfb41540c359d3f4d79211874fe7e88189e46a5e5910a88e7e3bf1cd4c167",
)
_OTHER = (
    "owner",
    "key2",
    "3737791650b862dd9c827e5f8f3ecfd0a43a617320719574678ac697c77b4a3d",
)


def _gateway_db() -> _FakeWorkflowDb:
    """Two runs on different keys, a helper and an unrelated subscription session."""
    db = _FakeWorkflowDb(readers={OWNER.user_id, SHAREE.user_id})
    a = _make_run(UUID(int=701), ended_at=T0)
    b = _make_run(UUID(int=702), name="second", folder="second")
    db.runs = {a.run_id: a, b.run_id: b}
    for number, run, name, parent, prefix, estimate in (
        (711, a, "helper", "lead", "key1", 1.0),
        (712, a, "lead", None, "key1", 2.0),
        (713, a, "subscription", None, "key1", 0.50),
        (714, b, "other", None, "key2", 4.0),
    ):
        sid = UUID(int=number)
        db.sessions[sid] = _make_session(
            sid,
            run.run_id,
            cli_session_id=name,
            parent_cli_session_id=parent,
            se_key_prefix=prefix,
            last_batch=1,
            estimated_cost_usd=estimate,
            ended_at=run.ended_at,
        )
    db.gateway = {_LEAD: (Decimal("2.40"), 3, 3), _OTHER: (Decimal("3.75"), 4, 5)}
    return db


async def test_gateway_cost_one_lookup_per_page_and_no_helper_estimate(
    tmp_path: Path,
) -> None:
    """The list and detail separate recorded calls from uncovered estimates."""
    db = _gateway_db()
    app = _build_app(db, _SpyStore(tmp_path))
    path = f"/workflows/{WORKFLOW}/runs"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        first, second = (await client.get(path)).json()["runs"]
        measured = {"cost_usd": 2.4, "cost_usd_known": 3, "call_count": 3}
        total = {
            **measured,
            "unmatched_session_count": 1,
            "unmatched_estimated_cost_usd": 0.5,
        }
        assert first.get("gateway_cost") == total
        assert second["gateway_cost"] == {
            "cost_usd": 3.75,
            "cost_usd_known": 4,
            "call_count": 5,
            "unmatched_session_count": 0,
            "unmatched_estimated_cost_usd": None,
        }
        assert db.gateway_reads == 1
        body = (await client.get(f"{path}/{first['run_id']}")).json()
        assert body["gateway_cost"] == total
        assert first["estimated_cost_usd"] == body["estimated_cost_usd"] == 3.5
        helper, lead, subscription = body["sessions"]
        assert helper["gateway_cost_included_in_parent"] is True
        assert helper["estimated_cost_usd"] == 1
        assert "gateway_cost" not in helper
        assert lead["gateway_cost"] == measured
        assert "gateway_cost" not in subscription
        assert db.gateway_reads == 2
        for private in ("se_key_prefix", "key1", "key2", _LEAD[2], _OTHER[2]):
            assert private not in json.dumps([body, first, second])


@pytest.mark.parametrize(
    ("cli", "covered", "remainder"),
    [
        ("codex", True, 0.5),
        ("pi", None, 1.5),
        ("antigravity", None, 1.5),
        ("grok", None, 1.5),
        ("custom", None, 1.5),
    ],
)
async def test_gateway_cost_helper_needs_shared_session_headers(
    cli: str, covered: bool | None, remainder: float
) -> None:
    """A parent match alone cannot hide helper estimates for other uploaders."""
    db = _gateway_db()
    for number in (711, 712):
        db.sessions[UUID(int=number)].cli = cli
    page = await trace_reads.list_workflow_runs(db.session, OWNER, WORKFLOW)
    detail = await trace_reads.read_workflow_run(
        db.session, OWNER, WORKFLOW, UUID(int=701)
    )
    for row in (page[0], detail):
        assert row.gateway_cost is not None
        assert row.gateway_cost.cost_usd == 2.4
        assert row.gateway_cost.unmatched_estimated_cost_usd == remainder
    assert detail.sessions[0].gateway_cost_included_in_parent is covered


async def test_gateway_cost_hidden_on_shares_and_stream_state(tmp_path: Path) -> None:
    """Sharing grants estimates, including after an owner read, until revoked."""
    db = _gateway_db()
    rid = UUID(int=701)
    admin = Principal(user_id=OWNER.user_id, role=Role.ADMIN)
    detail = await trace_reads.read_workflow_run(db.session, admin, WORKFLOW, rid)
    assert "gateway_cost" in detail.model_dump()
    app = _build_app(db, _SpyStore(tmp_path), principal=SHAREE)
    path = f"/workflows/{WORKFLOW}/runs"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        for url in (path, f"{path}/{rid}"):
            response = await client.get(url)
            assert response.status_code == 200
            assert "gateway_cost" not in response.text
            assert "se_key_prefix" not in response.text
            assert "key1" not in response.text
            data = response.json()
            assert (data["runs"][0] if url == path else data)[
                "estimated_cost_usd"
            ] == 3.5
        db.readers.remove(SHAREE.user_id)
        assert (await client.get(f"{path}/{rid}")).status_code == 404
    state = await trace_reads.read_workflow_session(
        db.session, OWNER, WORKFLOW, UUID(int=712)
    )
    assert state is not None and "gateway_cost" not in state.model_dump_json()
    assert db.gateway_reads == 1


@pytest.mark.parametrize(
    ("amount", "known", "expected"),
    [("0", 0, None), ("0", 3, 0), ("0.3", 2, 0.3), ("1e400", 3, None)],
)
async def test_gateway_cost_coverage(
    amount: str, known: int, expected: float | None
) -> None:
    """A zero bill, missing prices, partial subtotal and overflow remain distinct."""
    db = _gateway_db()
    db.gateway[_LEAD] = (Decimal(amount), known, 3)
    db.sessions[UUID(int=713)].estimated_cost_usd = None
    detail = (
        await trace_reads.read_workflow_run(db.session, OWNER, WORKFLOW, UUID(int=701))
    ).model_dump()
    assert detail.get("gateway_cost") == {
        "cost_usd": expected,
        "cost_usd_known": known,
        "call_count": 3,
        "unmatched_session_count": 1,
        "unmatched_estimated_cost_usd": None,
    }
    assert detail["estimated_cost_usd"] == 3.0
    assert (detail["priced_sessions"], detail["total_sessions"]) == (2, 3)
    assert detail["sessions"][1]["gateway_cost"]["cost_usd"] == expected


async def test_gateway_cost_retained_when_unmatched_total_overflows() -> None:
    """Two huge jsonb integer estimates blank the remainder and keep the bill."""
    db = _gateway_db()
    db.sessions[UUID(int=711)].parent_cli_session_id = None
    for number in (711, 713):
        db.sessions[UUID(int=number)].estimated_cost_usd = 1e308
    page = await trace_reads.list_workflow_runs(db.session, OWNER, WORKFLOW)
    detail = await trace_reads.read_workflow_run(
        db.session, OWNER, WORKFLOW, UUID(int=701)
    )
    for row in (page[0], detail):
        assert row.estimated_cost_usd is None
        assert row.gateway_cost is not None
        assert row.gateway_cost.cost_usd == 2.4
        assert row.gateway_cost.unmatched_estimated_cost_usd is None


async def test_gateway_cost_opening_key_and_late_changes() -> None:
    """Only the opening prefix matches, even for ended runs without an active key."""
    db = _gateway_db()
    db.gateway[
        (
            "owner",
            "key2",
            "664c377891b32baa9fdd06f405e48ef61a0d2b45d1baecc6e29075470f02446f",
        )
    ] = (Decimal(4), 1, 1)
    for dollars, calls in (("1", 1), ("1.25", 2)):
        db.gateway[_LEAD] = (Decimal(dollars), calls, calls)
        page = await trace_reads.list_workflow_runs(db.session, OWNER, WORKFLOW)
        detail = await trace_reads.read_workflow_run(
            db.session, OWNER, WORKFLOW, UUID(int=701)
        )
        for row in (page[0], detail):
            assert row.ended_at == T0
            cost = row.model_dump().get("gateway_cost")
            assert cost and cost["cost_usd"] == float(dollars)
            assert cost["call_count"] == calls
    del db.gateway[_LEAD]
    page = await trace_reads.list_workflow_runs(db.session, OWNER, WORKFLOW)
    detail = await trace_reads.read_workflow_run(
        db.session, OWNER, WORKFLOW, UUID(int=701)
    )
    for row in (page[0], detail):
        assert "gateway_cost" not in row.model_dump_json()
        assert row.estimated_cost_usd == 3.5


async def test_gateway_cost_nested_and_duplicate_matches_are_counted_once() -> None:
    """Count each summary once despite duplicate matches and parent cycles."""
    db = _gateway_db()
    rid = UUID(int=701)
    db.sessions[UUID(int=713)].parent_cli_session_id = "helper"
    db.sessions[UUID(int=712)].parent_cli_session_id = "subscription"
    db.sessions[UUID(int=715)] = _make_session(
        UUID(int=715), rid, cli="codex", cli_session_id="lead", se_key_prefix="key1"
    )
    other = db.sessions[UUID(int=714)]
    other.run_id = rid
    detail = (
        await trace_reads.read_workflow_run(db.session, OWNER, WORKFLOW, rid)
    ).model_dump()
    assert detail.get("gateway_cost") == {
        "cost_usd": 6.15,
        "cost_usd_known": 7,
        "call_count": 8,
        "unmatched_session_count": 0,
        "unmatched_estimated_cost_usd": None,
    }
    assert detail["sessions"][2]["gateway_cost_included_in_parent"] is True


async def test_gateway_cost_orphan_repriced_when_parent_arrives() -> None:
    """A missing or different-CLI parent cannot cover a helper's estimate."""
    db = _gateway_db()
    rid = UUID(int=701)
    lead = db.sessions.pop(UUID(int=712))
    helper = db.sessions[UUID(int=711)]
    helper.se_key_prefix = None
    db.sessions[UUID(int=713)].se_key_prefix = None
    page = await trace_reads.list_workflow_runs(db.session, OWNER, WORKFLOW, limit=1)
    assert "gateway_cost" not in page[0].model_dump()
    assert db.gateway_reads == 0
    assert (
        await trace_reads.list_workflow_runs(db.session, OWNER, WORKFLOW, lane="empty")
        == []
    )
    assert db.gateway_reads == 0
    db.sessions[lead.session_id] = lead
    for cli, remainder in (("codex", 1.5), ("claude-code", 0.5)):
        helper.cli = cli
        detail = await trace_reads.read_workflow_run(db.session, OWNER, WORKFLOW, rid)
        cost = detail.model_dump().get("gateway_cost")
        assert cost and cost["unmatched_estimated_cost_usd"] == remainder


async def test_agent_chains_follow_session_order_across_clis() -> None:
    """Seat chains span overlapping sessions and stay distinct from CLI fallbacks."""
    db = _FakeWorkflowDb(readers={SHAREE.user_id})
    rid = UUID(int=401)
    db.runs[rid] = _make_run(rid)
    late = T0 + timedelta(seconds=20)
    end = T0 + timedelta(seconds=10)
    for number, cli, seat, tokens, price in (
        (4, "codex", "codex", 7, None),
        (3, "codex", None, None, None),
        (1, "codex", "builder", 5, None),
        (2, "claude-code", "builder", 2, 0.0),
        (5, "codex", None, None, 2.5),
    ):
        sid = UUID(int=number)
        db.sessions[sid] = _make_session(
            sid,
            rid,
            cli=cli,
            cli_session_id=str(number),
            seat=seat,
            last_batch=1,
            step_count=number,
            total_tokens=tokens,
            estimated_cost_usd=price,
            started_at=end if number == 1 else T0,
            last_event_at=late if number == 2 else end if number == 1 else T0,
            ended_at=end,
        )
    detail = await trace_reads.read_workflow_run(db.session, SHAREE, WORKFLOW, rid)
    body = detail.model_dump()
    assert body["estimated_cost_usd"] == 2.5
    assert (body["priced_sessions"], body["total_sessions"]) == (2, 5)
    builder, fallback, named = body["agents"]
    assert builder == {
        "label": "builder",
        "seat": "builder",
        "session_ids": [UUID(int=2), UUID(int=1)],
        "started_at": T0,
        "last_activity_at": late,
        "step_count": 3,
        "total_tokens": 7,
        "estimated_cost_usd": 0.0,
        "priced_sessions": 1,
        "total_sessions": 2,
    }
    assert fallback["seat"] is None and fallback["label"] == "codex"
    assert fallback["session_ids"] == [UUID(int=3), UUID(int=5)]
    assert fallback["last_activity_at"] == end
    assert fallback["total_tokens"] is None and fallback["estimated_cost_usd"] == 2.5
    assert named["seat"] == "codex" and named["session_ids"] == [UUID(int=4)]
    assert named["estimated_cost_usd"] is None and named["priced_sessions"] == 0


async def test_empty_run_has_no_agents_or_prices() -> None:
    """A run can be listed before its first agent arrives."""
    db = _FakeWorkflowDb()
    rid = UUID(int=501)
    db.runs[rid] = _make_run(rid)
    session = db.session
    detail = await trace_reads.read_workflow_run(session, OWNER, WORKFLOW, rid)
    assert detail.model_dump().get("agents") == []
    assert "metrics" not in detail.model_dump()
    (listed,) = await trace_reads.list_workflow_runs(session, OWNER, WORKFLOW)
    for run in (detail, listed):
        assert run.total_sessions == run.priced_sessions == run.session_count == 0
        assert run.estimated_cost_usd is None and run.total_tokens is None


async def test_run_detail_and_agents_expose_live_metrics_with_partial_coverage() -> (
    None
):
    """Detail and agents sum valid session metrics, skipping stale rows."""
    from ge_api.services import live_metrics

    db = _FakeWorkflowDb(readers={SHAREE.user_id})
    rid = UUID(int=502)
    db.runs[rid] = _make_run(rid)

    # Claude Code session: 2 batches, with a split reply (2 model_calls, 1 usage_calls).
    b1 = live_metrics.count_batch(
        [
            {
                "source": "agent",
                "timestamp": "2026-12-30T10:00:01Z",
                "metrics": {
                    "prompt_tokens": 1000,
                    "cached_tokens": 700,
                    "completion_tokens": 50,
                    "extra": {"cache_creation_input_tokens": 200},
                },
                "tool_calls": [{"tool_call_id": "c1", "function_name": "Bash"}],
                "observation": {
                    "results": [
                        {
                            "source_call_id": "c1",
                            "extra": {"tool_result_is_error": True},
                        }
                    ]
                },
            },
            {
                "source": "agent",
                "timestamp": "2026-12-30T10:00:02Z",
                "tool_calls": [{"tool_call_id": "c2", "function_name": "Read"}],
                "observation": {"results": [{"source_call_id": "c2"}]},
            },
        ],
        "claude-code",
    )
    b2 = live_metrics.count_batch(
        [
            {
                "source": "agent",
                "timestamp": "2026-12-30T10:00:05Z",
                "metrics": {
                    "prompt_tokens": 1000,
                    "cached_tokens": 700,
                    "completion_tokens": 50,
                },
            }
        ],
        "claude-code",
    )
    claude_stored = live_metrics.fold(live_metrics.fold(None, b1, 1), b2, 2)
    stale_stored = live_metrics.fold(None, b1, 1)

    # Codex session: tool results lack failure flags so tool_errors stays None.
    codex_batch = live_metrics.count_batch(
        [
            {
                "source": "agent",
                "timestamp": "2026-12-30T10:00:01Z",
                "metrics": {
                    "prompt_tokens": 500,
                    "cached_tokens": 100,
                    "completion_tokens": 100,
                },
                "tool_calls": [
                    {"tool_call_id": "x1", "function_name": "exec"},
                    {"tool_call_id": "x2", "function_name": "exec"},
                ],
                "observation": {
                    "results": [
                        {"source_call_id": "x1", "content": "ok"},
                        {"source_call_id": "x2", "content": "exit 1"},
                    ]
                },
            }
        ],
        "codex",
    )
    codex_stored = live_metrics.fold(None, codex_batch, 1)

    db.sessions[UUID(int=601)] = _make_session(
        UUID(int=601),
        rid,
        cli="claude-code",
        cli_session_id="s1",
        seat="builder",
        last_batch=2,
        step_count=3,
        metrics=claude_stored,
        started_at=T0,
    )
    db.sessions[UUID(int=602)] = _make_session(
        UUID(int=602),
        rid,
        cli="claude-code",
        cli_session_id="s2",
        seat="builder",
        last_batch=2,
        step_count=4,
        metrics=stale_stored,
        started_at=T0 + timedelta(seconds=1),
    )
    db.sessions[UUID(int=603)] = _make_session(
        UUID(int=603),
        rid,
        cli="codex",
        cli_session_id="s3",
        seat="reviewer",
        last_batch=1,
        step_count=1,
        metrics=codex_stored,
        started_at=T0 + timedelta(seconds=2),
    )
    db.sessions[UUID(int=604)] = _make_session(
        UUID(int=604),
        rid,
        cli="pi",
        cli_session_id="s4",
        seat="legacy",
        last_batch=1,
        step_count=1,
        metrics=None,
        started_at=T0 + timedelta(seconds=3),
    )

    detail = await trace_reads.read_workflow_run(db.session, SHAREE, WORKFLOW, rid)
    body = detail.model_dump()
    assert body["metrics"]["measured_sessions"] == 2
    assert body["metrics"]["total_sessions"] == 4
    run_measures = body["metrics"]["measures"]
    assert run_measures["model_calls"] == {
        "value": 4,
        "source": "live session steps",
        "covered": 4,
        "eligible": 4,
    }
    assert run_measures["input_tokens"] == {
        "value": 2500,
        "source": "live session steps",
        "covered": 3,
        "eligible": 4,
    }
    assert run_measures["cached_input_tokens"] == {
        "value": 1500,
        "source": "live session steps",
        "covered": 3,
        "eligible": 4,
    }
    assert run_measures["output_tokens"] == {
        "value": 200,
        "source": "live session steps",
        "covered": 3,
        "eligible": 4,
    }
    assert run_measures["cache_write_input_tokens"] == {
        "value": 200,
        "source": "live session steps",
        "covered": 1,
        "eligible": 4,
    }
    assert run_measures["net_tokens"] == {
        "value": 1200,
        "source": "live session steps",
        "covered": 3,
        "eligible": 4,
    }
    assert run_measures["cache_hit_rate"]["value"] == pytest.approx(0.6)
    assert (
        run_measures["cache_hit_rate"]["covered"],
        run_measures["cache_hit_rate"]["eligible"],
    ) == (3, 4)
    assert run_measures["tool_calls"] == {
        "value": 4,
        "source": "live session steps",
        "covered": 4,
        "eligible": 4,
    }
    assert run_measures["tool_errors"] == {
        "value": 1,
        "source": "live session steps",
        "covered": 2,
        "eligible": 4,
    }

    builder, reviewer, legacy = body["agents"]
    assert builder["metrics"]["measured_sessions"] == 1
    assert builder["metrics"]["total_sessions"] == 2
    assert builder["metrics"]["measures"]["model_calls"]["value"] == 3
    assert builder["metrics"]["measures"]["net_tokens"]["value"] == 700
    assert builder["metrics"]["measures"]["net_tokens"]["covered"] == 2
    assert builder["metrics"]["measures"]["net_tokens"]["eligible"] == 3
    assert builder["metrics"]["measures"]["cache_hit_rate"]["value"] == pytest.approx(
        0.7
    )
    assert builder["metrics"]["measures"]["tool_calls"]["value"] == 2
    assert builder["metrics"]["measures"]["tool_errors"]["value"] == 1

    assert reviewer["metrics"]["measured_sessions"] == 1
    assert reviewer["metrics"]["total_sessions"] == 1
    assert reviewer["metrics"]["measures"]["tool_calls"]["value"] == 2
    assert reviewer["metrics"]["measures"]["tool_errors"]["value"] is None
    assert reviewer["metrics"]["measures"]["tool_errors"]["covered"] == 0
    assert reviewer["metrics"]["measures"]["tool_errors"]["eligible"] == 2

    assert "metrics" not in legacy

    listed = await trace_reads.list_workflow_runs(db.session, SHAREE, WORKFLOW)
    lanes = await trace_reads.list_workflow_lanes(db.session, SHAREE, WORKFLOW)
    assert "metrics" not in listed[0].model_dump()
    assert "metrics" not in lanes[0].newest.model_dump()


async def test_run_detail_preserves_big_ints_and_omits_all_unmeasured() -> None:
    """Unbounded JSONB integer counters stay ints; unmeasured runs omit metrics."""
    from ge_api.services import live_metrics

    db = _FakeWorkflowDb()
    rid_legacy = UUID(int=503)
    db.runs[rid_legacy] = _make_run(rid_legacy, name="legacy")
    db.sessions[UUID(int=610)] = _make_session(
        UUID(int=610), rid_legacy, last_batch=2, metrics={"last_batch": 1, "totals": {}}
    )
    legacy_detail = await trace_reads.read_workflow_run(
        db.session, OWNER, WORKFLOW, rid_legacy
    )
    assert "metrics" not in legacy_detail.model_dump()
    assert "metrics" not in legacy_detail.agents[0].model_dump()

    huge = 10**20 + 7
    big_totals = dict.fromkeys((*live_metrics.COUNTERS, "waiting_ms", "turn_ms"), 0)
    big_totals.update(
        {
            "steps": 1,
            "model_calls": 1,
            "usage_calls": 1,
            "input_tokens": huge,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "net_tokens": huge,
        }
    )
    rid_big = UUID(int=504)
    db.runs[rid_big] = _make_run(rid_big, name="big")
    db.sessions[UUID(int=611)] = _make_session(
        UUID(int=611),
        rid_big,
        last_batch=1,
        metrics={"last_batch": 1, "last_step": None, "totals": big_totals},
    )
    big_detail = await trace_reads.read_workflow_run(
        db.session, OWNER, WORKFLOW, rid_big
    )
    assert big_detail.metrics is not None
    net = big_detail.metrics.measures["net_tokens"]
    assert type(net.value) is int
    assert net.value == huge
    assert str(huge) in big_detail.model_dump_json()

    from pydantic import ValidationError

    for bad_value in (-1, -0.5, float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            trace_reads.WorkflowMetricRead(
                value=bad_value, source="live session steps", covered=1, eligible=1
            )
    schema = trace_reads.WorkflowMetricRead.model_json_schema()["properties"]["value"]
    assert "ge" not in schema
    numeric_branches = [b for b in schema["anyOf"] if b.get("type") != "null"]
    assert all(b.get("minimum") == 0 for b in numeric_branches)


async def test_get_run_orders_sessions_oldest_first_resolves_parent_no_key_prefix(
    tmp_path: Path,
) -> None:
    """`GET /workflows/{id}/runs/{run_id}` resolves parent and omits key prefix."""
    db = _FakeWorkflowDb()
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=400), lane="mac", name="team-run")
    db.runs[run.run_id] = run
    # Child arrives before parent; orphan parent never arrives; self-parent ignored.
    child = _make_session(
        UUID(int=401),
        run.run_id,
        cli="claude-code",
        cli_session_id="sub-1",
        parent_cli_session_id="lead-1",
        step_count=3,
        total_tokens=120,
        estimated_cost_usd=0.02,
        model_name="claude-opus-5-6",
        started_at=T0,
    )
    lead = _make_session(
        UUID(int=402),
        run.run_id,
        cli="claude-code",
        cli_session_id="lead-1",
        parent_cli_session_id=None,
        step_count=5,
        total_tokens=300,
        started_at=T0 + timedelta(seconds=5),
    )
    orphan = _make_session(
        UUID(int=403),
        run.run_id,
        cli="codex",
        cli_session_id="sub-2",
        parent_cli_session_id="lead-1",
        step_count=1,
        started_at=T0 + timedelta(seconds=10),
    )
    self_parent = _make_session(
        UUID(int=404),
        run.run_id,
        cli="claude-code",
        cli_session_id="loop-1",
        parent_cli_session_id="loop-1",
        step_count=0,
        started_at=T0 + timedelta(seconds=15),
    )
    for one in (lead, orphan, child, self_parent):
        db.sessions[one.session_id] = one

    app = _build_app(db, store)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        resp = await client.get(f"/workflows/{WORKFLOW}/runs/{run.run_id}")
        assert resp.status_code == 200
        body = resp.json()
        assert (
            body["session_count"],
            body["step_count"],
            body["total_tokens"],
            body["estimated_cost_usd"],
        ) == (4, 9, 420, 0.02)
        child.estimated_cost_usd = None
        child.last_batch = 1
        resp2 = await client.get(f"/workflows/{WORKFLOW}/runs/{run.run_id}")
        assert resp2.status_code == 200
        assert resp2.json()["estimated_cost_usd"] is None
        child.estimated_cost_usd = 0.02
        child.last_batch = 0
        lead.last_batch = 0
        orphan.last_batch = 0
        self_parent.last_batch = 0
        resp3 = await client.get(f"/workflows/{WORKFLOW}/runs/{run.run_id}")
        assert resp3.json()["estimated_cost_usd"] == pytest.approx(0.02)
        child.estimated_cost_usd = 1e308
        lead.estimated_cost_usd = 1e308
        child.last_batch = 1
        lead.last_batch = 1
    detail = await trace_reads.read_workflow_run(
        db.session, OWNER, WORKFLOW, run.run_id
    )
    assert detail.estimated_cost_usd is None
    sessions = body["sessions"]
    assert [s["session_id"] for s in sessions] == [
        str(child.session_id),
        str(lead.session_id),
        str(orphan.session_id),
        str(self_parent.session_id),
    ]
    assert sessions[0]["parent_session_id"] == str(lead.session_id)
    assert sessions[0]["parent_cli_session_id"] == "lead-1"
    assert sessions[1]["parent_session_id"] is None
    # Same cli_session_id in a different CLI does not resolve as parent.
    assert sessions[2]["parent_session_id"] is None
    assert sessions[2]["parent_cli_session_id"] == "lead-1"
    assert sessions[3]["parent_session_id"] is None
    for s in sessions:
        assert "se_key_prefix" not in s


async def test_reads_and_stream_return_404_for_stranger_or_wrong_workflow(
    tmp_path: Path,
) -> None:
    """An unshared second account and wrong workflow ids get 404 on every read route."""
    db = _FakeWorkflowDb()
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=500))
    sess = _make_session(UUID(int=501), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess

    stranger_app = _build_app(db, store, principal=STRANGER)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=stranger_app), base_url="http://api"
    ) as client:
        assert (await client.get(f"/workflows/{WORKFLOW}/runs")).status_code == 404
        assert (
            await client.get(f"/workflows/{WORKFLOW}/runs/{run.run_id}")
        ).status_code == 404
        assert (
            await client.get(f"/workflows/{WORKFLOW}/sessions/{sess.session_id}/stream")
        ).status_code == 404

    owner_app = _build_app(db, store, principal=OWNER)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=owner_app), base_url="http://api"
    ) as client:
        assert (
            await client.get(f"/workflows/{OTHER_WORKFLOW}/runs")
        ).status_code == 404
        assert (
            await client.get(f"/workflows/{WORKFLOW}/runs/{UUID(int=999)}")
        ).status_code == 404
        assert (
            await client.get(f"/workflows/{WORKFLOW}/sessions/{UUID(int=999)}/stream")
        ).status_code == 404


async def test_read_workflow_session_resolves_parent_session_id() -> None:
    """Stream `state` resolves `parent_session_id` once the parent session exists."""
    db = _FakeWorkflowDb()
    run = _make_run(UUID(int=600))
    child = _make_session(
        UUID(int=601),
        run.run_id,
        cli="claude-code",
        cli_session_id="sub-1",
        parent_cli_session_id="lead-1",
    )
    db.runs[run.run_id] = run
    db.sessions[child.session_id] = child

    before = await trace_reads.read_workflow_session(
        db.session, OWNER, WORKFLOW, child.session_id
    )
    assert before is not None and before.parent_session_id is None

    lead = _make_session(
        UUID(int=602), run.run_id, cli="claude-code", cli_session_id="lead-1"
    )
    db.sessions[lead.session_id] = lead
    after = await trace_reads.read_workflow_session(
        db.session, OWNER, WORKFLOW, child.session_id
    )
    assert after is not None and after.parent_session_id == lead.session_id


async def test_stream_wakes_on_trace_run_for_late_arriving_parent(
    tmp_path: Path,
) -> None:
    """A late-arriving parent emitting `trace_run:<run_id>` updates child `state`."""
    db = _FakeWorkflowDb()
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=610))
    child = _make_session(
        UUID(int=611),
        run.run_id,
        cli="claude-code",
        cli_session_id="sub-late",
        parent_cli_session_id="lead-late",
    )
    db.runs[run.run_id] = run
    db.sessions[child.session_id] = child
    shutdown = asyncio.Event()

    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        child.session_id,
        _stream_request(db, shutdown=shutdown),
        OWNER,
        cast(Any, db),
        _services(OWNER),
        store,
    )
    it = aiter(resp.body_iterator)
    try:
        initial = await _next_frames(it, 1)
        assert initial[0][1] == "state"
        assert initial[0][2]["parent_session_id"] is None
        assert initial[0][2]["parent_cli_session_id"] == "lead-late"

        # Park the idle child stream, then insert parent and emit `trace_run:<run_id>`.
        waiting = asyncio.create_task(_next_frames(it, 1))
        await asyncio.sleep(0)
        lead = _make_session(
            UUID(int=612),
            run.run_id,
            cli="claude-code",
            cli_session_id="lead-late",
        )
        db.sessions[lead.session_id] = lead
        worker_wakes.receive(None, 0, "ge_live_changes", f"trace_run:{run.run_id}")

        updated = await asyncio.wait_for(waiting, timeout=1.0)
        assert updated[0][1] == "state"
        assert updated[0][2]["parent_session_id"] == str(lead.session_id)

        # Unrelated sibling `trace_run` notices emit no duplicate `state` frame.
        next_task = asyncio.create_task(_next_frames(it, 2))
        await asyncio.sleep(0)
        worker_wakes.receive(None, 0, "ge_live_changes", f"trace_run:{run.run_id}")
        await asyncio.sleep(0)
        await _write_batch(store, db, run, child, 1, 1)
        next_two = await asyncio.wait_for(next_task, timeout=1.0)
        assert [frame[1] for frame in next_two] == ["step", "state"]
        assert next_two[0][2]["step_id"] == 1
        assert next_two[1][2]["parent_session_id"] == str(lead.session_id)
    finally:
        shutdown.set()
        await _drain_closed(it)


async def test_stream_closes_when_presented_credential_is_revoked_or_expired(
    tmp_path: Path,
) -> None:
    """Revoking the original API key or expiring OIDC token closes before next step."""
    db = _FakeWorkflowDb()
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=620))
    sess = _make_session(UUID(int=621), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    await _write_batch(store, db, run, sess, 1, 1, notify=False)
    credential_valid = [True]
    seen_headers: list[dict[str, str]] = []

    async def auth_for_stream(headers: dict[str, str]) -> Principal | None:
        """Reject once the presented bearer credential is revoked."""
        seen_headers.append(dict(headers))
        return OWNER if credential_valid[0] else None

    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db, authorization="Bearer ge-sk-abc123.secret"),
        OWNER,
        cast(Any, db),
        _services(
            OWNER,
            backend=IdentityBackend.OIDC,
            authenticate_for_stream=auth_for_stream,
        ),
        store,
    )
    it = aiter(resp.body_iterator)
    initial = await _next_frames(it, 2)
    assert [f[1] for f in initial] == ["step", "state"]

    # Account stays active (`principal_for` still returns OWNER), but credential fails.
    waiting = asyncio.create_task(_drain_closed(it))
    await asyncio.sleep(0)
    credential_valid[0] = False
    await _write_batch(store, db, run, sess, 2, 2)
    assert await asyncio.wait_for(waiting, timeout=1.0) == []
    assert any(
        h.get("authorization") == "Bearer ge-sk-abc123.secret" for h in seen_headers
    )


async def test_stream_reauthorizes_when_user_hint_arrives_during_storage_read(
    tmp_path: Path,
) -> None:
    """An auth revocation landing mid-storage-read blocks the newly read step."""
    db = _FakeWorkflowDb(readers={OWNER.user_id, SHAREE.user_id})
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=630))
    sess = _make_session(UUID(int=631), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    await _write_batch(store, db, run, sess, 1, 1, notify=False)
    active_user: list[Principal | None] = [SHAREE]
    revoke_on_next_read = [False]
    orig_read_prefix = store.read_prefix

    async def read_with_midflight_revoke(name: str, max_bytes: int) -> bytes:
        """Revoke the user and emit a hint while batch 2 is being read."""
        data = await orig_read_prefix(name, max_bytes)
        if revoke_on_next_read[0]:
            revoke_on_next_read[0] = False
            active_user[0] = None
            command_wakes.receive(
                None, 0, "ge_task_qa_commands", f"user:{SHAREE.user_id}"
            )
        return data

    store.read_prefix = read_with_midflight_revoke  # type: ignore[method-assign]

    async def lookup(_uid: str) -> Principal | None:
        """Return the sharee's current account state."""
        return active_user[0]

    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db),
        SHAREE,
        cast(Any, db),
        _services(SHAREE, backend=IdentityBackend.OIDC, principal_for=lookup),
        store,
    )
    it = aiter(resp.body_iterator)
    await _next_frames(it, 2)

    waiting = asyncio.create_task(_drain_closed(it))
    await asyncio.sleep(0)
    revoke_on_next_read[0] = True
    await _write_batch(store, db, run, sess, 2, 2)
    assert await asyncio.wait_for(waiting, timeout=1.0) == []


async def test_stream_sends_heartbeats_while_quiet_with_no_reads_then_wakes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quiet heartbeats perform no storage, auth or DB reads; wakes stay immediate."""
    from ge_api.services import trial_stream

    monkeypatch.setattr(trial_stream, "HEARTBEAT_SECONDS", 0.01)
    db = _FakeWorkflowDb()
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=640))
    sess = _make_session(UUID(int=641), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    await _write_batch(store, db, run, sess, 1, notify=False)

    storage_reads = 0
    auth_checks = 0
    session_reads = 0
    orig_read_prefix = store.read_prefix
    orig_read_session = trace_reads.read_workflow_session

    async def count_read_prefix(name: str, max_bytes: int) -> bytes:
        """Count storage reads while forwarding to the spy store."""
        nonlocal storage_reads
        storage_reads += 1
        return await orig_read_prefix(name, max_bytes)

    async def count_auth(_headers: dict[str, str]) -> Principal | None:
        """Count reauthentication checks."""
        nonlocal auth_checks
        auth_checks += 1
        return OWNER

    async def count_session_read(*args: Any, **kwargs: Any) -> Any:
        """Count DB session reads while forwarding to trace_reads."""
        nonlocal session_reads
        session_reads += 1
        return await orig_read_session(*args, **kwargs)

    store.read_prefix = count_read_prefix  # type: ignore[method-assign]
    monkeypatch.setattr(trace_reads, "read_workflow_session", count_session_read)

    shutdown = asyncio.Event()
    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        _stream_request(db, shutdown=shutdown),
        OWNER,
        cast(Any, db),
        _services(
            OWNER,
            backend=IdentityBackend.OIDC,
            authenticate_for_stream=count_auth,
        ),
        store,
    )
    it = aiter(resp.body_iterator)
    try:
        initial = await _next_frames(it, 1)
        assert initial[0][1] == "state"
        # Batch 1 advanced sequence 0 -> 1, so one idle check runs before keepalive;
        # after the first beat, later beats must read nothing.
        first_beat = await asyncio.wait_for(anext(it), timeout=1.0)
        assert first_beat == ": heartbeat\n\n"
        before = (storage_reads, auth_checks, session_reads)

        beats = [await asyncio.wait_for(anext(it), timeout=1.0) for _ in range(3)]
        assert beats == [": heartbeat\n\n"] * 3
        assert (storage_reads, auth_checks, session_reads) == before

        await _write_batch(store, db, run, sess, 2, 1)
        step_and_state = await _next_frames(it, 2)
        assert [f[1] for f in step_and_state] == ["step", "state"]
        assert step_and_state[0][0] == "1"
    finally:
        shutdown.set()
        await _drain_closed(it)


async def test_stream_closes_on_disconnect_while_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disconnected client ends a quiet workflow stream on the next check."""
    from ge_api.services import trial_stream

    monkeypatch.setattr(trial_stream, "HEARTBEAT_SECONDS", 0.01)
    db = _FakeWorkflowDb()
    store = _SpyStore(tmp_path)
    run = _make_run(UUID(int=650))
    sess = _make_session(UUID(int=651), run.run_id)
    db.runs[run.run_id] = run
    db.sessions[sess.session_id] = sess
    await _write_batch(store, db, run, sess, 1, notify=False)

    disconnected = [False]
    request = _stream_request(db)
    request.is_disconnected = AsyncMock(side_effect=lambda: disconnected[0])  # type: ignore[method-assign]
    resp = await workflows.stream_workflow_session(
        WORKFLOW,
        sess.session_id,
        request,
        OWNER,
        cast(Any, db),
        _services(OWNER),
        store,
    )
    it = aiter(resp.body_iterator)
    initial = await _next_frames(it, 1)
    assert initial[0][1] == "state"

    disconnected[0] = True
    assert await _drain_closed(it) == []


async def test_lanes_count_every_run_and_keep_a_lane_past_the_50th(
    tmp_path: Path,
) -> None:
    """A lane whose only run is older than 50 newer ones is listed, and none is cut."""
    db = _FakeWorkflowDb()
    for number in range(1, 61):
        run = _make_run(
            UUID(int=800 + number),
            lane="busy",
            name=f"busy-{number}",
            started_at=T0 + timedelta(minutes=number),
            ended_at=None if number == 1 else T0 + timedelta(minutes=number + 1),
        )
        db.runs[run.run_id] = run
    quiet = _make_run(UUID(int=900), lane="quiet", ended_at=T0)
    db.runs[quiet.run_id] = quiet
    other = _make_run(UUID(int=901), workflow_id=OTHER_WORKFLOW, lane="quiet")
    db.runs[other.run_id] = other
    app = _build_app(db, _SpyStore(tmp_path))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        page = (await client.get(f"/workflows/{WORKFLOW}/runs")).json()["runs"]
        assert "quiet" not in {run["lane"] for run in page}
        assert len(page) == 50 and all(run["ended_at"] is not None for run in page)
        found = await client.get(f"/workflows/{WORKFLOW}/lanes")
    assert found.status_code == 200
    lanes = found.json()["lanes"]
    assert [
        (lane["name"], lane["runs"], lane["newest"]["run_id"]) for lane in lanes
    ] == [("busy", 60, str(UUID(int=860))), ("quiet", 1, str(quiet.run_id))]
    assert lanes[0].get("has_open_run") is True
    assert lanes[1].get("has_open_run") is False


async def test_run_outcomes_follow_workflow_access(tmp_path: Path) -> None:
    """A reader sees the report on all three views until the owner revokes access."""
    db = _FakeWorkflowDb(readers={OWNER.user_id, SHAREE.user_id})
    run = _make_run(UUID(int=900), ended_at=T0)
    counts = dict(
        outcome=2, round=1, finding=0, reopen=0, regression=0, mistake=0, wrong=0
    )
    run.outcomes = {"counts": counts, "seats": []}
    db.runs[run.run_id] = run
    app = _build_app(db, _SpyStore(tmp_path), principal=SHAREE)
    path = f"/workflows/{WORKFLOW}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        runs = (await client.get(f"{path}/runs")).json()["runs"]
        lanes = (await client.get(f"{path}/lanes")).json()["lanes"]
        detail = (await client.get(f"{path}/runs/{run.run_id}")).json()
        for item in (runs[0], lanes[0]["newest"], detail):
            assert item.get("outcomes") == {"counts": counts, "seats": []}
        db.readers.remove(SHAREE.user_id)
        for suffix in ("runs", "lanes", f"runs/{run.run_id}"):
            assert (await client.get(f"{path}/{suffix}")).status_code == 404


async def test_lanes_are_read_by_the_runs_lists_rule(tmp_path: Path) -> None:
    """The owner and a sharee get each run as GET /runs gives it; others get 404."""
    db = _gateway_db()
    db.runs[UUID(int=702)].lane = "second"
    db.sessions[UUID(int=713)].estimated_cost_usd = None
    path = f"/workflows/{WORKFLOW}"
    for principal in (OWNER, SHAREE):
        app = _build_app(db, _SpyStore(tmp_path), principal=principal)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://api"
        ) as client:
            runs = (await client.get(f"{path}/runs")).json()["runs"]
            lanes = (await client.get(f"{path}/lanes")).json()["lanes"]
        listed = {run["lane"]: run for run in runs}
        assert {lane["name"]: lane["newest"] for lane in lanes} == listed
        assert listed["default"]["estimated_cost_usd"] == 3.0
        assert listed["default"]["priced_sessions"] == 2
        assert listed["default"]["total_sessions"] == 3
        assert {lane["name"]: lane.get("has_open_run") for lane in lanes} == {
            "default": False,
            "second": True,
        }
        assert all(("gateway_cost" in run) is (principal is OWNER) for run in runs)
    admin = Principal(user_id=SHAREE.user_id, role=Role.ADMIN)
    for principal, workflow in (
        (STRANGER, WORKFLOW),
        (admin, WORKFLOW),
        (OWNER, OTHER_WORKFLOW),
    ):
        app = _build_app(db, _SpyStore(tmp_path), principal=principal)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://api"
        ) as client:
            refused = await client.get(f"/workflows/{workflow}/lanes")
        assert refused.status_code == 404
        assert refused.json() == {"detail": "Workflow not found"}
    db.readers.remove(SHAREE.user_id)
    app = _build_app(db, _SpyStore(tmp_path), principal=SHAREE)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        assert (await client.get(f"{path}/lanes")).status_code == 404


async def test_lanes_are_ordered_by_their_newest_runs_last_activity() -> None:
    """A batch or an end counts, ties go by name, and the newest run is by its start."""
    db = _FakeWorkflowDb()

    def add(
        number: int,
        lane: str,
        started: int,
        *,
        last_event_at: int | None = None,
        ended_at: int | None = None,
    ) -> None:
        """Keep one run whose times are minutes after T0."""
        run = _make_run(
            UUID(int=number),
            lane=lane,
            name=f"run-{number}",
            started_at=T0 + timedelta(minutes=started),
            last_event_at=T0 + timedelta(minutes=last_event_at)
            if last_event_at is not None
            else None,
            ended_at=T0 + timedelta(minutes=ended_at) if ended_at is not None else None,
        )
        db.runs[run.run_id] = run

    # Still going, started first; its batch is after each other lane's newest run.
    add(1, "running", 0, last_event_at=50)
    # Ended late, but not the newest start in its lane, so that end does not count.
    add(2, "tie-b", 1, ended_at=90)
    # Two runs started together: the lower id is the newest, as in the runs list.
    add(6, "tie-b", 2, ended_at=30)
    add(3, "tie-b", 2, ended_at=30)
    # Started before the other tied lane's newest run, so only the two ends tie them.
    add(4, "tie-a", 1, ended_at=30)
    # A batch that arrived after the end counts too.
    add(5, "late", 4, ended_at=5, last_event_at=40)
    session = db.session
    lanes = await trace_reads.list_workflow_lanes(session, OWNER, WORKFLOW)
    assert [(lane.name, lane.runs, lane.newest.name) for lane in lanes] == [
        ("running", 1, "run-1"),
        ("late", 1, "run-5"),
        ("tie-a", 1, "run-4"),
        ("tie-b", 3, "run-3"),
    ]
    assert lanes[0].newest.ended_at is None
    db.runs.clear()
    assert await trace_reads.list_workflow_lanes(session, OWNER, WORKFLOW) == []
