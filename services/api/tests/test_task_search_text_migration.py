"""Task search backfill and write coverage across a partially committed upgrade."""

from pathlib import Path
from runpy import run_path
from unittest.mock import MagicMock, patch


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
