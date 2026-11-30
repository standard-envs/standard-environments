"""The one-shot backfill that fills call-record columns an older callback left empty."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from ge_api.db.tables import GatewayCallRecord, SeKeyAccess, User
from ge_api.db.tables.identity import ApiKey
from ge_core.models.user import Role
from ge_worker.batch_events import CallRecordNotice, _call_record_row
from ge_worker.call_record_backfill import (
    _callback_fields,
    backfill_call_records,
)

ROOT = Path(__file__).resolve().parents[3]
#: Real calls through LiteLLM 1.100.4, keys redacted (callback logbook Step 20).
EVENTS = ROOT / "packages/ge-core/tests/fixtures/gateway-call-events-2026-11-10.jsonl"
#: What the callback live from 2026-11-11 (d28a78dc0b) left out of object metadata.
LATER_FIELDS = (
    "se_key_prefix",
    "trace_id",
    "traceparent",
    "error_code",
    "first_token_at",
    "ended_at",
    "cache_read_tokens",
    "cache_write_tokens",
)
NAME = "users/live-check/sessions/unknown/20261111T022229.080884Z-dd5e9a43.json.gz"


@pytest.fixture
def sessions(isolated_engine: AsyncEngine) -> async_sessionmaker:
    """Sessions over the test's isolated database."""
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


def _record() -> dict[str, Any]:
    """The record the callback builds for a real streamed Responses call."""
    build_record = _callback_fields().__globals__["build_record"]
    events = (json.loads(line) for line in EVENTS.read_text().splitlines())
    kwargs = next(e for e in events if e["probe"] == "openai-responses-stream")
    return build_record(copy.deepcopy(kwargs["kwargs"]))


def _old_row(record: dict[str, Any]) -> dict[str, Any]:
    """The index row the 2026-11-11 callback's metadata gave this record."""
    fields = {
        k: v for k, v in _callback_fields()(record).items() if k not in LATER_FIELDS
    }
    return _call_record_row(CallRecordNotice(NAME, tuple(sorted(fields.items())), 812))


async def _seed(sessions, row: dict[str, Any]) -> None:  # noqa: ANN001
    """Index *row* and give its user an SE key that has not been confirmed."""
    async with sessions() as session:
        session.add(User(user_id="live-check", role=Role.CONTRIBUTOR))
        await session.flush()
        session.add(
            ApiKey(prefix="fdf8c44318fa", user_id="live-check", salt="s", key_hash="h")
        )
        await session.flush()
        session.add(
            SeKeyAccess(
                prefix="fdf8c44318fa",
                user_id="live-check",
                gateway_id="https://gw.test",
            )
        )
        await session.execute(sa.insert(GatewayCallRecord).values(row))
        await session.commit()


async def _row(sessions) -> GatewayCallRecord:  # noqa: ANN001
    """The one indexed record, read fresh."""
    async with sessions() as session:
        return (await session.scalars(sa.select(GatewayCallRecord))).one()


async def test_backfill_fills_only_empty_columns_once(sessions) -> None:  # noqa: ANN001
    """Columns the old callback left empty come from the object, a set value stays,
    the unminted SE key is confirmed, and a second run changes nothing."""
    record = _record()
    old = _old_row(record)
    old["agent"] = "set-by-hand"
    await _seed(sessions, old)
    objects = {NAME: json.dumps(record).encode()}

    report = await backfill_call_records(
        sessions, objects.get, _callback_fields(), apply=True
    )

    row = await _row(sessions)
    assert (report.scanned, report.filled, report.missing) == (1, 1, 0)
    assert row.se_key_prefix == "fdf8c44318fa"
    assert row.trace_id == "91e2dec9-a110-4ff3-97b8-dd3220f6ae4a"
    assert row.first_token_at == datetime(2026, 11, 11, 2, 22, 29, 396284, tzinfo=UTC)
    assert row.ended_at == datetime(2026, 11, 11, 2, 22, 30, 541509, tzinfo=UTC)
    assert (row.cache_read_tokens, row.cache_write_tokens) == (0, 0)
    assert (row.agent, row.size_bytes) == ("set-by-hand", 812)
    async with sessions() as session:
        minted = await session.scalar(
            sa.select(SeKeyAccess.minted_at).where(SeKeyAccess.prefix == "fdf8c44318fa")
        )
    assert minted == datetime(2026, 11, 11, 2, 22, 29, 80884, tzinfo=UTC)

    again = await backfill_call_records(
        sessions, objects.get, _callback_fields(), apply=True
    )
    assert (again.scanned, again.filled) == (1, 0)


async def test_backfill_dry_run_and_missing_object_write_nothing(sessions) -> None:  # noqa: ANN001
    """A dry run reports the fill and rolls it back; a deleted object is counted."""
    record = _record()
    await _seed(sessions, _old_row(record))
    objects = {NAME: json.dumps(record).encode()}

    dry = await backfill_call_records(sessions, objects.get, _callback_fields())
    gone = await backfill_call_records(sessions, {}.get, _callback_fields(), apply=True)

    assert (dry.filled, gone.missing, gone.filled) == (1, 1, 0)
    row = await _row(sessions)
    assert row.first_token_at is None and row.se_key_prefix is None
