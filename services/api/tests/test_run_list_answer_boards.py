"""The run-list pass asks the stored boards covering a purged run's trials, whose own
keys do not move at a purge."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from sqlalchemy.dialects import postgresql

from ge_api.services import run_list_rows as rows


async def test_a_pass_asks_the_boards_covering_a_purged_runs_trials(
    monkeypatch,
) -> None:
    """The boards asked cover the trials whose keys moved and the asked runs' purged
    trials, read by a statement that keeps only purged runs among the asked."""
    job, moved, purged = uuid4(), uuid4(), uuid4()
    session = MagicMock()
    session.execute = AsyncMock()
    session.scalar = AsyncMock(return_value=datetime(2026, 12, 1, tzinfo=UTC))
    session.scalars = AsyncMock(return_value=[purged])
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    boards = AsyncMock()
    monkeypatch.setattr(rows, "store_runs", AsyncMock())
    monkeypatch.setattr(rows, "store_trial_keys", AsyncMock(return_value={moved}))
    monkeypatch.setattr(rows, "store_covering_board_keys", boards)

    await rows._answer(factory, [(1, job)])

    boards.assert_awaited_once_with(session, {moved, purged})
    (read,) = session.scalars.await_args.args
    compiled = read.compile(dialect=postgresql.dialect())
    assert "purged_at IS NOT NULL" in str(compiled)
    assert [job] in list(compiled.params.values())
