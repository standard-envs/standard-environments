"""Literal task searches and the trigger that maintains their text."""

from pathlib import Path
from runpy import run_path
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.sql import visitors

from ge_api.db.tables import Task
from ge_api.routers import tasks
from ge_core.ports.identity import Principal, Role

VIEWER = Principal(user_id="alice", role=Role.CONTRIBUTOR)


@pytest.fixture
def session():
    """Capture both route statements without loading or serializing rows."""
    db = AsyncMock()
    db.scalar.return_value = 0
    db.scalars.return_value = []
    return db


@pytest.mark.anyio
async def test_private_task_search_requires_every_literal_pinned_word(
    session, monkeypatch
):
    """Count and page match every literal piece on the same non-benchmark task."""
    hits = [UUID(int=9)]
    matching = AsyncMock(return_value=hits)
    monkeypatch.setattr(tasks, "matching_task_ids", matching)
    await tasks.list_tasks(
        VIEWER, session, Mock(max_page_size=500), q="ΑΣ\x00İ a%_/\\ ΑΣ"
    )

    matching.assert_awaited_once_with(
        tasks.CatalogQuery(("ας", "i\u0307", "a%_/\\"), tasks.SearchScope.TASK_LIST)
    )
    for call in (session.scalar, session.scalars):
        statement = call.await_args.args[0]
        assert statement.compile().params["text_task_ids"] == hits
        private = sa.and_(
            Task.visibility != tasks.TaskVisibility.BENCHMARK,
            Task.search_text.contains("ας", escape="/"),
            Task.search_text.contains("i\u0307", escape="/"),
            Task.search_text.contains("a/%/_//\\", escape="/"),
        )
        assert any(
            node.compare(private)
            for node in visitors.iterate(statement.whereclause)
            if isinstance(node, sa.sql.ClauseElement)
        )
    assert "tasks.search_text" not in str(statement).partition("FROM")[0]


@pytest.mark.anyio
async def test_separator_only_task_search_skips_the_index(session, monkeypatch):
    """Separators leave both queries unfiltered by text."""
    matching = AsyncMock()
    monkeypatch.setattr(tasks, "matching_task_ids", matching)
    await tasks.list_tasks(VIEWER, session, Mock(max_page_size=500), q="\x00 \x85")

    matching.assert_not_awaited()
    for call in (session.scalar, session.scalars):
        assert "search_text" not in str(call.await_args.args[0].whereclause)


def test_task_search_trigger_precedes_the_restartable_backfill():
    """Replay replaces committed DDL and updates only stale tasks per group."""
    op = MagicMock()
    path = (
        Path(__file__).parents[1] / "migrations/versions/20261216_task_search_text.py"
    )
    with patch("alembic.op", op):
        migration = run_path(str(path))
    migration["upgrade"]()
    calls = op.mock_calls
    block = next(
        i
        for i, (name, _, _) in enumerate(calls)
        if name == "get_context().autocommit_block().__enter__"
    )
    ddl = " ".join(args[0] for name, args, _ in calls[:block] if name == "execute")
    assert "ADD COLUMN IF NOT EXISTS search_text" in ddl
    assert "CREATE OR REPLACE FUNCTION" in ddl
    assert "CREATE OR REPLACE TRIGGER" in ddl
    assert "BEFORE INSERT OR UPDATE OF name, title, search_text ON tasks" in " ".join(
        ddl.split()
    )
    assert "search_lower_v1(concat_ws(' ', NEW.name, NEW.title))" in ddl
    backfill = next(args[0] for name, args, _ in calls[block:] if name == "execute")
    assert "GROUP BY org" in backfill
    assert "task_id = ANY" in backfill
    assert (
        "search_text IS DISTINCT FROM search_lower_v1(concat_ws(' ', name, title))"
        in backfill
    )
    assert (
        backfill.index("UPDATE tasks")
        < backfill.index("COMMIT")
        < backfill.index("END LOOP")
    )

    op.reset_mock()
    migration["downgrade"]()
    undo = " ".join(call.args[0] for call in op.execute.call_args_list)
    assert undo.index("DROP TRIGGER") < undo.index("DROP FUNCTION")
    assert "DROP COLUMN search_text" in undo
