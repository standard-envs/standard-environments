"""Owner-scoped reader and keyset pagination for indexed `gateway_call_records`."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.gateway_routes import GatewayCallDeletion, GatewayCallRecord
from ge_api.schemas import GatewayCallSessionRead

GatewayCallKeyKind = Literal["se", "job"]
GatewayCallStatus = Literal["success", "failure", "client_disconnected"]
GatewayCallOrder = Literal["asc", "desc"]
SessionCursor = tuple[
    datetime, datetime, str | None, str | None, str | None, str | None
]
_CURSOR_VERSION = 1
# PR #3857 (2026-12-11, Codex P2/OCR): bound /records and /sessions read scan time.
GATEWAY_CALL_READ_TIMEOUT_MS: Final = 5_000
_QUERY_CANCELED: Final = "57014"
_RECORDS_TIMEOUT_HINT: Final = (
    "narrow the request with created_after, session, se_key_prefix, or key_kind "
    "and retry."
)
_SESSIONS_TIMEOUT_HINT: Final = (
    "narrow the request with se_key_prefix or key_kind and retry."
)
_METRIC_SUMS = (
    "prompt_tokens",
    "completion_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_usd",
)


class InvalidGatewayCallCursor(ValueError):
    """Raised when a gateway-call pagination cursor is malformed or mismatched."""


class GatewayCallQueryTimedOut(RuntimeError):
    """Raised when a gateway-call read query hits its per-query statement timeout."""


@asynccontextmanager
async def _gateway_call_time_limit(
    session: AsyncSession,
    *,
    timeout_ms: int = GATEWAY_CALL_READ_TIMEOUT_MS,
    hint: str = _SESSIONS_TIMEOUT_HINT,
) -> AsyncIterator[None]:
    """Cap gateway-call reads with `statement_timeout` inside a savepoint."""
    setting = "statement_timeout"
    try:
        async with session.begin_nested():
            earlier = await session.scalar(sa.select(sa.func.current_setting(setting)))
            await session.execute(
                sa.select(sa.func.set_config(setting, f"{timeout_ms}ms", True))
            )
            yield
            if earlier is not None:
                await session.execute(
                    sa.select(sa.func.set_config(setting, earlier, True))
                )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _QUERY_CANCELED:
            raise
        raise GatewayCallQueryTimedOut(
            f"Gateway call query exceeded {timeout_ms / 1000:g}s; {hint}"
        ) from exc


@dataclass(frozen=True, slots=True)
class GatewayCallRecordFilters:
    """Optional owner-scoped filters for `GET /settings/gateway-calls/records`."""

    se_key_prefix: str | None = None
    key_kind: GatewayCallKeyKind | None = None
    session_id: str | None = None
    run_summary_id: str | None = None
    saved_key: str | None = None
    model: str | None = None
    status: GatewayCallStatus | None = None
    started_after: datetime | None = None
    created_after: datetime | None = None


_NO_FILTERS = GatewayCallRecordFilters()


def _utc(value: datetime) -> datetime:
    """Normalize *value* to UTC, treating a naive timestamp as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _encode_cursor(**payload: Any) -> str:
    """Serialize *payload* as compact unpadded urlsafe base64 JSON."""
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(
    token: str, expected_keys: set[str]
) -> tuple[dict[str, Any], datetime]:
    """Decode a versioned cursor, validate its exact keys, and return UTC timestamp."""
    if not token:
        raise InvalidGatewayCallCursor("empty cursor")
    try:
        raw = base64.b64decode(
            token + "=" * (-len(token) % 4), altchars=b"-_", validate=True
        )
        data = json.loads(raw.decode("utf-8"))
        ts = data.get("t") if isinstance(data, dict) else None
        if (
            not isinstance(data, dict)
            or data.get("v") != _CURSOR_VERSION
            or set(data) != expected_keys
            or not isinstance(ts, str)
        ):
            raise InvalidGatewayCallCursor("invalid gateway call cursor")
        parsed = datetime.fromisoformat(ts)
    except (ValueError, UnicodeDecodeError) as exc:
        raise InvalidGatewayCallCursor("invalid gateway call cursor") from exc
    if parsed.tzinfo is None:
        raise InvalidGatewayCallCursor("cursor timestamp must include a timezone")
    return data, parsed.astimezone(UTC)


def _filter_fingerprint(payload: dict[str, Any]) -> str:
    """Return a 16-hex-char SHA-256 fingerprint of normalized query filters."""
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _record_filter_fingerprint(filters: GatewayCallRecordFilters) -> str:
    """Return a deterministic fingerprint of normalized `/records` query filters."""
    payload: dict[str, Any] = {
        "se_key_prefix": filters.se_key_prefix,
        "key_kind": filters.key_kind,
        "session_id": filters.session_id,
        "saved_key": filters.saved_key,
        "model": filters.model,
        "status": filters.status,
        "started_after": (
            _utc(filters.started_after).isoformat()
            if filters.started_after is not None
            else None
        ),
        "created_after": (
            _utc(filters.created_after).isoformat()
            if filters.created_after is not None
            else None
        ),
    }
    if filters.run_summary_id is not None:
        payload["run_summary_id"] = filters.run_summary_id
    return _filter_fingerprint(payload)


def _session_filter_fingerprint(
    se_key_prefix: str | None, key_kind: GatewayCallKeyKind | None
) -> str:
    """Return a deterministic fingerprint of normalized `/sessions` query filters."""
    return _filter_fingerprint({"se_key_prefix": se_key_prefix, "key_kind": key_kind})


# Review (#3857), shown invalid: stateless base64 keyset cursors match
# `routers/runs.py:319` (`ApiSettings` has no cursor encryption key); every
# read enforces `user_id == principal.user_id`, so a cursor carries only the
# caller's own boundary and cannot cross owners or reach the private bucket.
def encode_record_cursor(
    created_at: datetime,
    object_name: str,
    *,
    order: GatewayCallOrder,
    filters: GatewayCallRecordFilters = _NO_FILTERS,
) -> str:
    """Encode a record page boundary `(created_at, object_name, order)` as a cursor;
    bound to a fingerprint of *filters* so mismatched replays are rejected."""
    t = _utc(created_at).isoformat()
    return _encode_cursor(
        v=_CURSOR_VERSION,
        o=order,
        t=t,
        k=object_name,
        f=_record_filter_fingerprint(filters),
    )


def decode_record_cursor(
    token: str,
    *,
    expected_order: GatewayCallOrder,
    filters: GatewayCallRecordFilters = _NO_FILTERS,
) -> tuple[datetime, str]:
    """Decode and validate a record cursor against *expected_order* and *filters*."""
    data, created_at = _decode_cursor(token, {"v", "o", "t", "k", "f"})
    key = data.get("k")
    expected_fp = _record_filter_fingerprint(filters)
    if (
        data.get("o") != expected_order
        or data.get("f") != expected_fp
        or not isinstance(key, str)
        or not key
    ):
        raise InvalidGatewayCallCursor("invalid or mismatched record cursor")
    return created_at, key


def encode_session_cursor(
    last_created_at: datetime,
    se_key_prefix: str | None,
    session_id: str | None,
    job_id: str | None = None,
    trial_id: str | None = None,
    *,
    snapshot_at: datetime | None = None,
    filter_se_key_prefix: str | None = None,
    filter_key_kind: GatewayCallKeyKind | None = None,
) -> str:
    """Encode a snapshot-pinned grouped-session boundary preserving NULL keys;
    bound to a fingerprint of the request filters so mismatched replays fail."""
    snap = _utc(snapshot_at or last_created_at).isoformat()
    t = _utc(last_created_at).isoformat()
    return _encode_cursor(
        v=_CURSOR_VERSION,
        a=snap,
        t=t,
        p=se_key_prefix,
        s=session_id,
        j=job_id,
        r=trial_id,
        f=_session_filter_fingerprint(filter_se_key_prefix, filter_key_kind),
    )


def decode_session_cursor(
    token: str,
    *,
    filter_se_key_prefix: str | None = None,
    filter_key_kind: GatewayCallKeyKind | None = None,
) -> SessionCursor:
    """Decode and validate a snapshot-pinned, filter-bound session cursor."""
    data, last_created_at = _decode_cursor(
        token, {"v", "a", "t", "p", "s", "j", "r", "f"}
    )
    if data.get("f") != _session_filter_fingerprint(
        filter_se_key_prefix, filter_key_kind
    ):
        raise InvalidGatewayCallCursor("invalid or mismatched session cursor")
    raw_snap = data["a"]
    if not isinstance(raw_snap, str):
        raise InvalidGatewayCallCursor("invalid session cursor snapshot")
    try:
        parsed_snap = datetime.fromisoformat(raw_snap)
    except ValueError as exc:
        raise InvalidGatewayCallCursor("invalid session cursor snapshot") from exc
    if parsed_snap.tzinfo is None:
        raise InvalidGatewayCallCursor("session snapshot must include a timezone")
    snapshot_at = parsed_snap.astimezone(UTC)
    if last_created_at > snapshot_at:
        raise InvalidGatewayCallCursor("session cursor exceeds snapshot bound")
    vals = (data["p"], data["s"], data["j"], data["r"])
    if any(v is not None and not isinstance(v, str) for v in vals):
        raise InvalidGatewayCallCursor("invalid session cursor key")
    return snapshot_at, last_created_at, vals[0], vals[1], vals[2], vals[3]


def _deletion_predicate(
    user_id: str, deletion: GatewayCallDeletion | None
) -> sa.ColumnElement[bool] | None:
    """Return a single-table cutoff filter for *deletion*, avoiding an anti-join."""
    if deletion is None or deletion.user_id != user_id:
        return None
    if deletion.account_deleted:
        return sa.false()
    cutoff = _utc(deletion.cutoff)
    if deletion.pending:
        return GatewayCallRecord.object_created_at > cutoff
    return sa.or_(
        GatewayCallRecord.object_created_at.is_(None),
        GatewayCallRecord.object_created_at > cutoff,
    )


def build_records_query(
    user_id: str,
    *,
    filters: GatewayCallRecordFilters = _NO_FILTERS,
    deletion: GatewayCallDeletion | None = None,
    after: tuple[datetime, str] | None = None,
    order: GatewayCallOrder = "desc",
    limit: int = 50,
) -> sa.Select[tuple[GatewayCallRecord]]:
    """Build the owner-scoped keyset query over `gateway_call_records`."""
    rec = GatewayCallRecord
    stmt = sa.select(rec).where(rec.user_id == user_id)
    if (cutoff_filter := _deletion_predicate(user_id, deletion)) is not None:
        stmt = stmt.where(cutoff_filter)
    for col, val in (
        (rec.se_key_prefix, filters.se_key_prefix),
        (rec.key_kind, filters.key_kind),
        (rec.session, filters.session_id),
        (rec.run_summary_id, filters.run_summary_id),
        (rec.saved_key, filters.saved_key),
        (rec.status, filters.status),
    ):
        if val is not None:
            stmt = stmt.where(col == val)
    if filters.model is not None:
        escaped = (
            filters.model.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        stmt = stmt.where(rec.model.ilike(f"%{escaped}%", escape="\\"))
    if filters.started_after is not None:
        stmt = stmt.where(rec.started_at >= _utc(filters.started_after))
    if filters.created_after is not None:
        stmt = stmt.where(rec.created_at >= _utc(filters.created_after))
    if after is not None:
        key = sa.tuple_(rec.created_at, rec.object_name)
        bound = sa.tuple_(sa.literal(_utc(after[0])), sa.literal(after[1]))
        stmt = stmt.where(key > bound if order == "asc" else key < bound)
    cols = (rec.created_at, rec.object_name)
    return stmt.order_by(
        *(c.asc() if order == "asc" else c.desc() for c in cols)
    ).limit(limit + 1)


async def list_gateway_call_records(
    session: AsyncSession,
    user_id: str,
    *,
    filters: GatewayCallRecordFilters = _NO_FILTERS,
    cursor: str | None = None,
    order: GatewayCallOrder = "desc",
    limit: int = 50,
    timeout_ms: int = GATEWAY_CALL_READ_TIMEOUT_MS,
) -> tuple[list[GatewayCallRecord], str | None]:
    """Return one owner-scoped page of call records and an opaque `next_cursor`."""
    after = (
        decode_record_cursor(cursor, expected_order=order, filters=filters)
        if cursor
        else None
    )
    deletion = await session.get(GatewayCallDeletion, user_id)
    if deletion is not None and deletion.account_deleted:
        return [], None
    stmt = build_records_query(
        user_id,
        filters=filters,
        deletion=deletion,
        after=after,
        order=order,
        limit=limit,
    )
    async with _gateway_call_time_limit(
        session, timeout_ms=timeout_ms, hint=_RECORDS_TIMEOUT_HINT
    ):
        rows = list((await session.execute(stmt)).scalars().all())
    if len(rows) > limit:
        page = rows[:limit]
        return page, encode_record_cursor(
            page[-1].created_at, page[-1].object_name, order=order, filters=filters
        )
    return rows, None


def build_sessions_query(
    user_id: str,
    *,
    deletion: GatewayCallDeletion | None = None,
    se_key_prefix: str | None = None,
    key_kind: GatewayCallKeyKind | None = None,
    after: SessionCursor | None = None,
    limit: int = 50,
) -> sa.Select[Any]:
    """Build the owner-scoped grouped session summary query over call records."""
    rec = GatewayCallRecord
    job_bucket = sa.case((rec.session.is_(None), rec.job_id), else_=None)
    trial_bucket = sa.case((rec.session.is_(None), rec.trial_id), else_=None)
    last_created = sa.func.max(rec.created_at)
    key_exprs = (rec.se_key_prefix, rec.session, job_bucket, trial_bucket)
    sort_cols = (
        last_created,
        *(c for e in key_exprs for c in (e.is_not(None), sa.func.coalesce(e, ""))),
    )
    stmt = (
        sa.select(
            rec.se_key_prefix,
            rec.session,
            job_bucket.label("job_id"),
            trial_bucket.label("trial_id"),
            sa.func.count().label("call_count"),
            *(sa.func.sum(getattr(rec, col)).label(col) for col in _METRIC_SUMS),
            sa.func.min(rec.started_at).label("started_at"),
            sa.func.max(rec.ended_at).label("ended_at"),
            last_created.label("last_created_at"),
        )
        .where(rec.user_id == user_id)
        .group_by(*key_exprs)
    )
    if (cutoff_filter := _deletion_predicate(user_id, deletion)) is not None:
        stmt = stmt.where(cutoff_filter)
    for col, val in ((rec.se_key_prefix, se_key_prefix), (rec.key_kind, key_kind)):
        if val is not None:
            stmt = stmt.where(col == val)
    if after is not None:
        snapshot_at, cur_time, *cur_keys = after
        stmt = stmt.where(rec.created_at <= _utc(snapshot_at))
        vals: list[Any] = [_utc(cur_time)]
        for k in cur_keys:
            vals.extend((k is not None, k or ""))
        stmt = stmt.having(
            sa.tuple_(*sort_cols) < sa.tuple_(*(sa.literal(v) for v in vals))
        )
    return stmt.order_by(*(col.desc() for col in sort_cols)).limit(limit + 1)


async def list_gateway_call_sessions(
    session: AsyncSession,
    user_id: str,
    *,
    se_key_prefix: str | None = None,
    key_kind: GatewayCallKeyKind | None = None,
    cursor: str | None = None,
    limit: int = 50,
    timeout_ms: int = GATEWAY_CALL_READ_TIMEOUT_MS,
) -> tuple[list[GatewayCallSessionRead], str | None]:
    """Return one owner-scoped page of grouped sessions and an opaque `next_cursor`."""
    after = (
        decode_session_cursor(
            cursor, filter_se_key_prefix=se_key_prefix, filter_key_kind=key_kind
        )
        if cursor
        else None
    )
    deletion = await session.get(GatewayCallDeletion, user_id)
    if deletion is not None and deletion.account_deleted:
        return [], None
    stmt = build_sessions_query(
        user_id,
        deletion=deletion,
        se_key_prefix=se_key_prefix,
        key_kind=key_kind,
        after=after,
        limit=limit,
    )
    async with _gateway_call_time_limit(
        session, timeout_ms=timeout_ms, hint=_SESSIONS_TIMEOUT_HINT
    ):
        raw_rows = list((await session.execute(stmt)).all())
    has_more = len(raw_rows) > limit
    items = [
        GatewayCallSessionRead.model_validate(r)
        for r in (raw_rows[:limit] if has_more else raw_rows)
    ]
    last = items[-1] if has_more and items else None
    snapshot_at = (
        after[0] if after is not None else (items[0].last_created_at if items else None)
    )
    next_cursor = (
        encode_session_cursor(
            last.last_created_at,
            last.se_key_prefix,
            last.session,
            last.job_id,
            last.trial_id,
            snapshot_at=snapshot_at,
            filter_se_key_prefix=se_key_prefix,
            filter_key_kind=key_kind,
        )
        if last
        else None
    )
    return items, next_cursor
