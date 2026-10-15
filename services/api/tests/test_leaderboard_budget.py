"""Database-side workload guards reject oversized payloads before materialization."""

from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from ge_api import leaderboard_budget
from ge_api.leaderboard_budget import LeaderboardCapacityExceeded, ReadBudget


@pytest.mark.parametrize("bound,value", [("MAX_READ_ROWS", 2), ("MAX_READ_BYTES", 1)])
async def test_budget_rejects_before_fetching_payload(
    session, monkeypatch, bound, value
):
    """An oversized read performs only the database-side size probe."""
    monkeypatch.setattr(leaderboard_budget, bound, value)
    execute = AsyncMock(wraps=session.execute)
    monkeypatch.setattr(session, "execute", execute)
    with pytest.raises(LeaderboardCapacityExceeded):
        await ReadBudget().read(session, sa.select(sa.func.generate_series(1, 3)))
    assert execute.await_count == 1


async def test_budget_is_cumulative_across_queries(session, monkeypatch):
    """Splitting metadata into queries cannot reset a request's row allowance."""
    monkeypatch.setattr(leaderboard_budget, "MAX_READ_ROWS", 2)
    budget = ReadBudget()
    source = sa.select(sa.literal(1).label("value")).subquery()
    assert len(await budget.read(session, sa.select(source.c.value))) == 1
    assert len(await budget.read(session, sa.select(source.c.value))) == 1
    with pytest.raises(LeaderboardCapacityExceeded):
        await budget.read(session, sa.select(source.c.value))


async def test_read_rechecks_growth_after_preflight(session, monkeypatch):
    """Rows added after the probe cannot bypass the statement's own guard."""
    await session.execute(sa.text("CREATE TEMP TABLE budget_growth (value integer)"))
    await session.execute(sa.text("INSERT INTO budget_growth VALUES (1)"))
    source = sa.table("budget_growth", sa.column("value", sa.Integer))
    original = session.execute
    calls = 0

    async def growing_execute(statement, *args, **kwargs):
        """Add rows between the probe and the guarded read."""
        nonlocal calls
        result = await original(statement, *args, **kwargs)
        calls += 1
        if calls == 1:
            await original(sa.text("INSERT INTO budget_growth VALUES (2), (3)"))
        return result

    monkeypatch.setattr(session, "execute", growing_execute)
    monkeypatch.setattr(leaderboard_budget, "MAX_READ_ROWS", 2)
    budget = ReadBudget()
    with pytest.raises(LeaderboardCapacityExceeded):
        await budget.read(session, sa.select(source))
    assert budget.rows == 0


async def test_empty_probe_finishes_without_a_second_snapshot(session, monkeypatch):
    """An empty probe is the result, not a later guarded read of concurrent inserts."""
    await session.execute(sa.text("CREATE TEMP TABLE budget_empty (value integer)"))
    source = sa.table("budget_empty", sa.column("value", sa.Integer))
    original = session.execute
    calls = 0

    async def growing_execute(statement, *args, **kwargs):
        """Insert an oversized population after the empty probe finishes."""
        nonlocal calls
        result = await original(statement, *args, **kwargs)
        calls += 1
        if calls == 1:
            await original(sa.text("INSERT INTO budget_empty VALUES (1), (2), (3)"))
        return result

    monkeypatch.setattr(session, "execute", growing_execute)
    monkeypatch.setattr(leaderboard_budget, "MAX_READ_ROWS", 2)
    assert await ReadBudget().read(session, sa.select(source)) == []
    assert calls == 1
