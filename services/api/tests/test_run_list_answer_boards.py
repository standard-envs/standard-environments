"""The run-list pass asks the stored boards covering a purged run's trials, whose own
keys do not move at a purge, and works out no run another answer already stored."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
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
    session.scalars = AsyncMock(side_effect=[[job], [purged]])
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


@pytest.mark.parametrize("left", [0, 1])
async def test_an_answer_skips_the_runs_another_answered_while_it_waited(
    monkeypatch, left
) -> None:
    """The asks are read again once the lock is held: a run whose asks are gone is not
    worked out again, and with none left nothing is written."""
    jobs = [uuid4(), uuid4()]
    steps: list[str] = []
    session = MagicMock()

    async def execute(statement: sa.Executable) -> None:
        """Record the lock and the clear of the asks answered."""
        steps.append("lock" if "advisory" in str(statement) else "clear")

    async def scalars(statement: sa.Select) -> list[UUID]:
        """The runs whose asks are still open, then no purged trial."""
        steps.append("asks" if "run_list_asks" in str(statement) else "purged")
        return jobs[:left] if steps[-1] == "asks" else []

    session.execute, session.scalars = execute, scalars
    session.scalar = AsyncMock(return_value=datetime(2026, 12, 1, tzinfo=UTC))
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    stored = AsyncMock()
    monkeypatch.setattr(rows, "store_runs", stored)
    monkeypatch.setattr(rows, "store_trial_keys", AsyncMock(return_value=set()))
    monkeypatch.setattr(rows, "store_covering_board_keys", AsyncMock())

    await rows._answer(factory, [(1, jobs[0]), (2, jobs[1])])

    assert [call.args[1] for call in stored.await_args_list] == [{jobs[0]}] * left
    assert steps == ["lock", "asks", *["purged", "clear", "clear"] * left]


@pytest.mark.parametrize("startup", [False, True])
async def test_worker_prunes_unreferenced_score_markers(monkeypatch, startup) -> None:
    """An answer or startup prunes markers only when no score part refers to the job."""
    job = uuid4()
    session = MagicMock()
    session.execute = AsyncMock()
    session.scalar = AsyncMock(return_value=datetime(2026, 12, 1, tzinfo=UTC))
    session.scalars = AsyncMock(side_effect=[[job], []])
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    monkeypatch.setattr(rows, "store_runs", AsyncMock())
    monkeypatch.setattr(rows, "store_trial_keys", AsyncMock(return_value=set()))
    monkeypatch.setattr(rows, "store_covering_board_keys", AsyncMock())
    monkeypatch.setattr(rows, "record_built_shape", AsyncMock())
    monkeypatch.setattr(rows, "store_board_keys", AsyncMock())

    if startup:
        await rows.ask_for_stale_rows(factory)
    else:
        await rows._answer(factory, [(1, job)])

    statements = [str(call.args[0]) for call in session.execute.await_args_list]
    deletes = [
        sql for sql in statements if "DELETE FROM trial_seat_score_pending" in sql
    ]
    assert len(deletes) == 1
    assert "NOT (EXISTS" in deletes[0]
    for column in ("root_job_id", "grade_job_id", "subject_job_id"):
        assert column in deletes[0]
    assert ("run_list_asks" in deletes[0]) is startup
