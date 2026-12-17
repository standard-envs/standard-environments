"""The reconcile sees capture work independently of its legacy candidate list."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.sql import visitors

from ge_worker.human_reviews import prepare_reviews

pytestmark = pytest.mark.usefixtures("busy_reconcile")


async def test_empty_selector_can_still_discover_seed_and_raw_work() -> None:
    """A sweep must notice unexpanded work even when no legacy owner is due."""
    sessions = MagicMock()
    session = sessions.return_value.__aenter__.return_value
    session.execute = AsyncMock(return_value=MagicMock())
    session.execute.return_value.all.return_value = []
    assert (
        await prepare_reviews(sessions, MagicMock(), MagicMock(), deployment="prod")
        == 0
    )
    (call,) = session.execute.await_args_list
    statement: Any = call.args[0]
    tables = {getattr(node, "name", None) for node in visitors.iterate(statement)}
    assert {"human_review_requests", "human_review_capture_state"} <= tables
    session.commit.assert_not_awaited()


def _connection(sessions: MagicMock) -> Any:
    """Give the staging session a pooled backend distinct from the initial pick."""
    from sqlalchemy.ext.asyncio import AsyncConnection

    conn = AsyncMock(spec=AsyncConnection)
    sessions.kw = {"bind": MagicMock()}
    sessions.kw["bind"].connect.return_value.__aenter__.return_value = conn
    return conn


async def test_work_signal_without_legacy_rows_expands_after_pick_session(
    monkeypatch: Any,
) -> None:
    """A seed-only signal must leave the claim transaction before expanding."""
    from ge_worker import human_reviews

    sessions = MagicMock()
    claim = sessions.return_value.__aenter__.return_value
    claim.execute = AsyncMock(return_value=MagicMock())
    claim.execute.return_value.all.return_value = [(None,) * 7]
    _connection(sessions)
    claim.stream_scalars = AsyncMock()
    claim.stream_scalars.return_value.partitions = MagicMock(return_value=MagicMock())
    claim.stream_scalars.return_value.close = AsyncMock()
    claim.execute.side_effect = [claim.execute.return_value, None, None, None, []]
    events: list[str] = []

    async def expand(session: Any, limit: int) -> None:
        """Record whether the selection session had already released its locks."""
        sessions.return_value.__aexit__.assert_awaited_once()
        events.append(f"expand {limit}")
        raise RuntimeError("transfer unavailable")

    monkeypatch.setattr(human_reviews, "expand_requests", expand)
    assert (
        await prepare_reviews(
            sessions, MagicMock(), MagicMock(), deployment="prod", limit=7
        )
        == 0
    )
    assert events == ["expand 7"]
    claim.commit.assert_awaited_once()  # Finish the read-only snapshot only.


async def test_backlog_rechecks_locked_owner_after_failed_transfer(
    monkeypatch: Any,
    caplog: Any,
) -> None:
    """A failed transfer cannot promote a shadow row over the locked owner."""
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_worker import human_reviews

    sessions = MagicMock()
    claim = sessions.return_value.__aenter__.return_value
    chosen = (uuid4(), uuid4(), "alice", "k", "acme", "report")
    other = (uuid4(), uuid4(), "bob", "k", "acme", "report")
    stamp = datetime(2026, 12, 16, tzinfo=UTC)
    conn = _connection(sessions)
    claim.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(all=lambda: [(*other, None), (None,) * 7]),
            None,
            None,
            None,
            None,
            [(*chosen, stamp, 2, stamp)],
            SimpleNamespace(all=lambda: [chosen]),
            [],
            None,
        ]
    )

    async def owners(*args: Any) -> Any:
        """Both candidates reach staging before any lock."""
        yield {other[:2], chosen[:2]}

    monkeypatch.setattr(human_reviews, "unresolved_owners", owners)
    monkeypatch.setattr(
        human_reviews, "expand_requests", AsyncMock(side_effect=RuntimeError())
    )
    prepare = AsyncMock(return_value=True)
    monkeypatch.setattr(human_reviews, "_prepare_scope", prepare)
    with caplog.at_level("INFO", logger=human_reviews.__name__):
        assert (
            await prepare_reviews(sessions, MagicMock(), MagicMock(), deployment="prod")
            == 1
        )
    (call,) = prepare.await_args_list
    assert call.args[4] == [chosen[:3]]
    assert "picked=0 delivered=1 backlog=True divergent=True" in caplog.text
    snapshot = claim.execute.await_args_list[1].args[0]
    assert "REPEATABLE READ READ ONLY" in str(snapshot)
    staged = list(claim.execute.await_args_list[2].args[0].compile().params.values())
    assert set(zip(staged[::2], staged[1::2], strict=True)) == {chosen[:2], other[:2]}
    locked = claim.execute.await_args_list[5].args[0]
    assert "pg_temp.review_eligible" in str(locked)
    assert "FOR UPDATE" in str(locked)
    assert str(claim.execute.await_args_list[7].args[0]).count("EXCEPT") == 2
    assert claim.commit.await_count == 2
    assert "DROP TABLE" in str(conn.execute.await_args_list[-1].args[0])


async def test_direct_job_never_enters_shadow() -> None:
    """Startup retry and completion calls stay scoped to the supplied job."""
    from uuid import uuid4

    sessions = MagicMock()
    session = sessions.return_value.__aenter__.return_value
    session.execute = AsyncMock(return_value=[])
    job_id = uuid4()
    assert (
        await prepare_reviews(
            sessions, MagicMock(), MagicMock(), deployment="prod", job_id=job_id
        )
        == 0
    )
    (call,) = session.execute.await_args_list
    statement = call.args[0]
    tables = {getattr(node, "name", None) for node in visitors.iterate(statement)}
    assert (
        not {
            "human_review_requests",
            "human_review_recipients",
            "human_review_capture_state",
        }
        & tables
    )
    assert [job_id] in statement.compile().params.values()


async def test_shadow_read_failure_preserves_full_selection(monkeypatch: Any) -> None:
    """A failed comparison statement must not take the full selector down with it."""
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import sqlalchemy as sa

    from ge_worker import human_reviews

    owner = (uuid4(), uuid4(), "alice", "k", "acme", "report")
    stamp = datetime(2026, 12, 16, tzinfo=UTC)
    sessions = MagicMock()
    session = sessions.return_value.__aenter__.return_value
    session.execute = AsyncMock(
        side_effect=[
            sa.exc.SQLAlchemyError("shadow read unavailable"),
            [(*owner, stamp.replace(day=15), 1, stamp)],
            SimpleNamespace(all=lambda: [owner]),
            None,
        ]
    )
    prepare = AsyncMock(return_value=True)
    monkeypatch.setattr(human_reviews, "_prepare_scope", prepare)
    assert (
        await prepare_reviews(sessions, MagicMock(), MagicMock(), deployment="prod")
        == 1
    )
    session.rollback.assert_awaited_once()
    (call,) = prepare.await_args_list
    assert call.args[4] == [owner[:3]]
    assert call.args[5] == stamp
    recovered = session.execute.await_args_list[1].args[0]
    tables = {getattr(node, "name", None) for node in visitors.iterate(recovered)}
    assert "human_review_collections" in tables
    assert "human_review_recipients" not in tables


async def test_sweep_locks_delivered_work_before_applying_limit() -> None:
    """A delivered-only owner must compete with legacy work inside the locked pick."""
    import sqlalchemy as sa

    sessions = MagicMock()
    session = sessions.return_value.__aenter__.return_value
    session.execute = AsyncMock(return_value=MagicMock())
    session.execute.return_value.all.return_value = []
    await prepare_reviews(sessions, MagicMock(), MagicMock(), deployment="prod")
    statement = session.execute.await_args.args[0]
    pick = next(
        node.element
        for node in visitors.iterate(statement)
        if isinstance(node, sa.CTE) and node.name == "review_pick"
    )
    assert isinstance(pick, sa.Select) and pick.whereclause is not None
    tables = {getattr(n, "name", None) for n in visitors.iterate(pick.whereclause)}
    assert {
        "human_review_recipients",
        "human_review_collections",
        "human_review_requests",
    } <= tables


async def test_backlog_drops_temporary_state_or_invalidates_connection() -> None:
    """Cancellation and a failed drop must not return a dirty backend to the pool."""
    import asyncio

    import pytest

    from ge_worker import human_reviews

    sessions = MagicMock()
    conn = _connection(sessions)
    with pytest.raises(asyncio.CancelledError):
        async with human_reviews._backlog_session(sessions):
            conn.execute.side_effect = RuntimeError("failed cleanup")
            raise asyncio.CancelledError
    conn.invalidate.assert_awaited_once()


async def test_route_comparison_distinguishes_slot_from_attempt() -> None:
    """The two absent launch fields must retain separate columns through the union."""
    from uuid import uuid4

    import sqlalchemy as sa

    from ge_api.services.human_review_access import review_route_query

    live = sa.select(review_route_query([(uuid4(), uuid4())]).subquery())
    columns = list(live.selected_columns)
    assert columns[5].name != columns[6].name


async def test_claim_failure_after_drain_does_not_retry_the_claim(
    monkeypatch: Any,
) -> None:
    """A failed claim commit has an uncertain outcome until the next sweep."""
    import pytest

    from ge_worker import human_reviews

    claim = AsyncMock(
        side_effect=[([], True), RuntimeError("commit failed"), ([], False)]
    )
    monkeypatch.setattr(human_reviews, "_claim_reviews", claim)
    monkeypatch.setattr(human_reviews, "expand_requests", AsyncMock(return_value=True))
    with pytest.raises(RuntimeError, match="commit failed"):
        await prepare_reviews(MagicMock(), MagicMock(), MagicMock(), deployment="prod")
    assert claim.await_count == 2


async def test_backlog_keeps_retained_only_owner_with_null_launch_scope(
    monkeypatch: Any,
) -> None:
    """A retained execution can qualify after the only launch link disappears."""
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    from sqlalchemy.dialects.postgresql import dialect

    from ge_worker import human_reviews

    sessions = MagicMock()
    _connection(sessions)
    session = sessions.return_value.__aenter__.return_value
    owner = (uuid4(), uuid4(), "alice", None, "acme", "report")
    stamp = datetime(2026, 12, 16, tzinfo=UTC)
    monkeypatch.setattr(human_reviews, "_backlog", AsyncMock())
    session.execute = AsyncMock(
        side_effect=[
            [(*owner, stamp, 1, stamp)],
            SimpleNamespace(all=lambda: [owner]),
            [],
            None,
        ]
    )
    claimed, _ = await human_reviews._claim_reviews(
        sessions, "local", None, 25, uuid4(), backlog=True
    )
    locked = session.execute.await_args_list[0].args[0]
    sql = str(locked.compile(dialect=dialect()))
    assert "IS NOT DISTINCT FROM pg_temp.review_eligible.scope" in sql
    assert "FOR UPDATE OF run_group_tasks SKIP LOCKED" in sql
    assert claimed == [(*owner, stamp)]
