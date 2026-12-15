"""DB-free unit tests for owner-scoped gateway call reader, cursors, live wakes,
and migration DDL (STA-774)."""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import operator
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi import FastAPI, HTTPException
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import elements, operators
from starlette.requests import Request
from starlette.responses import Response

from ge_api.db.tables.gateway_routes import GatewayCallDeletion, GatewayCallRecord
from ge_api.deps import get_api_config, get_current_user, get_session
from ge_api.main import _apply_private_cache_boundary, fastapi_app
from ge_api.routers import gateway_calls as routes
from ge_api.schemas import GatewayCallRecordRead
from ge_api.services import gateway_calls as svc
from ge_api.services.live_changes import LIVE_KINDS, readable_subjects
from ge_api.settings import ApiSettings
from ge_api.testing import API_ROOT
from ge_core.ports.identity import Principal, Role

T0 = datetime(2026, 12, 11, 1, 0, 0, tzinfo=UTC)
OWNER = Principal(user_id="user-owner", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="user-admin", role=Role.ADMIN)


def _record(
    object_name: str = "users/user-owner/sessions/s1/call-1.json.gz",
    *,
    call_id: str = "call-1",
    user_id: str = "user-owner",
    key_kind: str = "se",
    se_key_prefix: str | None = "aabbccddeeff",
    saved_key: str | None = "anthro_main",
    session: str | None = "sess-1",
    run_summary_id: str | None = None,
    model: str | None = "claude-sonnet-5-5",
    provider: str | None = "anthropic",
    status: str = "success",
    error_code: str | None = None,
    started_at: datetime | None = T0,
    ended_at: datetime | None = T0 + timedelta(seconds=2),
    prompt_tokens: int | None = 100,
    completion_tokens: int | None = 50,
    cache_read_tokens: int | None = 20,
    cache_write_tokens: int | None = 10,
    cost_usd: Decimal | None = Decimal("0.0125"),
    object_created_at: datetime | None = T0 + timedelta(seconds=3),
    created_at: datetime = T0 + timedelta(seconds=4),
) -> GatewayCallRecord:
    """Build a schema-valid GatewayCallRecord row satisfying all NOT NULL columns."""
    return GatewayCallRecord(
        object_name=object_name,
        call_id=call_id,
        user_id=user_id,
        key_kind=key_kind,
        se_key_prefix=se_key_prefix,
        job_id=None,
        trial_id=None,
        saved_key=saved_key,
        session=session,
        run_summary_id=run_summary_id,
        agent=None,
        parent_agent=None,
        trace_id="tr-1",
        traceparent=None,
        model=model,
        provider=provider,
        status=status,
        error_code=error_code,
        started_at=started_at,
        first_token_at=started_at,
        ended_at=ended_at,
        duration_ms=2000,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        cost_usd=cost_usd,
        size_bytes=512,
        object_created_at=object_created_at,
        created_at=created_at,
    )


def _deletion(
    *,
    user_id: str = "user-owner",
    cutoff: datetime = T0 + timedelta(seconds=10),
    account_deleted: bool = False,
    pending: bool = True,
) -> GatewayCallDeletion:
    """Build a schema-valid GatewayCallDeletion row."""
    return GatewayCallDeletion(
        user_id=user_id,
        cutoff=cutoff,
        account_deleted=account_deleted,
        pending=pending,
        generation=1,
    )


def _compile(stmt: Any) -> tuple[str, dict[str, Any]]:
    """Compile a SQLAlchemy statement with the PostgreSQL dialect and return params."""
    compiled = stmt.compile(dialect=postgresql.dialect())
    return str(compiled), dict(compiled.params)


def _fake_session_scalars(
    rows: list[Any], *, deletion: GatewayCallDeletion | None = None
) -> tuple[AsyncMock, list[Any]]:
    """Return an AsyncSession mock capturing executed statements and yielding *rows*."""
    captured: list[Any] = []
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = deletion

    async def execute(stmt: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
        """Record the executed statement and return a fake scalar/row result."""
        captured.append(stmt)
        result = MagicMock()
        result.scalars.return_value.all.return_value = rows
        result.all.return_value = rows
        return result

    session.execute.side_effect = execute
    return session, captured


@pytest.mark.anyio
async def test_records_route_scopes_strictly_to_caller_even_for_admin() -> None:
    """Admin callers see only their own user_id with no admin bypass in SQL."""
    row = _record(user_id=ADMIN.user_id)
    session, captured = _fake_session_scalars([row])
    page = await routes.get_gateway_call_records(
        principal=ADMIN,
        session=cast(AsyncSession, session),
        settings=ApiSettings(),
    )
    assert len(page.items) == 1
    assert page.next_cursor is None
    session.get.assert_awaited_once_with(GatewayCallDeletion, ADMIN.user_id)
    query_stmt = next(
        stmt for stmt in captured if "gateway_call_records" in _compile(stmt)[0]
    )
    sql, params = _compile(query_stmt)
    assert "gateway_call_records.user_id = %(user_id_1)s" in sql
    assert params["user_id_1"] == ADMIN.user_id
    assert "object_name" not in page.items[0].model_dump()


@pytest.mark.anyio
async def test_sessions_route_scopes_strictly_to_caller_even_for_admin() -> None:
    """Sessions endpoint scopes strictly to principal.user_id with no admin bypass."""
    session, captured = _fake_session_scalars([])
    page = await routes.get_gateway_call_sessions(
        principal=ADMIN,
        session=cast(AsyncSession, session),
        settings=ApiSettings(),
    )
    assert page.items == []
    assert page.next_cursor is None
    session.get.assert_awaited_once_with(GatewayCallDeletion, ADMIN.user_id)
    query_stmt = next(
        stmt for stmt in captured if "gateway_call_records" in _compile(stmt)[0]
    )
    sql, params = _compile(query_stmt)
    assert "gateway_call_records.user_id = %(user_id_1)s" in sql
    assert params["user_id_1"] == ADMIN.user_id
    assert (
        "GROUP BY gateway_call_records.se_key_prefix, gateway_call_records.session"
        in sql
    )
    assert (
        "WHEN (gateway_call_records.session IS NULL) THEN gateway_call_records.job_id"
        in sql
    )
    assert (
        "WHEN (gateway_call_records.session IS NULL) THEN gateway_call_records.trial_id"
        in sql
    )


@pytest.mark.anyio
async def test_deletion_cutoff_and_account_tombstone_in_queries() -> None:
    """Account deletion short-circuits; pending/settled cutoffs emit scalar filters."""
    tombstone = _deletion(user_id=OWNER.user_id, account_deleted=True, pending=False)
    session_tomb, captured_tomb = _fake_session_scalars([_record()], deletion=tombstone)
    page_tomb = await routes.get_gateway_call_records(
        principal=OWNER,
        session=cast(AsyncSession, session_tomb),
        settings=ApiSettings(),
    )
    assert page_tomb.items == []
    assert page_tomb.next_cursor is None
    assert captured_tomb == []

    pending = _deletion(user_id=OWNER.user_id, account_deleted=False, pending=True)
    session_pend, captured_pend = _fake_session_scalars([], deletion=pending)
    await routes.get_gateway_call_records(
        principal=OWNER,
        session=cast(AsyncSession, session_pend),
        settings=ApiSettings(),
    )
    pend_stmt = next(
        stmt for stmt in captured_pend if "gateway_call_records" in _compile(stmt)[0]
    )
    sql_pend, params_pend = _compile(pend_stmt)
    assert "gateway_call_records.object_created_at >" in sql_pend
    assert "IS NULL" not in sql_pend
    assert pending.cutoff in params_pend.values()

    settled = _deletion(user_id=OWNER.user_id, account_deleted=False, pending=False)
    sql_set, _ = _compile(svc.build_records_query(OWNER.user_id, deletion=settled))
    assert "gateway_call_records.object_created_at IS NULL OR" in sql_set
    assert "gateway_call_records.object_created_at >" in sql_set


def _eval_expr(expr: Any, row: GatewayCallRecord) -> Any:
    """Evaluate a production SQLAlchemy expression against *row* using SQL 3VL."""
    if isinstance(expr, elements.False_):
        return False
    if isinstance(expr, elements.True_):
        return True
    if isinstance(expr, elements.BindParameter):
        return expr.value
    if isinstance(expr, elements.Null):
        return None
    if isinstance(expr, sa.Column):
        return getattr(row, expr.name)
    if isinstance(expr, elements.Tuple):
        return tuple(_eval_expr(c, row) for c in expr.clauses)
    if isinstance(expr, elements.BooleanClauseList):
        vals = [_eval_expr(c, row) for c in expr.clauses]
        if expr.operator is operators.or_:
            return any(v is True for v in vals)
        if expr.operator is operators.and_:
            return all(v is True for v in vals)
        raise AssertionError(f"unsupported boolean operator: {expr.operator}")
    if isinstance(expr, elements.BinaryExpression):
        left = _eval_expr(expr.left, row)
        right = _eval_expr(expr.right, row)
        if expr.operator is operators.is_:
            return left is right
        if expr.operator is operators.is_not:
            return left is not right
        if left is None or right is None:
            return False
        cmp_ops = {
            operators.eq: operator.eq,
            operators.gt: operator.gt,
            operators.ge: operator.ge,
            operators.lt: operator.lt,
            operators.le: operator.le,
        }
        if expr.operator in cmp_ops:
            return bool(cmp_ops[expr.operator](left, right))
        raise AssertionError(f"unsupported binary operator: {expr.operator}")
    raise AssertionError(f"unsupported SQLAlchemy clause: {type(expr).__name__}")


def _run_records_query(
    stmt: sa.Select[tuple[GatewayCallRecord]], rows: list[GatewayCallRecord]
) -> list[GatewayCallRecord]:
    """Execute production `stmt` WHERE/ORDER BY/LIMIT clauses against fixture *rows*."""
    matched = [
        row
        for row in rows
        if all(_eval_expr(clause, row) is True for clause in stmt._where_criteria)
    ]
    for clause in reversed(stmt._order_by_clauses):
        desc = isinstance(clause, elements.UnaryExpression) and (
            clause.modifier is operators.desc_op
        )
        col: Any = (
            clause.element if isinstance(clause, elements.UnaryExpression) else clause
        )
        matched.sort(key=lambda r: _eval_expr(col, r), reverse=desc)
    limit = stmt._limit_clause
    if isinstance(limit, elements.BindParameter) and isinstance(limit.value, int):
        matched = matched[: limit.value]
    return matched


def _eval_session(
    rows: list[GatewayCallRecord], *, deletion: GatewayCallDeletion | None = None
) -> AsyncMock:
    """Mock AsyncSession that runs production SQLAlchemy SELECTs over *rows*."""
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = deletion

    async def execute(stmt: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
        """Evaluate *stmt* against *rows* using production clauses."""
        result = MagicMock()
        if "gateway_call_records" in _compile(stmt)[0]:
            result.scalars.return_value.all.return_value = _run_records_query(
                stmt, rows
            )
        return result

    session.execute.side_effect = execute
    return session


@pytest.mark.anyio
async def test_production_deletion_predicates_cover_cutoff_tombstone_and_nulls() -> (
    None
):
    """Production record predicates enforce deletion cutoff, NULLs, and ownership."""
    cutoff = T0 + timedelta(seconds=10)
    before = _record(
        "obj-before", call_id="before", object_created_at=cutoff - timedelta(seconds=1)
    )
    at_cutoff = _record("obj-at", call_id="at", object_created_at=cutoff)
    after = _record(
        "obj-after", call_id="after", object_created_at=cutoff + timedelta(seconds=1)
    )
    null_time = _record("obj-null", call_id="null", object_created_at=None)
    other_owner = _record(
        "obj-other",
        call_id="other",
        user_id="other-user",
        object_created_at=cutoff + timedelta(seconds=5),
    )
    corpus = [before, at_cutoff, after, null_time, other_owner]

    rows, _ = await svc.list_gateway_call_records(
        cast(AsyncSession, _eval_session(corpus, deletion=None)), OWNER.user_id
    )
    assert {r.call_id for r in rows} == {"before", "at", "after", "null"}

    pending = _deletion(cutoff=cutoff, pending=True, account_deleted=False)
    rows_pend, _ = await svc.list_gateway_call_records(
        cast(AsyncSession, _eval_session(corpus, deletion=pending)), OWNER.user_id
    )
    assert [r.call_id for r in rows_pend] == ["after"]

    settled = _deletion(cutoff=cutoff, pending=False, account_deleted=False)
    rows_set, _ = await svc.list_gateway_call_records(
        cast(AsyncSession, _eval_session(corpus, deletion=settled)), OWNER.user_id
    )
    assert {r.call_id for r in rows_set} == {"after", "null"}

    tombstone = _deletion(cutoff=cutoff, pending=False, account_deleted=True)
    rows_tomb, _ = await svc.list_gateway_call_records(
        cast(AsyncSession, _eval_session(corpus, deletion=tombstone)), OWNER.user_id
    )
    assert rows_tomb == []

    other_del = _deletion(user_id="other-user", account_deleted=True)
    rows_other_del = _run_records_query(
        svc.build_records_query(OWNER.user_id, deletion=other_del), corpus
    )
    assert {r.call_id for r in rows_other_del} == {"before", "at", "after", "null"}


def test_record_cursor_round_trip_and_strict_validation() -> None:
    """Opaque cursor round-trips cleanly and rejects tampered or mismatched tokens."""
    token = svc.encode_record_cursor(T0, "users/u/sessions/s/1.json.gz", order="asc")
    assert "users/u/sessions" not in token
    parsed = svc.decode_record_cursor(token, expected_order="asc")
    assert parsed == (T0, "users/u/sessions/s/1.json.gz")

    with pytest.raises(svc.InvalidGatewayCallCursor):
        svc.decode_record_cursor(token, expected_order="desc")

    bad_payloads = [
        "not-valid-base64!!!",
        base64.urlsafe_b64encode(b"not-json").decode().rstrip("="),
        base64.urlsafe_b64encode(
            json.dumps({"v": 2, "o": "asc", "t": T0.isoformat(), "k": "a"}).encode()
        )
        .decode()
        .rstrip("="),
        base64.urlsafe_b64encode(
            json.dumps(
                {"v": 1, "o": "asc", "t": "2026-12-11T01:00:00", "k": "a"}
            ).encode()
        )
        .decode()
        .rstrip("="),
        base64.urlsafe_b64encode(
            json.dumps({"v": 1, "o": "asc", "t": T0.isoformat(), "k": ""}).encode()
        )
        .decode()
        .rstrip("="),
    ]
    for bad in bad_payloads:
        with pytest.raises(svc.InvalidGatewayCallCursor):
            svc.decode_record_cursor(bad, expected_order="asc")


@pytest.mark.anyio
async def test_records_route_returns_422_on_invalid_cursor() -> None:
    """Router translates InvalidGatewayCallCursor into HTTP 422 without hitting DB."""
    session = AsyncMock(spec=AsyncSession)
    with pytest.raises(HTTPException) as exc:
        await routes.get_gateway_call_records(
            principal=OWNER,
            session=cast(AsyncSession, session),
            settings=ApiSettings(),
            cursor="bad-cursor",
        )
    assert exc.value.status_code == 422
    session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_records_pagination_boundary_and_limit_cap() -> None:
    """Exact limit omits cursor; overflow emits cursor and caps at max_page_size."""
    r1 = _record("obj-1", call_id="c1", created_at=T0 + timedelta(seconds=1))
    r2 = _record("obj-2", call_id="c2", created_at=T0 + timedelta(seconds=2))
    r3 = _record("obj-3", call_id="c3", created_at=T0 + timedelta(seconds=2))

    # Exact boundary: 2 rows returned for limit=2 -> next_cursor is None
    session, captured = _fake_session_scalars([r1, r2])
    page = await routes.get_gateway_call_records(
        principal=OWNER,
        session=cast(AsyncSession, session),
        settings=ApiSettings(max_page_size=2),
        order="asc",
        limit=999,
    )
    assert [item.call_id for item in page.items] == ["c1", "c2"]
    assert page.limit == 2
    assert page.next_cursor is None
    query_stmt = next(
        stmt for stmt in captured if "gateway_call_records" in _compile(stmt)[0]
    )
    sql, params = _compile(query_stmt)
    assert "LIMIT %(param_1)s" in sql
    assert params["param_1"] == 3  # effective_limit + 1

    # Overflow boundary: 3 rows for limit=2 slices to 2 and emits cursor for r2.
    session2, _ = _fake_session_scalars([r1, r2, r3])
    page2 = await routes.get_gateway_call_records(
        principal=OWNER,
        session=cast(AsyncSession, session2),
        settings=ApiSettings(max_page_size=500),
        order="asc",
        limit=2,
    )
    assert [item.call_id for item in page2.items] == ["c1", "c2"]
    assert page2.next_cursor is not None
    assert svc.decode_record_cursor(page2.next_cursor, expected_order="asc") == (
        r2.created_at,
        r2.object_name,
    )


def test_build_records_query_filters_escaping_and_keyset_direction() -> None:
    """SQL builder binds filters, escapes LIKE wildcards, and flips keyset order."""
    cursor = (T0 + timedelta(seconds=5), "obj-5")
    naive_ts = datetime(2026, 12, 11, 0, 30, 0)
    stmt_asc = svc.build_records_query(
        OWNER.user_id,
        filters=svc.GatewayCallRecordFilters(
            se_key_prefix="aabbccddeeff",
            key_kind="se",
            session_id="sess-1",
            saved_key="anthro_main",
            model="claude_50%\\x",
            status="failure",
            started_after=naive_ts,
            created_after=naive_ts,
        ),
        after=cursor,
        order="asc",
        limit=25,
    )
    sql_asc, params_asc = _compile(stmt_asc)
    assert (
        "(gateway_call_records.created_at, gateway_call_records.object_name) >"
        in sql_asc
    )
    assert (
        "ORDER BY gateway_call_records.created_at ASC, "
        "gateway_call_records.object_name ASC" in sql_asc
    )
    assert "ESCAPE '\\\\'" in sql_asc
    assert "%claude\\_50\\%\\\\x%" in params_asc.values()
    assert naive_ts.replace(tzinfo=UTC) in params_asc.values()

    stmt_desc = svc.build_records_query(
        OWNER.user_id,
        after=cursor,
        order="desc",
        limit=10,
    )
    sql_desc, _ = _compile(stmt_desc)
    assert (
        "(gateway_call_records.created_at, gateway_call_records.object_name) <"
        in sql_desc
    )
    assert (
        "ORDER BY gateway_call_records.created_at DESC, "
        "gateway_call_records.object_name DESC" in sql_desc
    )


@pytest.mark.anyio
async def test_keyset_order_handles_slow_finishing_call_tail_protocol() -> None:
    """Production keyset paging orders by (created_at, object_name) across pages."""
    slow_call = _record(
        "obj-slow",
        call_id="slow",
        started_at=T0,
        created_at=T0 + timedelta(seconds=60),
    )
    fast_call = _record(
        "obj-fast",
        call_id="fast",
        started_at=T0 + timedelta(seconds=5),
        created_at=T0 + timedelta(seconds=6),
    )
    tie_a = _record("obj-a", call_id="tie-a", created_at=T0 + timedelta(seconds=60))
    tie_b = _record("obj-b", call_id="tie-b", created_at=T0 + timedelta(seconds=60))
    corpus = [slow_call, fast_call, tie_b, tie_a]

    session = _eval_session(corpus)
    page1, cur1 = await svc.list_gateway_call_records(
        cast(AsyncSession, session), OWNER.user_id, order="asc", limit=2
    )
    assert [r.call_id for r in page1] == ["fast", "tie-a"]
    assert cur1 is not None

    page2, cur2 = await svc.list_gateway_call_records(
        cast(AsyncSession, session), OWNER.user_id, order="asc", limit=2, cursor=cur1
    )
    assert [r.call_id for r in page2] == ["tie-b", "slow"]
    assert cur2 is None


def test_session_cursor_handles_null_prefix_session_and_job_buckets() -> None:
    """Session cursor round-trips NULL prefix/session/job/trial keys cleanly."""
    cases: list[tuple[str | None, str | None, str | None, str | None]] = [
        ("aabbccddeeff", "sess-1", None, None),
        ("aabbccddeeff", None, None, None),
        (None, None, "job-a", None),
        (None, None, "job-a", "trial-1"),
        (None, None, None, None),
        ("aabbccddeeff", "", None, None),
    ]
    snap = T0 + timedelta(seconds=30)
    for prefix, sess, job_id, trial_id in cases:
        token = svc.encode_session_cursor(
            T0, prefix, sess, job_id, trial_id, snapshot_at=snap
        )
        assert svc.decode_session_cursor(token) == (
            snap,
            T0,
            prefix,
            sess,
            job_id,
            trial_id,
        )

    bad_snap = svc.encode_session_cursor(
        T0 + timedelta(seconds=10), "aaa", "s1", snapshot_at=T0
    )
    with pytest.raises(svc.InvalidGatewayCallCursor):
        svc.decode_session_cursor(bad_snap)

    record_token = svc.encode_record_cursor(T0, "obj-1", order="desc")
    with pytest.raises(svc.InvalidGatewayCallCursor):
        svc.decode_session_cursor(record_token)
    session_token = svc.encode_session_cursor(T0, "aabbccddeeff", "sess-1")
    with pytest.raises(svc.InvalidGatewayCallCursor):
        svc.decode_record_cursor(session_token, expected_order="desc")

    stmt = svc.build_sessions_query(
        OWNER.user_id,
        se_key_prefix=None,
        key_kind="job",
        after=(snap, T0, None, None, "job-a", "trial-1"),
        limit=10,
    )
    sql, params = _compile(stmt)
    assert "gateway_call_records.created_at <=" in sql
    assert snap in params.values()
    assert "HAVING (" in sql
    assert "coalesce(gateway_call_records.se_key_prefix" in sql
    assert "coalesce(gateway_call_records.session" in sql
    assert "job-a" in params.values()
    assert "trial-1" in params.values()


def _eval_sessions_query(
    stmt: sa.Select[Any], rows: list[GatewayCallRecord]
) -> list[SimpleNamespace]:
    """Evaluate production `build_sessions_query` WHERE/GROUP BY/HAVING/ORDER/LIMIT."""
    filtered = [
        r for r in rows if all(_eval_expr(c, r) is True for c in stmt._where_criteria)
    ]
    buckets: dict[
        tuple[str | None, str | None, str | None, str | None], list[GatewayCallRecord]
    ] = {}
    for r in filtered:
        key = (
            r.se_key_prefix,
            r.session,
            r.job_id if r.session is None else None,
            r.trial_id if r.session is None else None,
        )
        buckets.setdefault(key, []).append(r)

    def _agg_sort_key(item: SimpleNamespace) -> tuple[Any, ...]:
        """Match production NULL-safe DESC group sort tuple."""
        keys = (item.se_key_prefix, item.session, item.job_id, item.trial_id)
        return (
            item.last_created_at,
            *(v for k in keys for v in (k is not None, k or "")),
        )

    having_bound: tuple[Any, ...] | None = None
    for clause in stmt._having_criteria:
        if isinstance(clause, elements.BinaryExpression) and isinstance(
            clause.right, elements.Tuple
        ):
            having_bound = tuple(
                c.value
                for c in clause.right.clauses
                if isinstance(c, elements.BindParameter)
            )

    grouped: list[SimpleNamespace] = []
    for (prefix, sess, job_id, trial_id), grp in buckets.items():
        item = SimpleNamespace(
            se_key_prefix=prefix,
            session=sess,
            job_id=job_id,
            trial_id=trial_id,
            call_count=len(grp),
            prompt_tokens=sum(
                r.prompt_tokens for r in grp if r.prompt_tokens is not None
            )
            if any(r.prompt_tokens is not None for r in grp)
            else None,
            completion_tokens=sum(
                r.completion_tokens for r in grp if r.completion_tokens is not None
            )
            if any(r.completion_tokens is not None for r in grp)
            else None,
            cache_read_tokens=None,
            cache_write_tokens=None,
            cost_usd=sum(
                (r.cost_usd for r in grp if r.cost_usd is not None), Decimal(0)
            )
            if any(r.cost_usd is not None for r in grp)
            else None,
            started_at=min(r.started_at for r in grp if r.started_at is not None),
            ended_at=max(r.ended_at for r in grp if r.ended_at is not None),
            last_created_at=max(r.created_at for r in grp),
        )
        if having_bound is None or _agg_sort_key(item) < having_bound:
            grouped.append(item)

    grouped.sort(key=_agg_sort_key, reverse=True)
    limit = stmt._limit_clause
    if isinstance(limit, elements.BindParameter) and isinstance(limit.value, int):
        grouped = grouped[: limit.value]
    return grouped


@pytest.mark.anyio
async def test_sessions_cursor_pins_snapshot_when_new_calls_arrive() -> None:
    """New calls arriving for an unreturned session between pages do not skip it."""
    sess_c = _record(
        "obj-c1",
        call_id="c1",
        session="sess-c",
        created_at=T0 + timedelta(seconds=5),
    )
    sess_b_old = _record(
        "obj-b1",
        call_id="b1",
        session="sess-b",
        created_at=T0 + timedelta(seconds=10),
    )
    sess_a = _record(
        "obj-a1",
        call_id="a1",
        session="sess-a",
        created_at=T0 + timedelta(seconds=20),
    )
    corpus = [sess_c, sess_b_old, sess_a]
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = None

    async def execute(stmt: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
        """Execute production build_sessions_query against live *corpus*."""
        result = MagicMock()
        if "gateway_call_records" in _compile(stmt)[0]:
            result.all.return_value = _eval_sessions_query(stmt, corpus)
        return result

    session.execute.side_effect = execute

    page1, cur1 = await svc.list_gateway_call_sessions(
        cast(AsyncSession, session), OWNER.user_id, limit=1
    )
    assert [i.session for i in page1] == ["sess-a"]
    assert cur1 is not None

    # A new call lands in unreturned sess-b AFTER page 1 was read.
    corpus.append(
        _record(
            "obj-b2",
            call_id="b2",
            session="sess-b",
            created_at=T0 + timedelta(seconds=30),
        )
    )
    page2, cur2 = await svc.list_gateway_call_sessions(
        cast(AsyncSession, session), OWNER.user_id, cursor=cur1, limit=1
    )
    assert [i.session for i in page2] == ["sess-b"]
    assert page2[0].last_created_at == sess_b_old.created_at
    assert cur2 is not None
    # Page 2's cursor preserves Page 1's snapshot_at, not Page 2's last_created_at.
    assert svc.decode_session_cursor(cur2)[0] == sess_a.created_at

    page3, cur3 = await svc.list_gateway_call_sessions(
        cast(AsyncSession, session), OWNER.user_id, cursor=cur2, limit=1
    )
    assert [i.session for i in page3] == ["sess-c"]
    assert cur3 is None


@pytest.mark.anyio
async def test_sessions_route_preserves_null_metric_sums() -> None:
    """Sessions route preserves NULL token/cost sums when all calls lack metrics."""
    null_row = SimpleNamespace(
        se_key_prefix="aaa",
        session="s1",
        call_count=2,
        prompt_tokens=None,
        completion_tokens=None,
        cache_read_tokens=None,
        cache_write_tokens=None,
        cost_usd=None,
        started_at=T0,
        ended_at=T0 + timedelta(seconds=1),
        last_created_at=T0 + timedelta(seconds=5),
    )
    filled_row = SimpleNamespace(
        se_key_prefix="bbb",
        session=None,
        call_count=1,
        prompt_tokens=10,
        completion_tokens=5,
        cache_read_tokens=0,
        cache_write_tokens=0,
        cost_usd=Decimal("0.02"),
        started_at=T0 + timedelta(seconds=2),
        ended_at=T0 + timedelta(seconds=3),
        last_created_at=T0 + timedelta(seconds=10),
    )
    session, _ = _fake_session_scalars([filled_row, null_row])
    page = await routes.get_gateway_call_sessions(
        principal=OWNER,
        session=cast(AsyncSession, session),
        settings=ApiSettings(),
    )
    assert len(page.items) == 2
    assert page.items[0].se_key_prefix == "bbb"
    assert page.items[0].session is None
    assert page.items[0].prompt_tokens == 10
    assert page.items[0].cost_usd == pytest.approx(0.02)
    assert page.items[1].se_key_prefix == "aaa"
    assert page.items[1].session == "s1"
    assert page.items[1].prompt_tokens is None
    assert page.items[1].cost_usd is None


@pytest.mark.anyio
async def test_live_subjects_gateway_calls_is_strictly_self_scoped() -> None:
    """LIVE_KINDS admits gateway_calls:<self> and drops <other>, even for admins."""
    assert LIVE_KINDS["gateway_calls"] == "self"
    session = AsyncMock(spec=AsyncSession)
    subjects = [
        f"gateway_calls:{OWNER.user_id}",
        f"gateway_calls:{ADMIN.user_id}",
        "gateway_calls:",
    ]
    owner_allowed = await readable_subjects(
        cast(AsyncSession, session), OWNER, subjects
    )
    assert owner_allowed == frozenset({f"gateway_calls:{OWNER.user_id}"})

    admin_allowed = await readable_subjects(
        cast(AsyncSession, session), ADMIN, subjects
    )
    assert admin_allowed == frozenset({f"gateway_calls:{ADMIN.user_id}"})


@pytest.mark.anyio
async def test_sessions_pagination_boundary_and_invalid_cursor() -> None:
    """Sessions route caps limit, emits overflow cursor, and 422s on bad cursor."""
    row1 = SimpleNamespace(
        se_key_prefix=None,
        session=None,
        job_id="job-a",
        trial_id="trial-1",
        call_count=2,
        prompt_tokens=10,
        completion_tokens=5,
        cache_read_tokens=None,
        cache_write_tokens=None,
        cost_usd=Decimal("0.01"),
        started_at=T0,
        ended_at=T0 + timedelta(seconds=2),
        last_created_at=T0 + timedelta(seconds=5),
    )
    row2 = SimpleNamespace(
        se_key_prefix=None,
        session=None,
        job_id="job-b",
        trial_id=None,
        call_count=1,
        prompt_tokens=None,
        completion_tokens=None,
        cache_read_tokens=None,
        cache_write_tokens=None,
        cost_usd=None,
        started_at=None,
        ended_at=None,
        last_created_at=T0 + timedelta(seconds=1),
    )
    session, _ = _fake_session_scalars([row1, row2])
    page = await routes.get_gateway_call_sessions(
        principal=OWNER,
        session=cast(AsyncSession, session),
        settings=ApiSettings(max_page_size=1),
        limit=50,
    )
    assert page.limit == 1
    assert len(page.items) == 1
    assert page.items[0].job_id == "job-a"
    assert page.items[0].trial_id == "trial-1"
    assert page.next_cursor is not None
    assert svc.decode_session_cursor(page.next_cursor) == (
        row1.last_created_at,
        row1.last_created_at,
        None,
        None,
        "job-a",
        "trial-1",
    )

    bad_session = AsyncMock(spec=AsyncSession)
    with pytest.raises(HTTPException) as exc:
        await routes.get_gateway_call_sessions(
            principal=OWNER,
            session=cast(AsyncSession, bad_session),
            settings=ApiSettings(),
            cursor="not-valid-cursor",
        )
    assert exc.value.status_code == 422
    bad_session.execute.assert_not_awaited()


@pytest.mark.parametrize(
    "path",
    ["/settings/gateway-calls/records", "/settings/gateway-calls/sessions"],
)
def test_routes_mounted_and_protected_by_private_cache_boundary(path: str) -> None:
    """Gateway-calls routes are mounted and receive private, no-store headers."""
    paths: set[str] = set()
    for route in fastapi_app.routes:
        direct = getattr(route, "path", None)
        if isinstance(direct, str):
            paths.add(direct)
        original = getattr(route, "original_router", None)
        if original is not None:
            for sub in getattr(original, "routes", ()):
                sub_path = getattr(sub, "path", None)
                if isinstance(sub_path, str):
                    paths.add(sub_path)
    assert path in paths

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [],
            "query_string": b"",
            "server": ("test", 80),
            "scheme": "http",
        }
    )
    response = _apply_private_cache_boundary(request, Response())
    assert response.headers["cache-control"] == "private, no-store"
    assert "X-Dev-User" in response.headers["vary"]


def test_record_schema_never_exposes_object_name() -> None:
    """GatewayCallRecordRead serializes call_id and metrics without GCS object_name."""
    data = GatewayCallRecordRead.model_validate(_record()).model_dump()
    assert "object_name" not in data
    assert "user_id" not in data
    assert data["call_id"] == "call-1"
    assert data["cost_usd"] == pytest.approx(0.0125)


def test_migration_sql_emits_concurrent_index_and_statement_triggers() -> None:
    """Offline Alembic SQL includes CONCURRENTLY index and statement triggers."""
    index_names = {
        idx.name for idx in cast(sa.Table, GatewayCallRecord.__table__).indexes
    }
    assert "ix_gateway_call_records_user_created_object" in index_names

    buf = io.StringIO()
    config = Config(
        str(API_ROOT / "alembic.ini"),
        cmd_opts=argparse.Namespace(x=["url=postgresql+psycopg://unused/unused"]),
    )
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    config.output_buffer = buf
    command.upgrade(config, "d3e0b6d02a41:e4c81b9a2f07", sql=True)
    sql = buf.getvalue()

    assert (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
        "ix_gateway_call_records_user_created_object" in sql
    )
    assert "(user_id, created_at, object_name)" in sql
    assert "AFTER INSERT ON gateway_call_records" in sql
    assert "REFERENCING NEW TABLE AS inserted" in sql
    assert "AFTER UPDATE ON gateway_call_records" in sql
    assert "REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows" in sql
    assert "AFTER DELETE ON gateway_call_records" in sql
    assert "REFERENCING OLD TABLE AS deleted" in sql
    assert "FOR EACH STATEMENT" in sql
    assert "pg_notify('ge_live_changes', 'gateway_calls:' ||" in sql

    down_buf = io.StringIO()
    config.output_buffer = down_buf
    command.downgrade(config, "e4c81b9a2f07:d3e0b6d02a41", sql=True)
    down_sql = down_buf.getvalue()
    assert "DROP TRIGGER IF EXISTS live_change_gateway_call_records_delete" in down_sql
    assert "DROP TRIGGER IF EXISTS live_change_gateway_call_records_update" in down_sql
    assert "DROP TRIGGER IF EXISTS live_change_gateway_call_records_insert" in down_sql
    assert (
        "DROP FUNCTION IF EXISTS live_change_gateway_call_records_delete()" in down_sql
    )
    assert (
        "DROP FUNCTION IF EXISTS live_change_gateway_call_records_update()" in down_sql
    )
    assert (
        "DROP FUNCTION IF EXISTS live_change_gateway_call_records_insert()" in down_sql
    )
    assert (
        "DROP INDEX IF EXISTS ix_gateway_call_records_user_created_object" in down_sql
    )
    assert "CONCURRENTLY" not in down_sql


@pytest.mark.anyio
async def test_sessions_query_timeout_returns_503_with_retry_after() -> None:
    """Statement timeout (SQLSTATE 57014) inside savepoint maps to HTTP 503."""

    class _FakePgError(Exception):
        """Minimal DBAPI error carrying a PostgreSQL sqlstate code."""

        def __init__(self, sqlstate: str) -> None:
            """Store *sqlstate* to emulate asyncpg/psycopg translated errors."""
            super().__init__(f"sqlstate={sqlstate}")
            self.sqlstate = sqlstate

    # 1. Normal call runs inside begin_nested(), sets statement_timeout, restores it.
    session, captured = _fake_session_scalars([])
    session.scalar.return_value = "30s"
    await routes.get_gateway_call_sessions(
        principal=OWNER, session=cast(AsyncSession, session), settings=ApiSettings()
    )
    session.begin_nested.assert_called_once()
    compiled_sql = [_compile(stmt)[0] for stmt in captured]
    assert any("set_config" in sql for sql in compiled_sql)
    set_calls = [
        _compile(stmt)[1] for stmt in captured if "set_config" in _compile(stmt)[0]
    ]
    assert len(set_calls) == 2
    assert any(
        v == f"{svc.GATEWAY_CALL_READ_TIMEOUT_MS}ms" for v in set_calls[0].values()
    )
    assert any(v == "30s" for v in set_calls[1].values())

    # 2. SQLSTATE 57014 maps to HTTP 503 with Retry-After and narrowing hint.
    timeout_session = AsyncMock(spec=AsyncSession)
    timeout_session.get.return_value = None
    timeout_session.scalar.return_value = "30s"

    async def fail_on_select(stmt: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
        """Raise SQLSTATE 57014 on the gateway_call_records aggregation SELECT."""
        if "gateway_call_records" in _compile(stmt)[0]:
            raise DBAPIError("SELECT ...", {}, _FakePgError("57014"))
        return MagicMock()

    timeout_session.execute.side_effect = fail_on_select
    with pytest.raises(HTTPException) as exc_info:
        await routes.get_gateway_call_sessions(
            principal=OWNER,
            session=cast(AsyncSession, timeout_session),
            settings=ApiSettings(),
        )
    assert exc_info.value.status_code == 503
    assert exc_info.value.headers == {"Retry-After": "5"}
    assert "se_key_prefix" in str(exc_info.value.detail)
    assert "key_kind" in str(exc_info.value.detail)

    # 3. Other SQLSTATE errors propagate untouched.
    other_session = AsyncMock(spec=AsyncSession)
    other_session.get.return_value = None
    other_session.scalar.return_value = "30s"

    async def fail_other(stmt: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
        """Raise non-timeout SQLSTATE 40001 on the aggregation SELECT."""
        if "gateway_call_records" in _compile(stmt)[0]:
            raise DBAPIError("SELECT ...", {}, _FakePgError("40001"))
        return MagicMock()

    other_session.execute.side_effect = fail_other
    with pytest.raises(DBAPIError):
        await routes.get_gateway_call_sessions(
            principal=OWNER,
            session=cast(AsyncSession, other_session),
            settings=ApiSettings(),
        )


@pytest.mark.anyio
async def test_gateway_call_read_admission_bounds_records_and_sessions_before_db() -> (
    None
):
    """Shared admission bounds per-user and global `/records` + `/sessions` reads."""
    app = FastAPI()
    app.include_router(routes.router)
    # Pool capacity 6 -> global_limit = capacity // 2 = 3; per-user cap = 2.
    settings = ApiSettings(database_pool_size=4, database_max_overflow=2)
    entered: dict[str, asyncio.Event] = {}
    release: dict[str, asyncio.Event] = {}
    session_checkouts: list[str] = []
    fail_keys: set[str] = set()

    def current_user(request: Request) -> Principal:
        """Read test caller identity from X-Test-User header."""
        return Principal(user_id=request.headers["x-test-user"], role=Role.CONTRIBUTOR)

    async def fake_db_session(request: Request) -> AsyncIterator[AsyncSession]:
        """Track DB checkouts and pause on per-request slot key during execution."""
        key = request.headers["x-slot-key"]
        session_checkouts.append(key)
        session = AsyncMock(spec=AsyncSession)
        session.get.return_value = None
        session.scalar.return_value = "0"

        async def execute(stmt: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
            """Pause on the gateway_call_records query until released."""
            if "gateway_call_records" in _compile(stmt)[0]:
                if key in entered:
                    entered[key].set()
                if key in release:
                    await release[key].wait()
                if key in fail_keys:
                    raise RuntimeError("simulated query failure")
            res = MagicMock()
            res.scalars.return_value.all.return_value = []
            res.all.return_value = []
            return res

        session.execute.side_effect = execute
        yield cast(AsyncSession, session)

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_api_config] = lambda: settings
    app.dependency_overrides[get_session] = fake_db_session

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # User u1 runs /sessions AND /records concurrently (2 per-user slots).
        entered["u1-s"], release["u1-s"] = asyncio.Event(), asyncio.Event()
        entered["u1-r"], release["u1-r"] = asyncio.Event(), asyncio.Event()
        req1 = asyncio.create_task(
            client.get(
                "/settings/gateway-calls/sessions",
                headers={"x-test-user": "u1", "x-slot-key": "u1-s"},
            )
        )
        req2 = asyncio.create_task(
            client.get(
                "/settings/gateway-calls/records",
                headers={"x-test-user": "u1", "x-slot-key": "u1-r"},
            )
        )
        await entered["u1-s"].wait()
        await entered["u1-r"].wait()

        # 3rd concurrent request for u1 on /records is rejected with 429 BEFORE DB.
        dup_rec = await asyncio.wait_for(
            client.get(
                "/settings/gateway-calls/records",
                headers={"x-test-user": "u1", "x-slot-key": "u1-dup"},
            ),
            timeout=1.0,
        )
        assert dup_rec.status_code == 429
        assert dup_rec.headers["retry-after"] == "5"
        assert "u1-dup" not in session_checkouts

        # Distinct user u2 takes the 3rd global slot; u3 on /records gets 429 before DB.
        entered["u2-r"], release["u2-r"] = asyncio.Event(), asyncio.Event()
        req3 = asyncio.create_task(
            client.get(
                "/settings/gateway-calls/records",
                headers={"x-test-user": "u2", "x-slot-key": "u2-r"},
            )
        )
        await entered["u2-r"].wait()
        u3_resp = await asyncio.wait_for(
            client.get(
                "/settings/gateway-calls/records",
                headers={"x-test-user": "u3", "x-slot-key": "u3-r"},
            ),
            timeout=1.0,
        )
        assert u3_resp.status_code == 429
        assert u3_resp.headers["retry-after"] == "5"
        assert "u3-r" not in session_checkouts

        # Release u1 (200) and u2 (500); all slots must be released in finally.
        fail_keys.add("u2-r")
        release["u1-s"].set()
        release["u1-r"].set()
        release["u2-r"].set()
        r1, r2, r3 = await asyncio.gather(req1, req2, req3)
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r3.status_code == 500

        entered.clear()
        release.clear()
        fail_keys.clear()
        after_rec = await client.get(
            "/settings/gateway-calls/records",
            headers={"x-test-user": "u1", "x-slot-key": "u1-after"},
        )
        after_sess = await client.get(
            "/settings/gateway-calls/sessions",
            headers={"x-test-user": "u2", "x-slot-key": "u2-after"},
        )
        assert after_rec.status_code == 200
        assert after_sess.status_code == 200


@pytest.mark.anyio
async def test_record_cursor_rejects_filter_mismatch_and_normalizes_utc() -> None:
    """`/records` cursors bind normalized filter params and reject mismatches (422)."""
    tz_plus1 = timezone(timedelta(hours=1))
    f_plus1 = svc.GatewayCallRecordFilters(
        se_key_prefix="pref-a",
        key_kind="se",
        session_id="sess-1",
        saved_key="anthro",
        model="claude",
        status="success",
        started_after=datetime(2026, 12, 11, 2, 0, 0, tzinfo=tz_plus1),
        created_after=datetime(2026, 12, 11, 2, 5, 0, tzinfo=tz_plus1),
    )
    f_utc = svc.GatewayCallRecordFilters(
        se_key_prefix="pref-a",
        key_kind="se",
        session_id="sess-1",
        saved_key="anthro",
        model="claude",
        status="success",
        started_after=datetime(2026, 12, 11, 1, 0, 0, tzinfo=UTC),
        created_after=datetime(2026, 12, 11, 1, 5, 0, tzinfo=UTC),
    )
    rows = [
        _record("obj-1", call_id="c1", created_at=T0 + timedelta(seconds=10)),
        _record("obj-2", call_id="c2", created_at=T0 + timedelta(seconds=20)),
    ]
    session, _ = _fake_session_scalars(rows)
    page1 = await routes.get_gateway_call_records(
        principal=OWNER,
        session=cast(AsyncSession, session),
        settings=ApiSettings(),
        se_key_prefix=f_plus1.se_key_prefix,
        key_kind=f_plus1.key_kind,
        session_id=f_plus1.session_id,
        saved_key=f_plus1.saved_key,
        model=f_plus1.model,
        status=f_plus1.status,
        started_after=f_plus1.started_after,
        created_after=f_plus1.created_after,
        order="desc",
        limit=1,
    )
    assert page1.next_cursor is not None

    # Equivalent UTC timestamp representation succeeds.
    assert svc.decode_record_cursor(
        page1.next_cursor, expected_order="desc", filters=f_utc
    ) == (rows[0].created_at, rows[0].object_name)

    # Changing any filter field rejects the cursor with HTTP 422.
    mismatched_kwargs: list[dict[str, Any]] = [
        {"status": "failure"},
        {"model": "gpt"},
        {"se_key_prefix": "pref-b"},
        {"key_kind": "job"},
        {"session_id": "sess-2"},
        {"saved_key": "openai"},
        {"started_after": T0 + timedelta(hours=2)},
        {"created_after": T0 + timedelta(hours=2)},
    ]
    base_kwargs: dict[str, Any] = {
        "se_key_prefix": f_utc.se_key_prefix,
        "key_kind": f_utc.key_kind,
        "session_id": f_utc.session_id,
        "saved_key": f_utc.saved_key,
        "model": f_utc.model,
        "status": f_utc.status,
        "started_after": f_utc.started_after,
        "created_after": f_utc.created_after,
    }
    for override in mismatched_kwargs:
        s_bad, _ = _fake_session_scalars([])
        with pytest.raises(HTTPException) as exc_info:
            await routes.get_gateway_call_records(
                principal=OWNER,
                session=cast(AsyncSession, s_bad),
                settings=ApiSettings(),
                cursor=page1.next_cursor,
                order="desc",
                limit=1,
                **{**base_kwargs, **override},
            )
        assert exc_info.value.status_code == 422


@pytest.mark.anyio
async def test_session_cursor_rejects_filter_mismatch() -> None:
    """`/sessions` cursors bind `se_key_prefix`/`key_kind` and reject mismatches."""
    raw_rows = [
        SimpleNamespace(
            se_key_prefix="pref-a",
            session="s1",
            job_id=None,
            trial_id=None,
            call_count=1,
            prompt_tokens=10,
            completion_tokens=5,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_usd=Decimal("0.01"),
            started_at=T0,
            ended_at=T0 + timedelta(seconds=1),
            last_created_at=T0 + timedelta(seconds=2),
        ),
        SimpleNamespace(
            se_key_prefix="pref-a",
            session="s2",
            job_id=None,
            trial_id=None,
            call_count=1,
            prompt_tokens=10,
            completion_tokens=5,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_usd=Decimal("0.01"),
            started_at=T0,
            ended_at=T0 + timedelta(seconds=1),
            last_created_at=T0 + timedelta(seconds=1),
        ),
    ]
    session, _ = _fake_session_scalars(raw_rows)
    page1 = await routes.get_gateway_call_sessions(
        principal=OWNER,
        session=cast(AsyncSession, session),
        settings=ApiSettings(),
        se_key_prefix="pref-a",
        key_kind="se",
        limit=1,
    )
    assert page1.next_cursor is not None

    for bad_prefix, bad_kind in (
        ("pref-b", "se"),
        ("pref-a", "job"),
        (None, "se"),
        ("pref-a", None),
    ):
        s_bad, _ = _fake_session_scalars([])
        with pytest.raises(HTTPException) as exc_info:
            await routes.get_gateway_call_sessions(
                principal=OWNER,
                session=cast(AsyncSession, s_bad),
                settings=ApiSettings(),
                se_key_prefix=bad_prefix,
                key_kind=cast(Any, bad_kind),
                cursor=page1.next_cursor,
                limit=1,
            )
        assert exc_info.value.status_code == 422


@pytest.mark.anyio
async def test_records_query_timeout_returns_503_with_retry_after() -> None:
    """`/records` runs inside savepoint `statement_timeout` and maps 57014 to 503."""

    class _FakePgError(Exception):
        """Minimal DBAPI error carrying a PostgreSQL sqlstate code."""

        def __init__(self, sqlstate: str) -> None:
            """Store *sqlstate* to emulate asyncpg/psycopg translated errors."""
            super().__init__(f"sqlstate={sqlstate}")
            self.sqlstate = sqlstate

    session, captured = _fake_session_scalars([])
    session.scalar.return_value = "30s"
    await routes.get_gateway_call_records(
        principal=OWNER, session=cast(AsyncSession, session), settings=ApiSettings()
    )
    session.begin_nested.assert_called_once()
    set_calls = [
        _compile(stmt)[1] for stmt in captured if "set_config" in _compile(stmt)[0]
    ]
    assert len(set_calls) == 2
    assert any(
        v == f"{svc.GATEWAY_CALL_READ_TIMEOUT_MS}ms" for v in set_calls[0].values()
    )
    assert any(v == "30s" for v in set_calls[1].values())

    timeout_session = AsyncMock(spec=AsyncSession)
    timeout_session.get.return_value = None
    timeout_session.scalar.return_value = "30s"

    async def fail_on_select(stmt: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
        """Raise SQLSTATE 57014 on the gateway_call_records SELECT."""
        if "gateway_call_records" in _compile(stmt)[0]:
            raise DBAPIError("SELECT ...", {}, _FakePgError("57014"))
        return MagicMock()

    timeout_session.execute.side_effect = fail_on_select
    with pytest.raises(HTTPException) as exc_info:
        await routes.get_gateway_call_records(
            principal=OWNER,
            session=cast(AsyncSession, timeout_session),
            settings=ApiSettings(),
        )
    assert exc_info.value.status_code == 503
    assert exc_info.value.headers == {"Retry-After": "5"}
    assert "created_after" in str(exc_info.value.detail)


@pytest.mark.anyio
async def test_records_run_summary_id_filter_orders_pages_and_deletion() -> None:
    """`run_summary_id` selects matching owner/key rows with cutoff and order."""
    run_a = "a" * 64
    run_nosess = "b" * 64
    run_quote = "run'\\;é"
    cutoff = T0 + timedelta(seconds=10)
    corpus = [
        _record(
            "obj-a2",
            call_id="a-2",
            se_key_prefix="pref-1",
            session="sess-a",
            run_summary_id=run_a,
            object_created_at=cutoff + timedelta(seconds=2),
            created_at=T0 + timedelta(seconds=2),
        ),
        _record(
            "obj-a1",
            call_id="a-1",
            se_key_prefix="pref-1",
            session="sess-a",
            run_summary_id=run_a,
            object_created_at=cutoff - timedelta(seconds=1),
            created_at=T0 + timedelta(seconds=1),
        ),
        _record(
            "obj-a3",
            call_id="a-3",
            se_key_prefix="pref-1",
            session="sess-a",
            run_summary_id=run_a,
            object_created_at=None,
            created_at=T0 + timedelta(seconds=3),
        ),
        _record(
            "obj-nosess",
            call_id="nosess-1",
            se_key_prefix="pref-1",
            session=None,
            run_summary_id=run_nosess,
            created_at=T0 + timedelta(seconds=4),
        ),
        _record(
            "obj-null-summary",
            call_id="null-1",
            se_key_prefix="pref-1",
            session="sess-a",
            run_summary_id=None,
            created_at=T0 + timedelta(seconds=5),
        ),
        _record(
            "obj-other-prefix",
            call_id="other-pref",
            se_key_prefix="pref-2",
            session="sess-a",
            run_summary_id=run_a,
            created_at=T0 + timedelta(seconds=6),
        ),
        _record(
            "obj-other-owner",
            call_id="other-owner",
            user_id="someone-else",
            se_key_prefix="pref-1",
            session="sess-a",
            run_summary_id=run_a,
            created_at=T0 + timedelta(seconds=7),
        ),
        _record(
            "obj-quote",
            call_id="quote-1",
            se_key_prefix="pref-1",
            session=None,
            run_summary_id=run_quote,
            created_at=T0 + timedelta(seconds=8),
        ),
    ]

    # Chronological paging across a multi-call session run
    page1 = await routes.get_gateway_call_records(
        principal=OWNER,
        session=cast(AsyncSession, _eval_session(corpus)),
        settings=ApiSettings(),
        se_key_prefix="pref-1",
        run_summary_id=run_a,
        order="asc",
        limit=2,
    )
    assert [item.call_id for item in page1.items] == ["a-1", "a-2"]
    assert page1.next_cursor is not None
    assert "object_name" not in page1.items[0].model_dump()
    assert "run_summary_id" not in page1.items[0].model_dump()

    page2 = await routes.get_gateway_call_records(
        principal=OWNER,
        session=cast(AsyncSession, _eval_session(corpus)),
        settings=ApiSettings(),
        se_key_prefix="pref-1",
        run_summary_id=run_a,
        order="asc",
        cursor=page1.next_cursor,
        limit=2,
    )
    assert [item.call_id for item in page2.items] == ["a-3"]
    assert page2.next_cursor is None

    # Cursor minted for run_a is rejected on another run or without run_summary_id
    for bad_run in (run_nosess, None):
        with pytest.raises(HTTPException) as exc_info:
            await routes.get_gateway_call_records(
                principal=OWNER,
                session=cast(AsyncSession, _eval_session(corpus)),
                settings=ApiSettings(),
                se_key_prefix="pref-1",
                run_summary_id=bad_run,
                order="asc",
                cursor=page1.next_cursor,
                limit=2,
            )
        assert exc_info.value.status_code == 422

    # Single-call no-session run and empty/missing run
    nosess_page = await routes.get_gateway_call_records(
        principal=OWNER,
        session=cast(AsyncSession, _eval_session(corpus)),
        settings=ApiSettings(),
        se_key_prefix="pref-1",
        run_summary_id=run_nosess,
        order="asc",
    )
    assert [item.call_id for item in nosess_page.items] == ["nosess-1"]
    assert nosess_page.items[0].session is None
    assert nosess_page.next_cursor is None

    empty_page = await routes.get_gateway_call_records(
        principal=OWNER,
        session=cast(AsyncSession, _eval_session(corpus)),
        settings=ApiSettings(),
        se_key_prefix="pref-1",
        run_summary_id="c" * 64,
        order="asc",
    )
    assert empty_page.items == []
    assert empty_page.next_cursor is None

    # Special characters are bound as parameters and matched literally
    quote_page = await routes.get_gateway_call_records(
        principal=OWNER,
        session=cast(AsyncSession, _eval_session(corpus)),
        settings=ApiSettings(),
        se_key_prefix="pref-1",
        run_summary_id=run_quote,
        order="asc",
    )
    assert [item.call_id for item in quote_page.items] == ["quote-1"]

    # Pending, settled, and tombstone deletions apply alongside run_summary_id
    pending = _deletion(cutoff=cutoff, pending=True, account_deleted=False)
    pend_page = await routes.get_gateway_call_records(
        principal=OWNER,
        session=cast(AsyncSession, _eval_session(corpus, deletion=pending)),
        settings=ApiSettings(),
        se_key_prefix="pref-1",
        run_summary_id=run_a,
        order="asc",
    )
    assert [item.call_id for item in pend_page.items] == ["a-2"]

    settled = _deletion(cutoff=cutoff, pending=False, account_deleted=False)
    set_page = await routes.get_gateway_call_records(
        principal=OWNER,
        session=cast(AsyncSession, _eval_session(corpus, deletion=settled)),
        settings=ApiSettings(),
        se_key_prefix="pref-1",
        run_summary_id=run_a,
        order="asc",
    )
    assert [item.call_id for item in set_page.items] == ["a-2", "a-3"]

    tombstone = _deletion(cutoff=cutoff, pending=False, account_deleted=True)
    tomb_page = await routes.get_gateway_call_records(
        principal=OWNER,
        session=cast(AsyncSession, _eval_session(corpus, deletion=tombstone)),
        settings=ApiSettings(),
        se_key_prefix="pref-1",
        run_summary_id=run_a,
        order="asc",
    )
    assert tomb_page.items == []


def test_record_filter_fingerprint_keeps_legacy_hash_when_unfiltered() -> None:
    """Omitting `run_summary_id` keeps the legacy 8-key cursor fingerprint."""
    legacy = svc._filter_fingerprint(
        {
            "se_key_prefix": None,
            "key_kind": None,
            "session_id": None,
            "saved_key": None,
            "model": None,
            "status": None,
            "started_after": None,
            "created_after": None,
        }
    )
    assert svc._record_filter_fingerprint(svc.GatewayCallRecordFilters()) == legacy
    assert (
        svc._record_filter_fingerprint(svc.GatewayCallRecordFilters(run_summary_id=""))
        != legacy
    )
    assert (
        svc._record_filter_fingerprint(
            svc.GatewayCallRecordFilters(run_summary_id="a" * 64)
        )
        != legacy
    )
