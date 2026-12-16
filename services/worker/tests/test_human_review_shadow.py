"""The reconcile sees capture work independently of its legacy candidate list."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.sql import visitors

from ge_worker.human_reviews import prepare_reviews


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


async def test_work_signal_without_legacy_rows_expands_after_pick_session(
    monkeypatch: Any,
) -> None:
    """A seed-only signal must leave the claim transaction before expanding."""
    from ge_worker import human_reviews

    sessions = MagicMock()
    claim = sessions.return_value.__aenter__.return_value
    claim.execute = AsyncMock(return_value=MagicMock())
    claim.execute.return_value.all.return_value = [(None,) * 7]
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
    claim.commit.assert_not_awaited()


async def test_shadow_only_owner_never_enters_a_claim(
    monkeypatch: Any,
    caplog: Any,
) -> None:
    """A failed transfer and an extra shadow owner cannot alter the pick."""
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_worker import human_reviews

    sessions = MagicMock()
    claim = sessions.return_value.__aenter__.return_value
    chosen = (uuid4(), uuid4(), "alice", "k", "acme", "report")
    other = (uuid4(), uuid4(), "bob", "k", "acme", "report")
    stamp = datetime(2026, 12, 16, tzinfo=UTC)
    claim.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(
                all=lambda: [(*other, None), (*chosen, stamp), (None,) * 7]
            ),
            SimpleNamespace(all=lambda: [chosen]),
            None,
        ]
    )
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
    assert "picked=1 delivered=1 backlog=True divergent=True" in caplog.text
    claim.commit.assert_awaited_once()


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
