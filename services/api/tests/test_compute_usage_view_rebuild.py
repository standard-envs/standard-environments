"""The projection consumer preserves work and progresses across failing passes."""

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    ComputeUsageAttempt,
    ComputeUsageAttemptView,
    ComputeUsageClose,
)
from ge_api.services import compute_usage_stored as stored
from ge_api.services.compute_charges import SpendAlert
from ge_api.services.compute_usage import (
    AttemptFacts,
    AttemptNumbers,
    CloseFacts,
    MonthLines,
    OrganizationFacts,
    PartCents,
    TransferEventFacts,
    _view,
)
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.metering.usage import BILL_DAY, UsageSource
from ge_core.ports.identity import OrganizationKind


@pytest.mark.parametrize("failure", ["numbers", "month"])
async def test_view_pass_waits_for_numbers_but_not_an_unrelated_month(
    monkeypatch, failure
) -> None:
    """A month failure cannot block other views, but failed numbers can."""
    session = AsyncMock()
    session.scalars.return_value = ["2026-10"]

    @asynccontextmanager
    async def factory():
        """Supply a session to each consumer pass."""
        yield session

    @asynccontextmanager
    async def transaction():
        """Stand in for a session transaction."""
        yield

    session.begin = transaction
    monkeypatch.setattr(
        stored, "store_numbers", AsyncMock(return_value=failure != "numbers")
    )
    monkeypatch.setattr(
        stored, "store_month", AsyncMock(return_value=failure != "month")
    )
    views = AsyncMock(return_value=(True, []))
    monkeypatch.setattr(stored, "store_views", views)

    assert (
        await stored.drain_asks(cast(async_sessionmaker[AsyncSession], factory)) is True
    )
    if failure == "numbers":
        views.assert_not_awaited()
    else:
        views.assert_awaited_once_with(session, spend_alert_threshold_cents=None)


async def test_an_allocation_rewrite_asks_for_its_attempts_months(monkeypatch) -> None:
    """A day ask rewrites the attempts it touched and asks for each of their months."""
    attempt_id = UUID("00000000-0000-4000-8000-000000000009")
    session = AsyncMock()
    number_rows, day_rows = MagicMock(), MagicMock()
    number_rows.all.return_value = []
    day_rows.all.return_value = [(9, "Compute Engine", date(2026, 11, 10))]
    session.execute.side_effect = [
        number_rows,
        day_rows,
        *[MagicMock() for _ in range(4)],
    ]
    session.scalars.return_value = [attempt_id]
    monkeypatch.setattr(stored, "_locked", AsyncMock(return_value=True))
    monkeypatch.setattr(stored, "attempt_numbers", AsyncMock(return_value={}))

    assert await stored.store_numbers(session)

    compiled = [
        call.args[0].compile(dialect=postgresql.dialect())
        for call in session.execute.await_args_list
    ]
    view_asks = [item for item in compiled if "compute_usage_view_asks" in str(item)]
    assert len(view_asks) == 1
    ask = f"{view_asks[0]} {view_asks[0].params}"
    assert str(attempt_id) in ask
    assert "started_at" in ask
    assert "YYYY-MM" in ask
    assert "timezone" in str(view_asks[0])
    assert BILL_DAY.key in ask
    day_clears = [item for item in compiled if "compute_usage_day_asks" in str(item)]
    assert any(value == [9] for item in day_clears for value in item.params.values())


async def test_global_view_ask_rebuilds_index_and_keeps_new_asks(monkeypatch) -> None:
    """A global ask covers listed and previously projected months, not later asks."""
    session = AsyncMock()
    session.execute.return_value = MagicMock()
    session.execute.return_value.all.return_value = [(1, None), (2, "2026-09")]
    session.scalars.side_effect = [[], ["2026-08"]]
    monkeypatch.setattr(stored, "_locked", AsyncMock(return_value=True))
    monkeypatch.setattr(
        stored,
        "months",
        AsyncMock(return_value=[("2026-11", False, date(2026, 11, 4))]),
    )
    lines = AsyncMock(side_effect=lambda _session, month: (MonthLines(month), {}))
    monkeypatch.setattr(stored, "stored_month_lines", lines)
    monkeypatch.setattr(stored, "attempt_views", AsyncMock(return_value=[]))
    monkeypatch.setattr(stored, "transfer_events_for_month", AsyncMock(return_value=[]))
    monkeypatch.setattr(stored, "transfer_billed_cents", AsyncMock(return_value=0))
    monkeypatch.setattr(stored, "month_close", AsyncMock(return_value=None))

    assert await stored.store_views(session) == (True, [])

    assert [call.args[1] for call in lines.await_args_list] == [
        "2026-08",
        "2026-09",
        "2026-11",
    ]
    statements = [call.args[0] for call in session.execute.await_args_list]
    writes = [
        stmt.compile(dialect=postgresql.dialect()).params
        for stmt in statements
        if getattr(getattr(stmt, "table", None), "name", None)
        == "compute_usage_month_views"
    ]
    assert [(row["month"], row["listed"]) for row in writes] == [
        ("2026-08", False),
        ("2026-09", False),
        ("2026-11", True),
    ]
    cleared_stmts = [
        stmt.compile(dialect=postgresql.dialect()).params
        for stmt in statements
        if getattr(getattr(stmt, "table", None), "name", None)
        == "compute_usage_view_asks"
    ]
    assert list(cleared_stmts[0].values()) == [
        [1, 2]
    ]  # An ask committed during the build has a new id.
    [state] = _state_writes(session)
    assert state["ready"] is True
    assert state["month_index"] == [
        {"month": "2026-11", "closed": False, "latest_usage_date": "2026-11-04"}
    ]


async def test_targeted_view_ask_does_not_rebuild_other_months(monkeypatch) -> None:
    """A targeted ask rebuilds only its requested month."""
    session = AsyncMock()
    session.scalars.return_value = []
    session.execute.return_value = MagicMock()
    session.execute.return_value.all.return_value = [(7, "2026-10")]
    monkeypatch.setattr(stored, "_locked", AsyncMock(return_value=True))
    monkeypatch.setattr(
        stored, "months", AsyncMock(return_value=[("2026-11", False, None)])
    )
    lines = AsyncMock(return_value=(MonthLines("2026-10"), {}))
    monkeypatch.setattr(stored, "stored_month_lines", lines)
    monkeypatch.setattr(stored, "attempt_views", AsyncMock(return_value=[]))
    monkeypatch.setattr(stored, "transfer_events_for_month", AsyncMock(return_value=[]))
    monkeypatch.setattr(stored, "transfer_billed_cents", AsyncMock(return_value=0))
    monkeypatch.setattr(stored, "month_close", AsyncMock(return_value=None))

    assert await stored.store_views(session) == (True, [])

    lines.assert_awaited_once_with(session, "2026-10")


async def test_pending_month_is_not_rebuilt_or_cleared_by_global_ask(
    monkeypatch,
) -> None:
    """A pending month keeps its view, asks and the published index while others
    rebuild."""
    session = AsyncMock()
    session.execute.return_value = MagicMock()
    session.execute.return_value.all.return_value = [
        (1, None),
        (2, "2026-10"),
        (3, "2026-11"),
    ]
    session.scalars.side_effect = [["2026-10"], []]
    monkeypatch.setattr(stored, "_locked", AsyncMock(return_value=True))
    monkeypatch.setattr(
        stored,
        "months",
        AsyncMock(return_value=[("2026-10", False, None), ("2026-11", False, None)]),
    )
    lines = AsyncMock(return_value=(MonthLines("2026-11"), {}))
    monkeypatch.setattr(stored, "stored_month_lines", lines)
    monkeypatch.setattr(stored, "attempt_views", AsyncMock(return_value=[]))
    monkeypatch.setattr(stored, "transfer_events_for_month", AsyncMock(return_value=[]))
    monkeypatch.setattr(stored, "transfer_billed_cents", AsyncMock(return_value=0))
    monkeypatch.setattr(stored, "month_close", AsyncMock(return_value=None))

    assert await stored.store_views(session) == (False, [])

    lines.assert_awaited_once_with(session, "2026-11")
    statements = [call.args[0] for call in session.execute.await_args_list]
    cleared = [
        stmt.compile(dialect=postgresql.dialect()).params
        for stmt in statements
        if getattr(getattr(stmt, "table", None), "name", None)
        == "compute_usage_view_asks"
    ][0]
    assert list(cleared.values()) == [[3]]
    written = [
        getattr(getattr(stmt, "table", None), "name", None) for stmt in statements
    ]
    assert "compute_usage_view_state" not in written


def _targeted_pass(monkeypatch, session, rows) -> None:
    """Stub a targeted pass for 2026-10 over the months in *rows*."""
    session.execute.return_value = MagicMock()
    session.execute.return_value.all.return_value = [(7, "2026-10")]
    monkeypatch.setattr(stored, "_locked", AsyncMock(return_value=True))
    monkeypatch.setattr(stored, "months", rows)
    lines = AsyncMock(return_value=(MonthLines("2026-10"), {}))
    monkeypatch.setattr(stored, "stored_month_lines", lines)
    monkeypatch.setattr(stored, "attempt_views", AsyncMock(return_value=[]))
    monkeypatch.setattr(stored, "transfer_events_for_month", AsyncMock(return_value=[]))
    monkeypatch.setattr(stored, "transfer_billed_cents", AsyncMock(return_value=0))
    monkeypatch.setattr(stored, "month_close", AsyncMock(return_value=None))


def _state_writes(session) -> list[dict]:
    """The view-state parameters each write in the pass carried."""
    return [
        call.args[0].compile(dialect=postgresql.dialect()).params
        for call in session.execute.await_args_list
        if getattr(getattr(call.args[0], "table", None), "name", None)
        == "compute_usage_view_state"
    ]


@pytest.mark.parametrize(
    ("pending", "views"), [([], []), (["2026-11"], ["2026-11"])], ids=["new", "pending"]
)
async def test_targeted_pass_holds_index_listing_an_unbuilt_month(
    monkeypatch, pending, views
) -> None:
    """A listed month that is pending or has no document holds the index."""
    session = AsyncMock()
    session.scalars.side_effect = [pending, views]
    rows = [("2026-10", False, None), ("2026-11", False, None)]
    _targeted_pass(monkeypatch, session, AsyncMock(return_value=rows))

    assert await stored.store_views(session) == (True, [])

    assert _state_writes(session) == []


async def test_targeted_pass_publishes_index_of_stored_months(monkeypatch) -> None:
    """A month the pass did not rebuild still counts when its document is stored."""
    session = AsyncMock()
    session.scalars.side_effect = [[], ["2026-11"]]
    rows = [("2026-10", False, None), ("2026-11", False, None)]
    _targeted_pass(monkeypatch, session, AsyncMock(return_value=rows))

    assert await stored.store_views(session) == (True, [])

    [state] = _state_writes(session)
    assert state["ready"] is True
    assert [row["month"] for row in state["month_index"]] == ["2026-10", "2026-11"]


async def test_index_never_lists_a_line_whose_ask_the_pass_missed(monkeypatch) -> None:
    """A ledger write between the pass's two reads cannot reach the index unasked."""
    session = AsyncMock()
    reads: list[str] = []

    async def read_months(_session):
        """List 2026-11, with the new line's date once the write has committed."""
        day = 5 if reads else 4
        reads.append("months")
        return [("2026-10", False, None), ("2026-11", False, date(2026, 11, day))]

    def read_scalars(stmt):
        """Show the write's month ask once committed; 2026-11 has an old view."""
        if "compute_usage_month_asks" not in str(stmt):
            return ["2026-11"]
        committed = bool(reads)
        reads.append("pending")
        return ["2026-11"] if committed else []

    session.scalars.side_effect = read_scalars
    _targeted_pass(monkeypatch, session, read_months)

    await stored.store_views(session)

    published = [
        row for state in _state_writes(session) for row in state["month_index"]
    ]
    assert {
        "month": "2026-11",
        "closed": False,
        "latest_usage_date": "2026-11-05",
    } not in (published)


async def test_store_views_upserts_only_changed_attempt_rows_and_prunes_removed(
    monkeypatch,
) -> None:
    """Skip unchanged attempts, upsert dirty ones, and prune removed rows."""
    at = datetime(2026, 10, 12, 15, tzinfo=UTC)
    kept_id = UUID("00000000-0000-4000-8000-000000000041")
    dirty_id = UUID("00000000-0000-4000-8000-000000000042")
    stale_id = UUID("00000000-0000-4000-8000-000000000043")
    kept_view = _view(
        AttemptFacts(kept_id, "k-41", "alice", "runs", "gcpbatch", at),
        None,
        AttemptNumbers(estimate=5),
        at.date(),
    )
    dirty_view = _view(
        AttemptFacts(dirty_id, "k-42", "alice", "runs", "gcpbatch", at),
        None,
        AttemptNumbers(estimate=12),
        at.date(),
    )
    dirty_attempt = ComputeUsageAttempt(
        attempt_id=dirty_id,
        attempt_key="k-42",
        user_id="alice",
        feature="runs",
        lane="gcpbatch",
        phase="run",
        machine_type="n2-standard-4",
        source=UsageSource.LIVE,
        started_at=at,
        approximations=[],
    )
    session = AsyncMock()
    session.scalars.side_effect = [[], []]
    session.execute.return_value = MagicMock()
    session.execute.return_value.all.return_value = [(7, "2026-10")]
    monkeypatch.setattr(stored, "_locked", AsyncMock(return_value=True))
    monkeypatch.setattr(
        stored, "months", AsyncMock(return_value=[("2026-10", False, None)])
    )
    monkeypatch.setattr(
        stored,
        "stored_month_lines",
        AsyncMock(return_value=(MonthLines("2026-10"), {})),
    )
    monkeypatch.setattr(
        stored, "attempt_views", AsyncMock(return_value=[kept_view, dirty_view])
    )
    monkeypatch.setattr(stored, "transfer_events_for_month", AsyncMock(return_value=[]))
    monkeypatch.setattr(stored, "transfer_billed_cents", AsyncMock(return_value=0))
    monkeypatch.setattr(
        stored,
        "_existing_attempt_fingerprints",
        AsyncMock(
            return_value={
                kept_id: stored.attempt_fingerprint(
                    kept_view,
                    version=stored.VIEWS_VERSION,
                    owner_key=stored.OWNER_AUDIENCE_KEY,
                ),
                stale_id: ("alice", "runs", "old", "running", False, 2, "x", []),
            }
        ),
    )
    read_rows = AsyncMock(return_value={dirty_id: (dirty_attempt, None)})
    monkeypatch.setattr(stored, "attempt_rows", read_rows)
    monkeypatch.setattr(stored, "month_close", AsyncMock(return_value=None))

    assert await stored.store_views(session) == (True, [])

    # Only the changed/new attempt is fetched from compute_usage_attempts.
    read_rows.assert_awaited_once_with(session, [dirty_id])
    attempt_stmts = [
        str(call.args[0].compile(dialect=postgresql.dialect()))
        for call in session.execute.await_args_list
        if getattr(getattr(call.args[0], "table", None), "name", None)
        == "compute_usage_attempt_views"
    ]
    assert len(attempt_stmts) == 2
    assert "ON CONFLICT (attempt_id) DO UPDATE" in attempt_stmts[0]
    assert "IS DISTINCT FROM" in attempt_stmts[0]
    assert attempt_stmts[1].startswith("DELETE FROM compute_usage_attempt_views")
    assert "ANY" in attempt_stmts[1]


async def test_existing_attempt_fingerprints_matches_projected_rows() -> None:
    """`_existing_attempt_fingerprints` selects the exact JSONB fields that
    `attempt_fingerprint` compares, so unchanged projected rows match and skip."""
    started = datetime(2026, 10, 12, 15, tzinfo=UTC)
    ended = datetime(2026, 10, 12, 15, 5, tzinfo=UTC)
    open_id = UUID("00000000-0000-4000-8000-000000000051")
    closed_id = UUID("00000000-0000-4000-8000-000000000052")
    open_view = _view(
        AttemptFacts(open_id, "k-51", "alice", "runs", "gcpbatch", started),
        None,
        AttemptNumbers(estimate=10),
        started.date(),
    )
    closed_view = _view(
        AttemptFacts(closed_id, "k-52", "alice", "runs", "gcpbatch", started),
        CloseFacts(ended_at=ended, payer=Payer.USER, outcome=AttemptOutcome.COMPLETED),
        AttemptNumbers(
            estimate=15,
            billed=-15,
            allocated=0,
            parts={"gpu:L4": PartCents(billed=-15, allocated=0)},
        ),
        started.date(),
    )
    rows = {
        open_id: (
            ComputeUsageAttempt(
                attempt_id=open_id,
                attempt_key="k-51",
                user_id="alice",
                feature="runs",
                lane="gcpbatch",
                phase="agent",
                machine_type="n2-standard-4",
                source=UsageSource.LIVE,
                started_at=started,
                approximations=[],
            ),
            None,
        ),
        closed_id: (
            ComputeUsageAttempt(
                attempt_id=closed_id,
                attempt_key="k-52",
                user_id="alice",
                feature="runs",
                lane="gcpbatch",
                phase="agent",
                machine_type="n2-standard-4",
                source=UsageSource.LIVE,
                started_at=started,
                approximations=[],
            ),
            ComputeUsageClose(
                attempt_id=closed_id,
                running_at=started,
                ended_at=ended,
                outcome=AttemptOutcome.COMPLETED,
                payer=Payer.USER,
                payer_rule_version="2026-12-02.1",
                approximations=[],
            ),
        ),
    }
    projected = stored.attempt_view_rows(
        "2026-10",
        [open_view, closed_view],
        rows,
        version=stored.VIEWS_VERSION,
        owner_key=stored.OWNER_AUDIENCE_KEY,
    )
    # Emulate PostgreSQL returning the exact projected columns + JSONB array selected.
    db_rows = [
        (
            row["attempt_id"],
            row["user_id"],
            row["organization_id"],
            row["feature"],
            row["started_at_key"],
            row["outcome"],
            row["document"]["ended_at"] is not None,
            row["version"],
            row["owner_key"],
            [
                row["document"]["estimate"],
                row["document"]["billed"],
                row["document"]["allocated"],
                row["document"]["parts"],
            ],
        )
        for row in projected
    ]
    session = AsyncMock()
    session.execute.return_value = MagicMock()
    session.execute.return_value.all.return_value = db_rows

    fingerprints = await stored._existing_attempt_fingerprints(session, "2026-10")

    sql = str(
        session.execute.await_args.args[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "jsonb_build_array(" in sql
    for key in ("estimate", "billed", "allocated", "parts", "ended_at"):
        assert f"'{key}'" in sql
    assert "compute_usage_attempt_views.month = '2026-10'" in sql
    assert "compute_usage_attempt_views.organization_id" in sql
    for view in (open_view, closed_view):
        assert fingerprints[view.attempt.attempt_id] == stored.attempt_fingerprint(
            view, version=stored.VIEWS_VERSION, owner_key=stored.OWNER_AUDIENCE_KEY
        )


async def test_sync_attempt_views_splits_upserts_into_bounded_batches(
    monkeypatch,
) -> None:
    """Backfills over `_ATTEMPT_VIEW_BATCH` submit every row in bounded batches."""
    at = datetime(2026, 10, 12, 15, tzinfo=UTC)
    total = stored._ATTEMPT_VIEW_BATCH + 3
    views = []
    rows = {}
    for index in range(total):
        aid = UUID(int=index + 1)
        views.append(
            _view(
                AttemptFacts(aid, f"k-{index}", "alice", "runs", "gcpbatch", at),
                None,
                AttemptNumbers(estimate=index),
                at.date(),
            )
        )
        rows[aid] = (
            ComputeUsageAttempt(
                attempt_id=aid,
                attempt_key=f"k-{index}",
                user_id="alice",
                feature="runs",
                lane="gcpbatch",
                phase="agent",
                machine_type="n2-standard-4",
                source=UsageSource.LIVE,
                started_at=at,
                approximations=[],
            ),
            None,
        )
    session = AsyncMock()
    monkeypatch.setattr(
        stored, "_existing_attempt_fingerprints", AsyncMock(return_value={})
    )
    monkeypatch.setattr(stored, "attempt_rows", AsyncMock(return_value=rows))

    await stored._sync_attempt_views(session, "2026-10", views)

    upserts = [call.args[0] for call in session.execute.await_args_list]
    assert len(upserts) == 2
    batch_sizes = [len(stmt._multi_values[0]) for stmt in upserts]
    assert batch_sizes == [stored._ATTEMPT_VIEW_BATCH, 3]
    attempt_id_col = ComputeUsageAttemptView.__table__.c.attempt_id
    submitted_ids = [
        row[attempt_id_col] for stmt in upserts for row in stmt._multi_values[0]
    ]
    assert submitted_ids == [view.attempt.attempt_id for view in views]
    for stmt in upserts:
        compiled = stmt.compile(dialect=postgresql.dialect())
        assert len(compiled.params) <= 32_767


async def test_an_attempt_row_is_rewritten_with_its_organization(monkeypatch) -> None:
    """A row stored without its organization gets the id the drill-down filters on."""
    at = datetime(2026, 10, 12, 15, tzinfo=UTC)
    attempt_id = UUID("00000000-0000-4000-8000-000000000061")
    lab = "00000000-0000-4000-8000-0000000000aa"
    before, after = (
        _view(
            AttemptFacts(
                attempt_id, "k", "alice", "runs", "gcpbatch", at, organization
            ),
            None,
            AttemptNumbers(estimate=5),
            at.date(),
        )
        for organization in (None, lab)
    )
    attempt = ComputeUsageAttempt(
        attempt_id=attempt_id,
        attempt_key="k",
        user_id="alice",
        feature="runs",
        lane="gcpbatch",
        phase="agent",
        machine_type="n2-standard-4",
        source=UsageSource.LIVE,
        started_at=at,
        approximations=[],
    )
    session = AsyncMock()
    existing = {
        attempt_id: stored.attempt_fingerprint(
            before, version=stored.VIEWS_VERSION, owner_key=stored.OWNER_AUDIENCE_KEY
        )
    }
    monkeypatch.setattr(
        stored, "_existing_attempt_fingerprints", AsyncMock(return_value=existing)
    )
    monkeypatch.setattr(
        stored, "attempt_rows", AsyncMock(return_value={attempt_id: (attempt, None)})
    )

    await stored._sync_attempt_views(session, "2026-10", [after])

    [call] = session.execute.await_args_list
    upsert = call.args[0].compile(dialect=postgresql.dialect())
    assert lab in upsert.params.values()
    assert "organization_id = excluded.organization_id" in str(upsert)
    assert "organization_id IS DISTINCT FROM excluded.organization_id" in str(upsert)


async def test_store_views_names_each_organization(monkeypatch) -> None:
    """The month document carries the stored name, kind and creator of each one."""
    at = datetime(2026, 10, 12, 15, tzinfo=UTC)
    lab = "00000000-0000-4000-8000-0000000000aa"
    view = _view(
        AttemptFacts(UUID(int=62), "k", "alice", "runs", "gcpbatch", at, lab),
        None,
        AttemptNumbers(estimate=5),
        at.date(),
    )
    session = AsyncMock()
    session.scalars.return_value = []
    _targeted_pass(
        monkeypatch, session, AsyncMock(return_value=[("2026-10", False, None)])
    )
    monkeypatch.setattr(stored, "attempt_views", AsyncMock(return_value=[view]))
    monkeypatch.setattr(stored, "_sync_attempt_views", AsyncMock())
    asks, named, rest = MagicMock(), MagicMock(), MagicMock()
    asks.all.return_value = [(7, "2026-10")]
    named.all.return_value = [(lab, "Lab", OrganizationKind.SHARED, "bob")]

    def answer(stmt):
        """Answer the pass's asks and its organization names; writes return nothing."""
        if "FROM organizations" in str(stmt):
            return named
        return asks if "FROM compute_usage_view_asks" in str(stmt) else rest

    session.execute.side_effect = answer

    assert await stored.store_views(session) == (True, [])

    [write] = [
        call.args[0].compile(dialect=postgresql.dialect()).params
        for call in session.execute.await_args_list
        if getattr(getattr(call.args[0], "table", None), "name", None)
        == "compute_usage_month_views"
    ]
    [row] = write["document"]["organizations"]
    assert (row["organization_id"], row["name"], row["kind"], row["created_by"]) == (
        lab,
        "Lab",
        "shared",
        "bob",
    )


async def test_a_rebuilt_month_brings_its_charges(monkeypatch) -> None:
    """The month uses its document's attempts and skips its internal organization."""
    session = AsyncMock()
    session.scalars.return_value = []
    rows = [("2026-10", False, None), ("2026-11", False, None)]
    _targeted_pass(monkeypatch, session, AsyncMock(return_value=rows))
    internal = "00000000-0000-4000-8000-000000000009"
    started = datetime(2026, 10, 12, 15, tzinfo=UTC)
    views = [
        _view(
            AttemptFacts(
                UUID(int=62), "k", "alice", "runs", "gcpbatch", started, internal
            ),
            None,
            AttemptNumbers(estimate=5),
            started.date(),
        )
    ]
    sync = AsyncMock(return_value=[])
    monkeypatch.setattr(stored, "attempt_views", AsyncMock(return_value=views))
    monkeypatch.setattr(stored, "_sync_attempt_views", AsyncMock())
    monkeypatch.setattr(
        stored,
        "organization_facts",
        AsyncMock(return_value={internal: OrganizationFacts(kind="internal")}),
    )
    monkeypatch.setattr(stored, "sync_charges", sync)

    assert await stored.store_views(session, spend_alert_threshold_cents=10_000) == (
        True,
        [],
    )

    sync.assert_awaited_once_with(
        session,
        "2026-10",
        views,
        transfer_events=[],
        spend_alert_threshold_cents=10_000,
        excluded_organizations={internal},
    )
    [call] = sync.await_args_list
    assert call.args[2] is views


@pytest.mark.parametrize("commit_fails", [False, True])
async def test_spend_warning_follows_only_a_successful_commit(
    monkeypatch, caplog, commit_fails: bool
) -> None:
    """Rollback suppresses the warning and a successful commit emits it once."""
    session = AsyncMock()
    session.scalars.return_value = []
    org = "00000000-0000-4000-8000-000000000009"
    line = (
        f"org spend threshold crossed month=2026-12 organization={org} "
        "charged=10001 threshold=10000"
    )
    view_pass = AsyncMock(
        return_value=(True, [SpendAlert("2026-12", org, 10001, 10000)])
    )
    monkeypatch.setattr(stored, "store_views", view_pass)
    monkeypatch.setattr(stored, "store_numbers", AsyncMock(return_value=True))

    @asynccontextmanager
    async def factory():
        """Supply a session to each drain transaction."""
        yield session

    @asynccontextmanager
    async def transaction():
        """Check the warning just before committing or raising."""
        yield
        assert line not in caplog.messages
        if view_pass.await_count and commit_fails:
            raise RuntimeError("view transaction failed to commit")

    session.begin = transaction
    failed = await stored.drain_asks(
        cast(async_sessionmaker[AsyncSession], factory),
        spend_alert_threshold_cents=10000,
    )

    assert failed is commit_fails
    assert caplog.messages.count(line) == (0 if commit_fails else 1)


async def test_store_views_passes_transfer_events_and_writes_v6_document(
    monkeypatch,
) -> None:
    """`store_views` rebuilds `VIEWS_VERSION=6` transfer summary and passes transfer
    events and their organizations to `sync_charges`."""
    from decimal import Decimal

    org = "00000000-0000-4000-8000-0000000000cc"
    at = datetime(2026, 12, 14, 18, tzinfo=UTC)
    transfer = TransferEventFacts(
        organization_id=org,
        user_id="alice",
        feature="task_pull",
        direction="egress",
        transfer_kind="api_egress",
        bytes=1024**3,
        cost_micros=Decimal("120000"),
        charge_micros=Decimal("150000"),
        payer=Payer.USER,
        occurred_at=at,
    )
    session = AsyncMock()
    session.scalars.side_effect = [[], []]
    _targeted_pass(
        monkeypatch, session, AsyncMock(return_value=[("2026-10", False, None)])
    )
    monkeypatch.setattr(
        stored, "transfer_events_for_month", AsyncMock(return_value=[transfer])
    )
    monkeypatch.setattr(stored, "transfer_billed_cents", AsyncMock(return_value=12))
    org_facts = AsyncMock(return_value={org: OrganizationFacts(kind="internal")})
    monkeypatch.setattr(stored, "organization_facts", org_facts)
    sync = AsyncMock(return_value=[])
    monkeypatch.setattr(stored, "sync_charges", sync)

    assert await stored.store_views(session, spend_alert_threshold_cents=5000) == (
        True,
        [],
    )
    assert stored.VIEWS_VERSION == 6
    org_facts.assert_awaited_once_with(session, [], extra_organization_ids={org})
    sync.assert_awaited_once_with(
        session,
        "2026-10",
        [],
        transfer_events=[transfer],
        spend_alert_threshold_cents=5000,
        excluded_organizations={org},
    )
    [write] = [
        call.args[0].compile(dialect=postgresql.dialect()).params
        for call in session.execute.await_args_list
        if getattr(getattr(call.args[0], "table", None), "name", None)
        == "compute_usage_month_views"
    ]
    assert write["version"] == 6
    assert write["document"]["transfer"]["charged_cents"] == 15
    assert write["document"]["transfer"]["billed_cents"] == 12


async def test_store_views_rebuilds_v6_cloud_nat_billed_cents_with_real_classifier(
    monkeypatch,
) -> None:
    """`store_views` writes version 6 and real Cloud NAT classification billed cents."""

    class _Rows:
        """Minimal result with `.tuples()` for `transfer_billed_cents`."""

        def tuples(self) -> list[tuple[str, str, None, int]]:
            """Return processing and excluded NAT service rows."""
            return [
                (
                    "Networking",
                    "Networking Cloud Nat Data Processing",
                    None,
                    83_340_000,
                ),
                ("Networking", "Networking Cloud Nat Gateway Uptime", None, 140_000),
                ("Networking", "Networking Cloud NAT IP Usage", None, 50_000),
                (
                    "Networking",
                    "Networking Private Nat Data Processing",
                    None,
                    4_500_000,
                ),
                (
                    "Networking",
                    "Networking Private Nat Gateway Uptime",
                    None,
                    450_000,
                ),
            ]

    class _AllRows:
        """Minimal result with `.all()` for the view ask query."""

        def all(self) -> list[tuple[int, str]]:
            """Return one targeted ask for 2026-10."""
            return [(7, "2026-10")]

    async def execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
        """Answer asks, service bill lines, and writes from a minimal session."""
        del args, kwargs
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        if "FROM compute_bill_lines" in sql:
            return _Rows()
        if "FROM compute_usage_view_asks" in sql:
            return _AllRows()
        return MagicMock()

    session = AsyncMock()
    session.execute.side_effect = execute
    session.scalars.side_effect = [[], []]
    monkeypatch.setattr(stored, "_locked", AsyncMock(return_value=True))
    monkeypatch.setattr(
        stored, "months", AsyncMock(return_value=[("2026-10", False, None)])
    )
    monkeypatch.setattr(
        stored,
        "stored_month_lines",
        AsyncMock(return_value=(MonthLines("2026-10"), {})),
    )
    monkeypatch.setattr(stored, "attempt_views", AsyncMock(return_value=[]))
    monkeypatch.setattr(stored, "transfer_events_for_month", AsyncMock(return_value=[]))
    monkeypatch.setattr(stored, "organization_facts", AsyncMock(return_value={}))
    monkeypatch.setattr(stored, "month_close", AsyncMock(return_value=None))
    monkeypatch.setattr(stored, "sync_charges", AsyncMock(return_value=[]))

    assert await stored.store_views(session) == (True, [])

    [write] = [
        call.args[0].compile(dialect=postgresql.dialect()).params
        for call in session.execute.await_args_list
        if getattr(getattr(call.args[0], "table", None), "name", None)
        == "compute_usage_month_views"
    ]
    assert write["version"] == 6
    assert write["document"]["transfer"]["billed_cents"] == 8334
