"""Structure and trigger coverage checks for `20261213_compute_usage_active`."""

from __future__ import annotations

from importlib import util as importlib_util
from pathlib import Path
from typing import Any

import alembic.op
import pytest

from ge_api.db.tables import (
    COMPUTE_USAGE_APPEND_ONLY_TABLES,
    ComputeUsageActive,
    ComputeUsageStart,
)
from ge_api.testing import API_ROOT

_MIGRATION = API_ROOT / "migrations" / "versions" / "20261213_compute_usage_active.py"


def _load_migration() -> Any:
    """Load the migration module directly from disk."""
    spec = importlib_util.spec_from_file_location(
        "m_20261213_compute_usage_active", _MIGRATION
    )
    assert spec is not None and spec.loader is not None
    module = importlib_util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_compute_usage_starts_is_in_append_only_registry() -> None:
    """`compute_usage_starts` is append-only; `compute_usage_active` is mutable."""
    assert "compute_usage_starts" in COMPUTE_USAGE_APPEND_ONLY_TABLES
    assert "compute_usage_active" not in COMPUTE_USAGE_APPEND_ONLY_TABLES
    assert set(ComputeUsageStart.__table__.columns.keys()) == {
        "attempt_id",
        "running_at",
        "recorded_at",
    }
    assert set(ComputeUsageActive.__table__.columns.keys()) == {
        "attempt_id",
        "organization_id",
        "user_id",
        "feature",
        "lane",
        "subject_kind",
        "subject_id",
        "started_at",
        "running_at",
        "charge_micros_per_second",
        "cost_micros_per_second",
    }


def test_upgrade_and_downgrade_install_and_remove_tables_and_triggers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrade creates both tables, 4 triggers, bounded backfill, and ANALYZE;
    downgrade undoes all."""
    module = _load_migration()
    created_tables: list[str] = []
    created_indexes: list[tuple[str, str, list[str]]] = []
    dropped_tables: list[str] = []
    executed: list[str] = []

    monkeypatch.setattr(
        alembic.op,
        "create_table",
        lambda name, *args, **kw: created_tables.append(name),
    )
    monkeypatch.setattr(
        alembic.op,
        "create_index",
        lambda name, table, cols, **kw: created_indexes.append(
            (name, table, list(cols))
        ),
    )
    monkeypatch.setattr(alembic.op, "drop_table", dropped_tables.append)
    monkeypatch.setattr(alembic.op, "execute", executed.append)

    module.upgrade()
    assert created_tables == ["compute_usage_starts", "compute_usage_active"]
    assert created_indexes == [
        ("ix_compute_usage_active_org", "compute_usage_active", ["organization_id"]),
        ("ix_compute_usage_active_user", "compute_usage_active", ["user_id"]),
    ]
    joined = "\n".join(executed)
    assert "CREATE TRIGGER trg_compute_usage_starts_append_only" in joined
    assert "CREATE TRIGGER trg_compute_usage_attempts_active" in joined
    assert "CREATE TRIGGER trg_compute_usage_starts_active" in joined
    assert "CREATE TRIGGER trg_compute_usage_closes_active" in joined
    assert "INSERT INTO compute_usage_active" in joined
    assert "WHERE NOT EXISTS" in joined
    assert "ON CONFLICT (attempt_id) DO NOTHING" in joined
    assert executed[-1] == "ANALYZE compute_usage_active"

    executed.clear()
    module.downgrade()
    dropped = "\n".join(executed)
    assert "DROP TRIGGER IF EXISTS trg_compute_usage_closes_active" in dropped
    assert "DROP TRIGGER IF EXISTS trg_compute_usage_starts_active" in dropped
    assert "DROP TRIGGER IF EXISTS trg_compute_usage_attempts_active" in dropped
    assert "DROP TRIGGER IF EXISTS trg_compute_usage_starts_append_only" in dropped
    assert dropped_tables == ["compute_usage_active", "compute_usage_starts"]
    assert Path(API_ROOT / "migrations" / "HEAD").read_text().strip() == module.revision
