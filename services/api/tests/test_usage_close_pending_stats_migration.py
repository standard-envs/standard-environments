"""Tests for the post-backfill usage_close_pending planner-statistics migration."""

from __future__ import annotations

import io
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script.revision import RevisionMap

from ge_api.db.schema_revision import _revisions
from ge_api.testing import API_ROOT

_REVISION = "e4f7a2c91b03"
_PARENT = "d7e1a5c024b8"
_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261213_usage_close_pending_stats.py"
)
_ANALYZE_SQL = "ANALYZE job_submissions (usage_close_pending)"


def test_usage_close_stats_revision_descends_from_backfill() -> None:
    """Revision e4f7a2c91b03 descends from d7e1a5c024b8 in a single-head graph."""
    versions = API_ROOT / "migrations" / "versions"
    revision_map = RevisionMap(lambda: _revisions(versions))
    revision = revision_map.get_revision(_REVISION)

    assert revision is not None
    assert revision.down_revision == _PARENT
    assert len(revision_map.heads) == 1


def test_usage_close_stats_upgrade_runs_column_analyze_transactionally() -> None:
    """Upgrade runs only column-level ANALYZE without autocommit; downgrade is empty."""
    module = run_path(str(_MIGRATION))
    executed: list[str] = []

    def forbid_autocommit() -> None:
        """Fail if the migration leaves its per-revision transaction."""
        raise AssertionError("autocommit_block must not be used for column ANALYZE")

    fake_op = SimpleNamespace(
        execute=lambda stmt: executed.append(str(stmt)),
        get_context=lambda: SimpleNamespace(autocommit_block=forbid_autocommit),
    )
    module["upgrade"].__globals__["op"] = fake_op

    module["upgrade"]()
    assert executed == [_ANALYZE_SQL]

    executed.clear()
    module["downgrade"]()
    assert executed == []


def test_usage_close_stats_offline_sql_upgrade_and_downgrade() -> None:
    """Offline SQL emits column ANALYZE on upgrade and nothing on downgrade."""
    module = run_path(str(_MIGRATION))

    up_buf = io.StringIO()
    up_ctx = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": up_buf}
    )
    with Operations.context(up_ctx):
        module["upgrade"]()
    assert up_buf.getvalue().strip() == f"{_ANALYZE_SQL};"

    down_buf = io.StringIO()
    down_ctx = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": down_buf}
    )
    with Operations.context(down_ctx):
        module["downgrade"]()
    assert down_buf.getvalue().strip() == ""
