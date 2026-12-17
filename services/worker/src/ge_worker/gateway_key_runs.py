"""Maintain owner/key run totals from the call index's actual row changes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import GatewayCallRecord, GatewayKeyRun

METRICS = (
    "prompt_tokens",
    "completion_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_usd",
)
COUNTERS = ("call_count", *METRICS, *(f"{name}_known" for name in METRICS))
KEYS = ("user_id", "se_key_prefix", "run_id")
# The call columns apply_call_changes reads; a writer returns these and no others.
COUNTED_COLUMNS = tuple(
    GatewayCallRecord.__table__.c[name]
    for name in (
        "user_id",
        "se_key_prefix",
        "run_summary_id",
        "session",
        *METRICS,
        "started_at",
        "ended_at",
    )
)
# 2026-12-15 scratch run: removing 3,964 runs in one statement failed on asyncpg's
# 32,767-parameter limit (17 a run); every run is still written, 500 at a time.
WRITE_BATCH = 500

Call = Mapping[str, Any]
RunKey = tuple[str, str, str]


def run_summary_id(row: Call) -> str | None:
    """Scope a stored session (or one unnamed call) to its SE owner and key."""
    if (
        row.get("key_kind") != "se"
        or not row.get("user_id")
        or not row.get("se_key_prefix")
    ):
        return None
    session = row.get("session")
    marker = ("session", session) if session else ("call", row["object_name"])
    encoded = json.dumps(
        [str(row["user_id"]), row["se_key_prefix"], *marker],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def _run_key(row: Call) -> RunKey | None:
    """Only a marked index row has a contribution to remove or add."""
    if row.get("run_summary_id") is None:
        return None
    return (str(row["user_id"]), row["se_key_prefix"], row["run_summary_id"])


def _empty_delta(key: RunKey, row: Call) -> dict[str, Any]:
    """Start a group delta, with known counts independent of usage totals."""
    return {
        **dict(zip(KEYS, key, strict=True)),
        "has_session": bool(row["session"]),
        **dict.fromkeys(COUNTERS, 0),
        "cost_usd": Decimal(0),
        "started_at": None,
        "ended_at": None,
    }


def _add_delta(delta: dict[str, Any], row: Call, sign: int) -> None:
    """Add or subtract one counted row and remember newly added extrema."""
    delta["call_count"] += sign
    for metric in METRICS:
        value = row[metric]
        if value is not None:
            delta[metric] += sign * value
            delta[f"{metric}_known"] += sign
    if sign > 0:
        for field, pick in (("started_at", min), ("ended_at", max)):
            value = row[field]
            if value is not None:
                delta[field] = (
                    value if delta[field] is None else pick(delta[field], value)
                )


def summary_rows(before: Sequence[Call], after: Sequence[Call]) -> list[dict[str, Any]]:
    """Group net changes in deterministic lock order."""
    deltas: dict[RunKey, dict[str, Any]] = {}
    for rows, sign in ((before, -1), (after, 1)):
        for row in rows:
            key = _run_key(row)
            if key is None:
                continue
            if key not in deltas:
                deltas[key] = _empty_delta(key, row)
            _add_delta(deltas[key], row, sign)
    return [deltas[k] for k in sorted(deltas)]


def summary_upsert(rows: list[dict[str, Any]]) -> Any:
    """Atomically add grouped counters and new timestamp extrema."""
    table = cast(sa.Table, GatewayKeyRun.__table__)
    stmt = insert(table).values(rows)
    return stmt.on_conflict_do_update(
        index_elements=KEYS,
        set_={
            **{name: table.c[name] + stmt.excluded[name] for name in COUNTERS},
            "started_at": sa.func.least(table.c.started_at, stmt.excluded.started_at),
            "ended_at": sa.func.greatest(table.c.ended_at, stmt.excluded.ended_at),
        },
    )


def _affected(keys: Sequence[RunKey]) -> Any:
    """The bounded key set, in the same scope as the summary primary key."""
    return sa.tuple_(
        GatewayKeyRun.user_id, GatewayKeyRun.se_key_prefix, GatewayKeyRun.run_id
    ).in_(keys)


def _refresh_extrema(keys: Sequence[RunKey]) -> Any:
    """Recompute dates after removal while the transaction owns summary locks."""
    calls = GatewayCallRecord.__table__
    runs = cast(sa.Table, GatewayKeyRun.__table__)
    scope = (calls.c.user_id, calls.c.se_key_prefix, calls.c.run_summary_id)
    current = (
        sa.select(
            *scope,
            sa.func.min(calls.c.started_at).label("started_at"),
            sa.func.max(calls.c.ended_at).label("ended_at"),
        )
        .where(sa.tuple_(*scope).in_(keys))
        .group_by(*scope)
        .subquery()
    )
    return (
        sa.update(runs)
        .where(
            runs.c.user_id == current.c.user_id,
            runs.c.se_key_prefix == current.c.se_key_prefix,
            runs.c.run_id == current.c.run_summary_id,
        )
        .values(started_at=current.c.started_at, ended_at=current.c.ended_at)
    )


async def apply_call_changes(
    session: AsyncSession, before: Sequence[Call], after: Sequence[Call]
) -> None:
    """Apply actual counted index mutations in the caller's transaction."""
    removed = {key for row in before if (key := _run_key(row)) is not None}
    rows = summary_rows(before, after)
    for offset in range(0, len(rows), WRITE_BATCH):
        batch = rows[offset : offset + WRITE_BATCH]
        await session.execute(summary_upsert(batch))
        affected = [
            (row["user_id"], row["se_key_prefix"], row["run_id"])
            for row in batch
            if (row["user_id"], row["se_key_prefix"], row["run_id"]) in removed
        ]
        if affected:
            await session.execute(_refresh_extrema(affected))
            await session.execute(
                sa.delete(GatewayKeyRun).where(
                    _affected(affected), GatewayKeyRun.call_count == 0
                )
            )
