"""The stored per-run deltas stay scoped and exact on every index mutation."""

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from ge_worker.gateway_key_runs import (
    COUNTED_COLUMNS,
    apply_call_changes,
    run_summary_id,
    summary_rows,
)


def call(name="first", session="run", **changes):
    """Make a row with the same metadata types as the call index."""
    row = dict(
        object_name=name,
        user_id="alice",
        key_kind="se",
        se_key_prefix="key1",
        session=session,
        prompt_tokens=5,
        completion_tokens=3,
        cache_read_tokens=None,
        cache_write_tokens=0,
        cost_usd=Decimal("0.000000123456789"),
        started_at=datetime(2026, 12, 6, 1, tzinfo=UTC),
        ended_at=datetime(2026, 12, 6, 2, tzinfo=UTC),
    )
    row.update(changes)
    row["run_summary_id"] = run_summary_id(row)
    return row


def test_rows_holding_only_the_returned_columns_give_the_same_deltas():
    """A writer's RETURNING list still carries every field the deltas read."""
    full = [call(), call("second", session=None, prompt_tokens=None)]
    names = {column.name for column in COUNTED_COLUMNS}
    narrow = [{key: row[key] for key in names} for row in full]
    assert summary_rows(narrow, []) == summary_rows(full, [])
    assert summary_rows([], narrow) == summary_rows([], full)


def test_run_identity_uses_session_not_call_or_trace():
    """The stored session groups calls, never the per-call trace identity."""
    first = call()
    second = call("second", trace_id="different")
    assert first["run_summary_id"] == second["run_summary_id"]
    assert first["run_summary_id"] != call(user_id="other")["run_summary_id"]
    assert first["run_summary_id"] != call(se_key_prefix="other")["run_summary_id"]
    assert first["run_summary_id"] != call(session="another")["run_summary_id"]
    assert (
        call(session=None)["run_summary_id"] != call("second", None)["run_summary_id"]
    )
    assert (
        call("first", None)["run_summary_id"] != call(session="first")["run_summary_id"]
    )
    assert run_summary_id(call(key_kind="job")) is None
    assert run_summary_id(call(se_key_prefix=None)) is None


def test_existing_run_ids_survive_shared_encoding():
    """A lookup must still find rows indexed before workflow reads used these IDs."""
    assert call(user_id="owner", session='worker "é"')["run_summary_id"] == (
        "a7e9a38876d55ba41e7d60454bb9f81a96e06b46f4dcb1ff9bab6bbfa54d4f48"
    )
    assert call(user_id="owner", session=None)["run_summary_id"] == (
        "52b3c4a9358c1f9e3a0e89a713dfd5120a75ff80b9d145e1346ec2bfaf328038"
    )


def test_grouped_deltas_keep_owner_key_and_known_usage_separate():
    """Two session calls sum exact cost, even when one metric was missing."""
    first = call()
    second = call(
        "second",
        prompt_tokens=None,
        cache_read_tokens=7,
        cost_usd=Decimal("0.000000000000001"),
    )
    rows = summary_rows(
        [],
        [
            first,
            second,
            call("third", user_id="bob"),
            call("fourth", se_key_prefix="key2"),
        ],
    )
    assert len(rows) == 3
    run = next(
        r for r in rows if r["user_id"] == "alice" and r["se_key_prefix"] == "key1"
    )
    assert run["call_count"] == 2
    assert (run["prompt_tokens"], run["prompt_tokens_known"]) == (5, 1)
    assert (run["cache_read_tokens"], run["cache_read_tokens_known"]) == (7, 1)
    assert (run["cache_write_tokens"], run["cache_write_tokens_known"]) == (0, 2)
    assert run["cost_usd"] == Decimal("0.000000123456790")
    assert run["cost_usd_known"] == 2


def test_uncounted_records_do_not_change_summary_and_revised_rows_net():
    """A marker is the counted contribution; metadata changes net old and new."""
    old = call(prompt_tokens=None, cost_usd=None)
    new = call(prompt_tokens=9, cost_usd=Decimal("0.01"))
    uncounted = {**new, "run_summary_id": None}
    [delta] = summary_rows([uncounted, old], [new])
    assert delta["call_count"] == 0
    assert delta["prompt_tokens"] == 9
    assert delta["prompt_tokens_known"] == 1
    assert delta["cost_usd"] == Decimal("0.01")
    assert delta["cost_usd_known"] == 1
    assert not summary_rows([uncounted], [])


@pytest.mark.asyncio
async def test_insert_upsert_adds_to_stored_totals_and_extrema():
    """A positive delta updates a conflicting summary, not its own total."""
    session = AsyncMock()
    await apply_call_changes(session, [], [call(), call("second")])
    [statement] = [inv.args[0] for inv in session.execute.await_args_list]
    sql = str(statement.compile(dialect=postgresql.dialect())).lower()
    assert "on conflict (user_id, se_key_prefix, run_id) do update" in sql
    assert "gateway_key_runs.call_count + excluded.call_count" in sql
    assert "gateway_key_runs.cost_usd + excluded.cost_usd" in sql
    assert "least(gateway_key_runs.started_at, excluded.started_at)" in sql
    assert "greatest(gateway_key_runs.ended_at, excluded.ended_at)" in sql
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_removal_subtracts_recomputes_extrema_and_drops_empty():
    """A removed record no longer contributes data or leaves its summary behind."""
    session = AsyncMock()
    old = call()
    await apply_call_changes(session, [old], [])
    statements = [inv.args[0] for inv in session.execute.await_args_list]
    sql = [
        str(stmt.compile(dialect=postgresql.dialect())).lower() for stmt in statements
    ]
    assert len(sql) == 3
    assert "on conflict" in sql[0]
    assert "gateway_key_runs.call_count + excluded.call_count" in sql[0]
    assert "update gateway_key_runs" in sql[1]
    assert "min(gateway_call_records.started_at)" in sql[1]
    assert "gateway_call_records.run_summary_id" in sql[1]
    assert "delete from gateway_key_runs" in sql[2]
    assert "gateway_key_runs.call_count" in sql[2]
    assert summary_rows([old], [])[0]["call_count"] == -1
    session.commit.assert_not_awaited()
