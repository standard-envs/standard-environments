"""Unit tests for the per-run-group freshness registry, frozen migration DDL parity,
and private schema invariants (no database)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    RunGroupRevision,
    RunGroupRevisionMarker,
    RunGroupRevisionPending,
    StoredBenchmarkRounds,
)
from ge_api.services.run_group_freshness import (
    FRESHNESS_SOURCES,
    freshness_downgrade_sql,
    freshness_sql,
    rounds_coverage_statement,
)
from ge_api.services.run_group_membership import MEMBERSHIP_TABLES

#: The additive migration installing run-group freshness counters and triggers.
MIGRATION = (
    Path(__file__).parents[1]
    / "migrations/versions/20261216_run_group_freshness_counter.py"
)


def _load_migration(path: Path) -> Any:
    """Import one Alembic migration module directly from disk."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    migration: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_freshness_registry_uses_shared_membership_tables_and_pass3_invariants() -> (
    None
):
    """Registry covers `trial_outcomes` and every `MEMBERSHIP_TABLES` arm with
    transition tables, no `UPDATE OF`, `SET jit = off`, and pass-3 ordered settle."""
    membership_names = tuple(table.__tablename__ for table in MEMBERSHIP_TABLES)
    assert membership_names == ("run_group_jobs", "run_group_attempt_executions")

    source_tables = tuple(source.table for source in FRESHNESS_SOURCES)
    assert source_tables == ("trial_outcomes", *membership_names)

    statements = freshness_sql()
    combined = "\n".join(statements)

    for table in source_tables:
        assert f"AFTER INSERT ON {table}" in combined
        assert f"AFTER UPDATE ON {table}" in combined
        assert (
            f"ALTER FUNCTION run_group_revision_{table}() SET jit = off" in statements
        )
        assert f"AFTER DELETE ON {table}" not in combined

    # PostgreSQL forbids UPDATE OF with transition tables; diff uses EXCEPT instead.
    assert "UPDATE OF" not in combined
    assert "REFERENCING NEW TABLE AS rgr_new_rows" in combined
    assert "REFERENCING OLD TABLE AS rgr_old_rows NEW TABLE AS rgr_new_rows" in combined
    assert "EXCEPT" in combined
    assert "pg_current_xact_id()" in combined

    # Pass-3 marker trigger advances 1 -> 2 -> 3 and settles in ascending UUID order.
    assert "DEFERRABLE INITIALLY DEFERRED" in combined
    assert "ON run_group_revision_markers" in combined
    assert "ALTER FUNCTION settle_run_group_revisions() SET jit = off" in statements
    assert "ORDER BY group_id" in combined
    assert "ON CONFLICT (group_id) DO UPDATE" in combined
    # Never invoke wave-1, wave-2, or wave-4 drains from pass-3 triggers.
    for forbidden in (
        "settle_campaign_keys",
        "settle_stored_dataset_rounds",
        "campaign_viewers",
        "analyze_board_parts",
    ):
        assert forbidden not in combined


def test_migration_matches_freshness_registry_sql() -> None:
    """Migration `20261216_run_group_freshness_counter.py` executes the exact frozen
    DDL from `run_group_freshness.py` on upgrade and drops every object on downgrade."""
    migration = _load_migration(MIGRATION)

    migration.op = MagicMock()
    migration.upgrade()
    ran_up = [call.args[0] for call in migration.op.execute.call_args_list]
    assert ran_up == list(freshness_sql())

    created_tables = [call.args[0] for call in migration.op.create_table.call_args_list]
    assert created_tables == [
        "run_group_revisions",
        "run_group_revision_pending",
        "run_group_revision_markers",
    ]
    added_cols = [
        (call.args[0], call.args[1].name)
        for call in migration.op.add_column.call_args_list
    ]
    assert added_cols == [
        ("stored_benchmark_rounds", "generation"),
        ("stored_benchmark_rounds", "coverage_group_ids"),
        ("stored_benchmark_rounds", "coverage_group_revisions"),
        ("stored_benchmark_rounds", "coverage_omissions"),
    ]

    migration.op = MagicMock()
    migration.downgrade()
    ran_down = [call.args[0] for call in migration.op.execute.call_args_list]
    assert ran_down == list(freshness_downgrade_sql())

    dropped_tables = [call.args[0] for call in migration.op.drop_table.call_args_list]
    assert dropped_tables == [
        "run_group_revision_markers",
        "run_group_revision_pending",
        "run_group_revisions",
    ]
    dropped_cols = [
        (call.args[0], call.args[1]) for call in migration.op.drop_column.call_args_list
    ]
    assert dropped_cols == [
        ("stored_benchmark_rounds", "coverage_omissions"),
        ("stored_benchmark_rounds", "coverage_group_revisions"),
        ("stored_benchmark_rounds", "coverage_group_ids"),
        ("stored_benchmark_rounds", "generation"),
    ]


def test_private_freshness_models_are_fk_free_and_coverage_columns_deferred() -> None:
    """Revision, pending, and marker tables hold no foreign keys; private coverage
    columns on `StoredBenchmarkRounds` are deferred and `generation` is identity."""
    for model in (RunGroupRevision, RunGroupRevisionPending, RunGroupRevisionMarker):
        assert not model.__table__.foreign_keys

    mapper = StoredBenchmarkRounds.__mapper__
    assert mapper.column_attrs["generation"].deferred is False
    assert StoredBenchmarkRounds.__table__.c.generation.identity is not None
    assert StoredBenchmarkRounds.__table__.c.generation.identity.always is True
    assert StoredBenchmarkRounds.__table__.c.generation.identity.cycle is False
    for col in (
        "coverage_group_ids",
        "coverage_group_revisions",
        "coverage_omissions",
    ):
        assert mapper.column_attrs[col].deferred is True
        assert StoredBenchmarkRounds.__table__.c[col].nullable is True


def test_rounds_coverage_statement_reads_both_membership_arms_unfiltered() -> None:
    """Single-statement coverage capture joins all benchmark groups with both
    membership arms, revisions, and qualifying outcomes with no viewer filter."""
    stmt = rounds_coverage_statement(uuid4(), [uuid4()])
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    for table in MEMBERSHIP_TABLES:
        assert table.__tablename__ in compiled
    assert "run_group_revisions" in compiled
    assert "trial_outcomes" in compiled
    assert "owner_only" not in compiled
    assert "purged_at" not in compiled
    assert list(stmt.selected_columns.keys()) == [
        "group_id",
        "revision",
        "omission_trial_ids",
    ]


def test_stored_rounds_write_defaults_coverage_fields_to_none_for_unknown() -> None:
    """Omitting coverage fields on `StoredRoundsWrite` leaves them `None` (unknown),
    never empty `[]`/`{}` which STA-868B would treat as known-clean."""
    from ge_api.services.custom_benchmark_run_scores import StoredRoundsWrite

    written = StoredRoundsWrite(
        sources=[],
        unattributed=[],
        trial_ids=[],
        run_group_ids=[],
        named_run_group_ids=[],
        task_ids=[],
        page_trial_ids=[],
    )
    assert written.coverage_group_ids is None
    assert written.coverage_group_revisions is None
    assert written.coverage_omissions is None
