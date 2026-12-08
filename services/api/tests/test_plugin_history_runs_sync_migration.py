"""The plugin_history_runs sync migration drops the prior four exclusions, populates
owner_id, repairs private-source comparisons on analyses, and reverses on downgrade."""

from __future__ import annotations

from pathlib import Path
from runpy import run_path
from unittest.mock import MagicMock

import pytest

_MIGRATION = (
    Path(__file__).parents[1]
    / "migrations/versions/20261207_plugin_history_runs_sync.py"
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


def test_migration_updates_trigger_repairs_comparisons_and_backfills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrade replaces the 8-column trigger in place (watching submitted_by), repairs
    private-source comparisons on analyses, then backfills via the trigger SELECT."""
    upgrade = _migration_operations(monkeypatch, "upgrade")
    up = _statements(upgrade)

    assert len(up) == 3
    trigger_sql, repair_sql, backfill_sql = up

    assert (
        "CREATE OR REPLACE FUNCTION plugin_history_run_sync() RETURNS trigger"
        in trigger_sql
    )
    assert "CREATE OR REPLACE TRIGGER plugin_history_run_sync" in trigger_sql
    assert "DROP TRIGGER" not in trigger_sql
    assert (
        "AFTER INSERT OR DELETE OR UPDATE OF analysis_id, producer, agent, owner_only, "
        "target_kind, skill_overlay_id, submitted_by, created_at, status, model "
        "ON analyses FOR EACH ROW EXECUTE FUNCTION plugin_history_run_sync()"
    ) in trigger_sql
    assert "NOT a.owner_only" not in trigger_sql
    assert "target_kind NOT IN ('comparison', 'refinement')" not in trigger_sql
    assert "a.skill_overlay_id IS NULL" not in trigger_sql
    assert (
        "CASE WHEN a.owner_only OR a.target_kind = 'refinement' "
        "OR a.skill_overlay_id IS NOT NULL THEN a.submitted_by ELSE NULL END"
    ) in trigger_sql
    assert (
        "AND ( NOT (a.owner_only OR a.target_kind = 'refinement' "
        "OR a.skill_overlay_id IS NOT NULL) OR a.submitted_by IS NOT NULL )"
    ) in trigger_sql
    assert "IF NOT FOUND THEN DELETE FROM plugin_history_runs h" in trigger_sql

    assert repair_sql.startswith("UPDATE analyses a SET owner_only = TRUE WHERE")
    assert "a.target_kind = 'comparison'" in repair_sql
    assert "AND NOT a.owner_only" in repair_sql
    assert (
        "FROM analysis_sources src JOIN analyses s "
        "ON s.analysis_id = src.source_analysis_id" in repair_sql
    )

    assert backfill_sql.startswith(
        "INSERT INTO plugin_history_runs (analysis_id, plugin, created_at, "
        "target_kind, status, producer, model, owner_id) SELECT "
    )
    assert "analysis_sources" not in backfill_sql
    assert "ON CONFLICT (analysis_id) DO UPDATE SET" in backfill_sql


def test_downgrade_restores_previous_trigger_and_prunes_private_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Downgrade replaces the trigger with the previous four-exclusion version and
    drops non-shared rows."""
    downgrade = _migration_operations(monkeypatch, "downgrade")
    down = _statements(downgrade)

    assert len(down) == 2
    trigger_sql, prune_sql = down

    assert (
        "CREATE OR REPLACE FUNCTION plugin_history_run_sync() RETURNS trigger"
        in trigger_sql
    )
    assert "CREATE OR REPLACE TRIGGER plugin_history_run_sync" in trigger_sql
    assert "DROP TRIGGER" not in trigger_sql
    assert (
        "AFTER INSERT OR DELETE OR UPDATE OF analysis_id, producer, agent, owner_only, "
        "target_kind, skill_overlay_id, created_at, status, model ON analyses "
        "FOR EACH ROW EXECUTE FUNCTION plugin_history_run_sync()"
    ) in trigger_sql
    assert "submitted_by" not in trigger_sql
    assert "AND NOT a.owner_only" in trigger_sql
    assert "AND a.target_kind NOT IN ('comparison', 'refinement')" in trigger_sql
    assert "AND a.skill_overlay_id IS NULL" in trigger_sql
    assert prune_sql.startswith("DELETE FROM plugin_history_runs h WHERE")
    assert "h.owner_id IS NOT NULL" in prune_sql
