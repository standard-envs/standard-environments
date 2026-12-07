"""The plugin history projection migration keeps its trigger and backfill contract."""

from __future__ import annotations

from pathlib import Path
from runpy import run_path
from unittest.mock import MagicMock

import pytest

_MIGRATION = (
    Path(__file__).parents[1] / "migrations/versions/20261203_plugin_history_zero.py"
)


def _migration_operations(monkeypatch: pytest.MonkeyPatch, action: str) -> MagicMock:
    """Run one migration direction against a mocked Alembic operation recorder."""
    operation = run_path(str(_MIGRATION))[action]
    operations = MagicMock()
    monkeypatch.setitem(operation.__globals__, "op", operations)
    operation()
    return operations


def _statements(operations: MagicMock) -> list[str]:
    """Return the migration's executed SQL with whitespace normalized."""
    return [
        " ".join(str(call.args[0]).split())
        for call in operations.execute.call_args_list
    ]


def test_migration_installs_history_triggers_before_backfills_and_drops_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both projections follow source writes; downgrade removes their
    dependencies."""
    upgrade = _migration_operations(monkeypatch, "upgrade")
    downgrade = _migration_operations(monkeypatch, "downgrade")
    up = _statements(upgrade)
    down = _statements(downgrade)

    assert len(up) == 3
    trigger_sql, run_backfill, conversation_backfill = up
    assert "CREATE FUNCTION plugin_history_run_sync() RETURNS trigger" in trigger_sql
    assert (
        "CREATE FUNCTION plugin_history_conversation_sync() RETURNS trigger"
        in trigger_sql
    )
    assert (
        "AFTER INSERT OR DELETE OR UPDATE OF analysis_id, producer, agent, owner_only, "
        "target_kind, skill_overlay_id, created_at, status, model ON analyses "
        "FOR EACH ROW EXECUTE FUNCTION plugin_history_run_sync()"
    ) in trigger_sql
    assert (
        "AFTER INSERT OR DELETE OR UPDATE OF session_id, plugin, created_at, "
        "owner_id, status, agent, model, artifacts ON task_qa_sessions "
        "FOR EACH ROW EXECUTE FUNCTION plugin_history_conversation_sync()"
    ) in trigger_sql
    assert trigger_sql.index(
        "CREATE TRIGGER plugin_history_run_sync"
    ) < trigger_sql.index("CREATE TRIGGER plugin_history_conversation_sync")
    assert run_backfill.startswith("INSERT INTO plugin_history_runs SELECT ")
    assert conversation_backfill.startswith(
        "INSERT INTO plugin_history_conversations SELECT "
    )
    assert [call[0] for call in upgrade.mock_calls] == [
        "create_table",
        "create_table",
        "create_index",
        "create_index",
        "execute",
        "execute",
        "execute",
    ]

    assert down == [
        "DROP TRIGGER plugin_history_run_sync ON analyses",
        "DROP TRIGGER plugin_history_conversation_sync ON task_qa_sessions",
        "DROP FUNCTION plugin_history_run_sync()",
        "DROP FUNCTION plugin_history_conversation_sync()",
    ]
    assert [call[0] for call in downgrade.mock_calls] == [
        "execute",
        "execute",
        "execute",
        "execute",
        "drop_table",
        "drop_table",
    ]
    assert [call.args[0] for call in downgrade.drop_table.call_args_list] == [
        "plugin_history_conversations",
        "plugin_history_runs",
    ]


def test_migration_keeps_shared_run_eligibility_and_projection_descriptors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The emitted source selects match the shared run and safe file descriptors."""
    upgrade = _migration_operations(monkeypatch, "upgrade")
    trigger_sql, run_backfill, conversation_backfill = _statements(upgrade)

    run_select = (
        "SELECT a.analysis_id, split_part(a.producer, '@', 1), "
        "to_char(a.created_at AT TIME ZONE 'UTC', "
        '\'YYYY-MM-DD"T"HH24:MI:SS.US"Z"\'), a.target_kind, a.status, '
        "a.producer, a.model FROM analyses a WHERE a.agent IS NOT NULL "
        "AND NOT a.owner_only AND a.target_kind NOT IN ('comparison', 'refinement') "
        "AND a.skill_overlay_id IS NULL "
        "AND a.producer ~ '^[a-z0-9][a-z0-9-]{0,62}@'"
    )
    assert run_select in run_backfill
    assert run_select in trigger_sql
    assert "ON CONFLICT (analysis_id) DO UPDATE SET" in trigger_sql
    assert "IF NOT FOUND THEN DELETE FROM plugin_history_runs h" in trigger_sql
    assert "AND NOT EXISTS ( SELECT a.analysis_id" in trigger_sql

    run_columns = [
        column.name
        for column in upgrade.create_table.call_args_list[0].args[1:]
        if hasattr(column, "name")
    ]
    assert run_columns == [
        "analysis_id",
        "plugin",
        "created_at",
        "target_kind",
        "status",
        "producer",
        "model",
    ]

    conversation_select = (
        "SELECT s.session_id, s.plugin, "
        "to_char(s.created_at AT TIME ZONE 'UTC', "
        '\'YYYY-MM-DD"T"HH24:MI:SS.US"Z"\'), s.owner_id, s.status, '
        "s.agent, s.model, COALESCE((SELECT jsonb_agg(jsonb_build_object( "
        "'index', f.ordinal - 1, 'path', f.item -> 'path', "
        "'format', f.item -> 'format', 'atif_status', f.item -> 'atif_status', "
        "'size_bytes', f.item -> 'size_bytes') ORDER BY f.ordinal) "
        "FROM jsonb_array_elements(CASE "
        "WHEN jsonb_typeof(s.artifacts) = 'array' THEN s.artifacts "
        "ELSE '[]'::jsonb END) WITH ORDINALITY f(item, ordinal)), "
        "'[]'::jsonb) FROM task_qa_sessions s"
    )
    assert conversation_select in conversation_backfill
    assert conversation_select in trigger_sql
    assert "UPDATE task_qa_sessions" not in trigger_sql + conversation_backfill
    assert conversation_backfill.endswith("FROM task_qa_sessions s")
    assert "ON CONFLICT (session_id) DO UPDATE SET" in trigger_sql

    conversation_columns = [
        column.name
        for column in upgrade.create_table.call_args_list[1].args[1:]
        if hasattr(column, "name")
    ]
    assert conversation_columns == [
        "session_id",
        "plugin",
        "created_at",
        "owner_id",
        "status",
        "agent",
        "model",
        "files",
    ]


def test_owner_id_migration_adds_column_and_keeps_four_exclusions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR A adds nullable owner_id, watches submitted_by, and keeps exclusions."""
    migration = (
        Path(__file__).parents[1]
        / "migrations/versions/20261207_plugin_history_runs_owner_id.py"
    )
    up_fn = run_path(str(migration))["upgrade"]
    down_fn = run_path(str(migration))["downgrade"]
    up_ops, down_ops = MagicMock(), MagicMock()
    monkeypatch.setitem(up_fn.__globals__, "op", up_ops)
    monkeypatch.setitem(down_fn.__globals__, "op", down_ops)
    up_fn()
    down_fn()

    added_table, added_col = up_ops.add_column.call_args.args
    assert added_table == "plugin_history_runs"
    assert added_col.name == "owner_id"
    assert added_col.nullable is True

    up_sql = " ".join(_statements(up_ops))
    owner_scoped = (
        "a.owner_only OR a.target_kind = 'refinement' OR a.skill_overlay_id IS NOT NULL"
    )
    assert f"CASE WHEN {owner_scoped} THEN a.submitted_by ELSE NULL END" in up_sql
    assert "AND NOT a.owner_only" in up_sql
    assert "AND a.target_kind NOT IN ('comparison', 'refinement')" in up_sql
    assert "AND a.skill_overlay_id IS NULL" in up_sql
    assert f"AND (NOT ({owner_scoped}) OR a.submitted_by IS NOT NULL)" in up_sql
    assert (
        "CREATE TRIGGER plugin_history_run_sync AFTER INSERT OR DELETE OR UPDATE OF "
        "analysis_id, producer, agent, owner_only, submitted_by, target_kind, "
        "skill_overlay_id, created_at, status, model ON analyses FOR EACH ROW "
        "EXECUTE FUNCTION plugin_history_run_sync()"
    ) in up_sql

    down_sql = " ".join(_statements(down_ops))
    assert "CREATE OR REPLACE FUNCTION plugin_history_run_sync()" in down_sql
    assert "CASE WHEN a.owner_only" not in down_sql
    assert (
        "CREATE TRIGGER plugin_history_run_sync AFTER INSERT OR DELETE OR UPDATE OF "
        "analysis_id, producer, agent, owner_only, target_kind, skill_overlay_id, "
        "created_at, status, model ON analyses FOR EACH ROW "
        "EXECUTE FUNCTION plugin_history_run_sync()"
    ) in down_sql
    down_ops.drop_column.assert_called_once_with("plugin_history_runs", "owner_id")
