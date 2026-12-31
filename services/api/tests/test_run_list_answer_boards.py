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
from ge_api.services.trial_seat_scores import SeatScoreScope


def _seats(monkeypatch, jobs: frozenset[UUID] = frozenset()) -> AsyncMock:
    """Stand in for the pass's seat-score step, whose roots and grades are in *jobs*;
    returns the store."""
    scope = SeatScoreScope((), frozenset(), (), jobs)
    monkeypatch.setattr(rows, "seat_score_scope", AsyncMock(return_value=scope))
    store = AsyncMock()
    monkeypatch.setattr(rows, "store_seat_scores", store)
    return store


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
    _seats(monkeypatch)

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
    _seats(monkeypatch)

    await rows._answer(factory, [(1, jobs[0]), (2, jobs[1])])

    assert [call.args[1] for call in stored.await_args_list] == [{jobs[0]}] * left
    assert steps == ["lock", "asks", *["purged", "clear"] * left]


async def test_a_pass_keys_the_root_and_grade_jobs_before_it_stores_their_parts(
    monkeypatch,
) -> None:
    """A part is read through its root's and grade's keys, so a pass over one job keys
    the others' too, and stores the parts after them and before it clears the ask."""
    job, root_job = uuid4(), uuid4()
    steps: list[str] = []
    session = MagicMock()
    session.scalar = AsyncMock(return_value=datetime(2026, 12, 1, tzinfo=UTC))
    session.scalars = AsyncMock(side_effect=[[job], []])

    async def execute(statement: sa.Executable) -> None:
        """Record the lock and the clear of the asks answered."""
        steps.append("lock" if "advisory" in str(statement) else "clear")

    async def keys(_session: object, jobs: set[UUID]) -> set[UUID]:
        """Record which jobs' trials are keyed."""
        steps.append("keys")
        assert jobs == {job, root_job}
        return set()

    session.execute = execute
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    monkeypatch.setattr(rows, "store_runs", AsyncMock())
    monkeypatch.setattr(rows, "store_trial_keys", keys)
    monkeypatch.setattr(rows, "store_covering_board_keys", AsyncMock())
    store = _seats(monkeypatch, frozenset({root_job}))
    store.side_effect = lambda *_args: steps.append("parts")

    await rows._answer(factory, [(1, job)])

    assert steps == ["lock", "keys", "parts", "clear"]


def _recorder(
    monkeypatch, asks: tuple[tuple[int, UUID], ...] = ()
) -> tuple[MagicMock, list[str]]:
    """A session factory over a finished build and a queue whose *asks* are gone once
    read, and the SQL its sessions run."""
    ran: list[str] = []

    async def execute(statement: sa.ClauseElement) -> MagicMock:
        """Record one statement as PostgreSQL reads it; only the queue finds rows."""
        ran.append(
            " ".join(str(statement.compile(dialect=postgresql.dialect())).split())
        )
        found = asks if ran[-1].startswith("SELECT run_list_asks") else ()
        return MagicMock(all=lambda: list(found))

    session = MagicMock(
        execute=execute,
        scalar=AsyncMock(return_value=rows.SHAPE),
        scalars=AsyncMock(return_value=[]),
    )
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    monkeypatch.setattr(rows, "store_trial_keys", AsyncMock())
    monkeypatch.setattr(rows, "store_board_keys", AsyncMock())
    return factory, ran


@pytest.mark.parametrize("asks", [(), ((1, uuid4()),)])
async def test_a_drain_ends_by_asking_under_the_lock_for_markers_left_with_no_ask(
    monkeypatch, asks
) -> None:
    """An older worker can answer an ask this drain read, before the drain has the lock,
    and leave its marker; the insert's own notice then starts the pass that answers."""
    factory, ran = _recorder(monkeypatch, asks)
    assert await rows.drain_run_asks(factory) == (bool(asks), False)
    assert ran[0].startswith("SELECT run_list_asks")
    assert "pg_advisory_xact_lock" in ran[-2]
    assert [sql for sql in ran if sql.startswith("INSERT")] == [ran[-1]]
    assert ran[-1] == (
        "INSERT INTO run_list_asks (job_id) "
        "SELECT DISTINCT trial_seat_score_pending.job_id FROM trial_seat_score_pending "
        "WHERE NOT (EXISTS (SELECT * FROM run_list_asks "
        "WHERE run_list_asks.job_id = trial_seat_score_pending.job_id))"
    )


async def test_a_start_asks_for_team_runs_with_no_part_and_stale_rows_in_one_insert(
    monkeypatch,
) -> None:
    """Runs from before the parts existed are asked for with the stale rows; a regrade
    roots no run, so it is never asked for as one."""
    factory, ran = _recorder(monkeypatch)
    await rows.ask_for_stale_rows(factory)
    assert ran[0].startswith("INSERT INTO run_list_asks (job_id)")
    stale, union, unseeded = ran[0].partition(" UNION ")
    assert "run_list_rows.shape != " in stale
    assert union
    assert "trial_seat_score_parts" in unseeded
    assert "job_submissions.retry_of_trial_id IS NULL" in unseeded
