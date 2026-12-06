"""The one-shot backfill counts authoritative call rows once under source locks."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.dialects import postgresql

from ge_worker import call_record_backfill as backfill


def _result(rows: list[dict[str, Any]]) -> Mock:
    """Return SQLAlchemy-shaped mappings without opening a database."""
    result = Mock(rowcount=len(rows))
    result.mappings.return_value.all.return_value = rows
    return result


def _row(**overrides: Any) -> dict[str, Any]:
    """One stored call with values that differ from the parsed object's values."""
    row = dict.fromkeys(backfill.TABLE.c.keys())
    row.update(
        object_name="users/u/sessions/a/call.json.gz",
        call_id="call",
        user_id="u",
        key_kind="se",
        se_key_prefix="prefix",
        status="success",
        prompt_tokens=17,
        created_at=datetime(2026, 12, 6, tzinfo=UTC),
        run_summary_id=None,
    )
    return row | overrides


def _sql(statement: Any) -> str:
    """Render the database statement with its actual PostgreSQL dialect."""
    return str(statement.compile(dialect=postgresql.dialect()))


async def test_fill_locks_current_rows_and_moves_their_actual_contribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A filled session moves the old group while retaining stored non-NULL usage."""
    before = _row(run_summary_id="old-group")
    filled = _row(session="new-session", run_summary_id="old-group")
    after = filled | {"run_summary_id": "new-group"}
    session = AsyncMock()
    session.execute.side_effect = [
        _result([before]),
        _result([filled]),
        _result([after]),
    ]
    delta = AsyncMock()
    marker = Mock(return_value="new-group")
    monkeypatch.setattr(backfill, "apply_call_changes", delta, raising=False)
    monkeypatch.setattr(backfill, "run_summary_id", marker, raising=False)

    count = await backfill._fill(
        session,
        [
            _row(session="new-session", prompt_tokens=999),
            _row(object_name="deleted-call"),
        ],
    )

    assert count == 1
    statements = [call.args[0] for call in session.execute.await_args_list]
    assert "FOR UPDATE" in _sql(statements[0])
    assert "ORDER BY gateway_call_records.object_name" in _sql(statements[0])
    assert [before["object_name"], "deleted-call"] in statements[
        0
    ].compile().params.values()
    assert "RETURNING" in _sql(statements[1])
    assert "deleted-call" not in statements[1].compile().params.values()
    assert "new-group" in statements[2].compile().params.values()
    marker.assert_called_once_with(filled)
    delta.assert_awaited_once_with(session, [before], [after])
    assert "run_summary_id" not in backfill.FILLABLE


async def test_fill_cannot_rewrite_a_row_deleted_before_it_acquires_the_lock() -> None:
    """A deleted scanned name cannot admit an unlocked replacement into the fill."""
    session = AsyncMock()
    session.execute.side_effect = [_result([])]

    assert await backfill._fill(session, [_row()]) == 0

    assert session.execute.await_count == 1


@pytest.mark.parametrize("apply", [False, True])
async def test_history_seed_is_batched_locked_and_uses_returned_rows(
    monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    """History seeding marks and counts each locked batch in the same transaction."""
    before = _row(session="session")
    after = before | {"run_summary_id": "seed-group"}
    first, last = AsyncMock(), AsyncMock()
    first.execute.side_effect = [_result([before]), _result([after])]
    last.execute.return_value = _result([])
    opened = iter([first, last])

    @asynccontextmanager
    async def sessions():
        """Serve one fresh transaction for each keyset page."""
        yield next(opened)

    delta = AsyncMock()
    monkeypatch.setattr(backfill, "apply_call_changes", delta, raising=False)
    monkeypatch.setattr(
        backfill, "run_summary_id", Mock(return_value="seed-group"), raising=False
    )

    count = await backfill._seed_runs(
        Mock(side_effect=sessions), apply=apply, batch_size=1
    )

    assert count == 1
    query = first.execute.await_args_list[0].args[0]
    sql = _sql(query)
    assert "FOR UPDATE" in sql
    assert "run_summary_id IS NULL" in sql
    assert "key_kind =" in sql
    assert "ORDER BY gateway_call_records.object_name" in sql
    assert 1 in query.compile().params.values()
    next_query = last.execute.await_args.args[0]
    assert before["object_name"] in next_query.compile().params.values()
    delta.assert_awaited_once_with(first, [before], [after])
    assert first.commit.await_count == int(apply)
    last.commit.assert_not_awaited()


@pytest.mark.parametrize("existing", [False, True])
async def test_history_seed_and_replay_of_modern_records_need_no_object_reads(
    monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    """The existing CLI path seeds already-indexed calls without touching GCS."""
    scan, seed, last = AsyncMock(), AsyncMock(), AsyncMock()
    scan.scalars.return_value = []
    before = _row(session="session")
    after = before | {"run_summary_id": "seed-group"}
    seed.execute.side_effect = (
        [_result([before]), _result([after])] if existing else [_result([])]
    )
    last.execute.return_value = _result([])
    opened = iter([scan, seed, last])

    @asynccontextmanager
    async def sessions():
        """Serve the old callback scan followed by an empty marker scan."""
        yield next(opened)

    read = Mock(side_effect=AssertionError("unexpected GCS read"))
    delta = AsyncMock()
    monkeypatch.setattr(backfill, "apply_call_changes", delta, raising=False)
    monkeypatch.setattr(backfill, "run_summary_id", Mock(return_value="seed-group"))

    report = await backfill.backfill_call_records(
        Mock(side_effect=sessions), read, Mock(), apply=True
    )

    assert report.calls_seeded == int(existing)
    assert seed.execute.await_count == (2 if existing else 1)
    read.assert_not_called()
    assert delta.await_count == int(existing)
    assert seed.commit.await_count == int(existing)
