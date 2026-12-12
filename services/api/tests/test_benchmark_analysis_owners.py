"""A report's `benchmark_analyses` owners reach every stored board counting a run it
assessed, since a board counts runs by task, not by the owner that launched them."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

from sqlalchemy.dialects import postgresql

from ge_api.services.analyze_stats import BOARD_OWNERS
from ge_api.services.live_changes import benchmark_analysis_owners


async def _owners_sql() -> str:
    """The SQL `benchmark_analysis_owners` sends for one report, for Postgres."""
    session = AsyncMock()
    session.scalars.return_value = []
    await benchmark_analysis_owners(session, [uuid4()])
    statement: Any = session.scalars.await_args.args[0]
    return str(statement.compile(dialect=postgresql.dialect()))


async def test_the_owners_include_every_board_kind_counting_an_assessed_run() -> None:
    """Each board table's owner column is read for the boards whose trials share a run
    root with the report's attempts."""
    sql = await _owners_sql()
    assert "analysis_attempts.analysis_id" in sql
    assert "analyze_board_trials.board_id" in sql
    assert sql.count("root_trial_id") >= 2
    for kind in BOARD_OWNERS:
        for table in kind.tables:
            name = table.__tablename__
            assert f"{name}.{kind.owner_column}" in sql, name
            assert f"{name}.board_id IN" in sql, name


async def test_no_report_asks_nothing() -> None:
    """With no report there is nothing to read."""
    session = AsyncMock()
    assert await benchmark_analysis_owners(session, []) == set()
    session.scalars.assert_not_awaited()
