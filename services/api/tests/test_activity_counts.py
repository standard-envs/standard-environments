"""Unit tests for owner-only Activity Zero projections, fold/prune, and migration."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables.activity import (
    ActivityInFlightCount,
    ActivityInFlightDelta,
    ActivityLaunchBucket,
)
from ge_api.services.activity import (
    ACTIVITY_WINDOW_DAYS,
    PLUGIN_USE_SOURCES,
    InFlight,
    maintain_activity_counts,
    read_activity,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = (
    REPO_ROOT / "services/api/migrations/versions/20261202_activity_counts.py"
)
PUBLICATION_PATH = REPO_ROOT / "services/zero/publication.json"


def _load_migration():
    """Load `20261202_activity_counts.py` as a module for offline op inspection."""
    spec = importlib.util.spec_from_file_location(
        "mig_20261202_activity_counts", MIGRATION_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_maintain_activity_counts_idle_runs_one_read_only() -> None:
    """Idle ticks short-circuit on the single existence check without writing."""
    session = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    session.execute = AsyncMock()
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)

    changed = await maintain_activity_counts(session, now=now)

    assert changed == 0
    assert session.scalar.await_count == 1
    assert session.execute.await_count == 0
    stmt = session.scalar.await_args_list[0].args[0]
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "activity_in_flight_deltas" in compiled
    assert "activity_launch_buckets" in compiled
    assert "bucket_at <" in compiled


@pytest.mark.asyncio
async def test_maintain_activity_counts_folds_deltas_and_prunes_past_30d() -> None:
    """Dirty ticks fold deltas, purge <=0 count rows, and prune >30d launch buckets."""
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=[1, 4])
    session.execute = AsyncMock(
        side_effect=[SimpleNamespace(rowcount=1), SimpleNamespace(rowcount=3)]
    )
    now = datetime(2026, 12, 2, 12, 0, 0, 123000, tzinfo=UTC)

    changed = await maintain_activity_counts(session, now=now)

    assert changed == 7
    assert session.scalar.await_count == 2
    fold_stmt = session.scalar.await_args_list[1].args[0]
    fold_sql = str(fold_stmt.text)
    assert "DELETE FROM activity_in_flight_deltas" in fold_sql
    assert "ON CONFLICT (source_table, source, name, status)" in fold_sql
    assert ":owner_key" in fold_sql
    assert fold_stmt.compile().params["owner_key"] == "audience:owner"

    assert session.execute.await_count == 2
    zero_clean_stmt = session.execute.await_args_list[0].args[0]
    assert "DELETE FROM activity_in_flight_counts" in str(
        zero_clean_stmt.compile(dialect=postgresql.dialect())
    )
    assert "count <= " in str(zero_clean_stmt.compile(dialect=postgresql.dialect()))

    delete_stmt = session.execute.await_args_list[1].args[0]
    compiled = delete_stmt.compile(dialect=postgresql.dialect())
    assert "DELETE FROM activity_launch_buckets" in str(compiled)
    assert compiled.params["bucket_at_1"] == now - timedelta(days=ACTIVITY_WINDOW_DAYS)


@pytest.mark.asyncio
async def test_maintain_activity_counts_prunes_when_zero_deltas_folded() -> None:
    """Expired launch buckets are still pruned when pending delta count is zero."""
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=[1, 0])
    session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=2))
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)

    changed = await maintain_activity_counts(session, now=now)

    assert changed == 2
    assert session.scalar.await_count == 2
    assert session.execute.await_count == 1
    delete_stmt = session.execute.await_args_list[0].args[0]
    compiled = delete_stmt.compile(dialect=postgresql.dialect())
    assert "DELETE FROM activity_launch_buckets" in str(compiled)
    assert compiled.params["bucket_at_1"] == now - timedelta(days=ACTIVITY_WINDOW_DAYS)


def test_migration_triggers_cover_activity_sources_and_downgrade_cleanly() -> None:
    """Migration wires every activity source table, uses 1ms buckets, and downgrades."""
    # Review note (2026-12-02, STA-220): CLAUDE.md Tests rule 5 / STA-107 forbids
    # PostgreSQL DB fixtures in committed unit tests; real trigger execution and parity
    # were verified directly against Postgres 18.6 on a throwaway DB prior to push.
    mig = _load_migration()
    fake_op = MagicMock()

    with patch.object(mig, "op", fake_op):
        mig.upgrade()
        mig.downgrade()

    created_tables = [call.args[0] for call in fake_op.create_table.call_args_list]
    assert created_tables == [
        "activity_in_flight_counts",
        "activity_in_flight_deltas",
        "activity_launch_buckets",
    ]
    fake_op.create_index.assert_called_once_with(
        "ix_activity_launch_buckets_bucket_at",
        "activity_launch_buckets",
        ["bucket_at"],
    )

    executed_sql = [call.args[0] for call in fake_op.execute.call_args_list]
    trigger_tables = {table for table, _, _ in mig._TRIGGERS}
    expected_tables = {"job_submissions"} | {
        src.created.class_.__tablename__
        for src in PLUGIN_USE_SOURCES  # type: ignore[union-attr]
    }
    assert trigger_tables == expected_tables
    assert any("date_trunc('milliseconds'" in sql for sql in executed_sql)
    assert any("'audience:owner'" in sql for sql in executed_sql)
    assert mig._BACKFILL_IN_FLIGHT in executed_sql
    assert mig._BACKFILL_LAUNCHES in executed_sql
    for table, name, _ in mig._TRIGGERS:
        assert f"DROP TRIGGER {name} ON {table}" in executed_sql

    dropped_tables = [call.args[0] for call in fake_op.drop_table.call_args_list]
    assert dropped_tables == list(reversed(created_tables))


def test_zero_publication_publishes_all_activity_projection_columns() -> None:
    """Every Activity projection column is listed in Zero publication.json."""
    publication = json.loads(PUBLICATION_PATH.read_text(encoding="utf-8"))
    by_table = {
        entry["table"]: set(entry["columns"]) for entry in publication["tables"]
    }
    models = (ActivityInFlightCount, ActivityInFlightDelta, ActivityLaunchBucket)
    for model in models:
        table_name = model.__tablename__
        assert table_name in by_table
        model_cols = {col.name for col in model.__table__.columns}
        assert model_cols <= by_table[table_name]


@pytest.mark.asyncio
async def test_read_activity_merges_overlapping_in_flight_plugins() -> None:
    """`read_activity` aggregates `(source, name, status)` consistently with Zero."""
    session = MagicMock()
    session.execute = AsyncMock(
        side_effect=[
            [],  # job_submissions
            [("shared-plugin", "queued", 2)],  # analyses in_flight
            [],  # analyses launches
            [("shared-plugin", "queued", 3)],  # task_qa_sessions in_flight
            [],  # task_qa_sessions launches
            [],  # skill2env_generations launches
        ]
    )

    result = await read_activity(session, datetime(2026, 12, 1, tzinfo=UTC))

    assert result.in_flight == [InFlight("plugins", "shared-plugin", "queued", 5)]
    assert result.oldest_launch_at is None


@pytest.mark.asyncio
async def test_read_activity_aggregates_grouped_jobs_and_tracks_oldest_launch() -> None:
    """`read_activity` returns grouped jobs in flight and earliest launch timestamp."""
    session = MagicMock()
    older = datetime(2026, 11, 20, 8, 30, 0, 123000, tzinfo=UTC)
    newer = datetime(2026, 12, 1, 14, 0, 0, tzinfo=UTC)
    newest = datetime(2026, 12, 2, 9, 0, 0, tzinfo=UTC)
    session.execute = AsyncMock(
        side_effect=[
            [("harbor_run", "running", 4), ("modal_run", "pending", 1)],
            [],  # analyses in_flight
            [("run-analysis", "user_amy", 2, older)],  # analyses launches (oldest)
            [],  # task_qa_sessions in_flight
            [("task-qa", "user_bob", 1, newer)],  # task_qa launches (newer)
            [("skill-gen", "user_amy", 1, newest)],  # skill2env launches (newest)
        ]
    )

    result = await read_activity(session, datetime(2026, 11, 1, tzinfo=UTC))

    assert result.in_flight == [
        InFlight("jobs", "harbor_run", "running", 4),
        InFlight("jobs", "modal_run", "pending", 1),
    ]
    assert result.oldest_launch_at == older

    sqls = [
        str(call.args[0].compile(dialect=postgresql.dialect())).lower()
        for call in session.execute.await_args_list
    ]
    job_sqls = [sql for sql in sqls if "from job_submissions" in sql]
    assert len(job_sqls) == 1
    assert "group by job_submissions.kind, job_submissions.status" in job_sqls[0]
    launch_sqls = [sql for sql in sqls if "min(" in sql]
    assert len(launch_sqls) == len(PLUGIN_USE_SOURCES)
    for src in PLUGIN_USE_SOURCES:
        table = src.created.class_.__tablename__  # type: ignore[union-attr]
        matching = [sql for sql in launch_sqls if f"from {table}" in sql]
        assert len(matching) == 1
        assert "created_at)" in matching[0]
        assert "created_at >=" in matching[0]
        assert "group by" in matching[0]
