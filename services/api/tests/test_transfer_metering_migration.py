"""Structure, trigger and safety checks for `20261214_transfer_metering`."""

from __future__ import annotations

from importlib import util as importlib_util
from typing import Any

import alembic.op
import pytest

from ge_api.db.tables import (
    COMPUTE_USAGE_APPEND_ONLY_TABLES,
    TransferLedgerWatermark,
    TransferUsageEvent,
)
from ge_api.testing import API_ROOT
from ge_core.models.market import LedgerEntryKind

_MIGRATION = API_ROOT / "migrations" / "versions" / "20261214_transfer_metering.py"


def _load_migration() -> Any:
    """Load the transfer metering migration module from disk."""
    spec = importlib_util.spec_from_file_location(
        "m_20261214_transfer_metering", _MIGRATION
    )
    assert spec is not None and spec.loader is not None
    module = importlib_util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_transfer_models_match_append_only_registry_and_columns() -> None:
    """`transfer_usage_events` is append-only; watermarks table is mutable."""
    assert "transfer_usage_events" in COMPUTE_USAGE_APPEND_ONLY_TABLES
    assert "transfer_ledger_watermarks" not in COMPUTE_USAGE_APPEND_ONLY_TABLES
    assert set(TransferUsageEvent.__table__.columns.keys()) == {
        "event_id",
        "event_key",
        "user_id",
        "organization_id",
        "feature",
        "direction",
        "transfer_kind",
        "subject_kind",
        "subject_id",
        "bytes",
        "region",
        "cost_micros_per_gib",
        "charge_micros_per_gib",
        "cost_micros",
        "charge_micros",
        "payer",
        "occurred_at",
        "recorded_at",
    }
    assert set(TransferLedgerWatermark.__table__.columns.keys()) == {
        "organization_id",
        "unposted_micros",
        "updated_at",
    }
    assert LedgerEntryKind.TRANSFER_CHARGE.value == "transfer_charge"


def test_upgrade_and_downgrade_manage_enum_tables_indexes_and_triggers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrade adds enum in-tx, tables and triggers; downgrade guards live data."""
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
    monkeypatch.setattr(alembic.op, "f", lambda name: name)
    monkeypatch.setattr(alembic.op, "drop_table", dropped_tables.append)
    monkeypatch.setattr(alembic.op, "execute", executed.append)

    module.upgrade()
    assert created_tables == ["transfer_usage_events", "transfer_ledger_watermarks"]
    assert created_indexes == [
        (
            "ix_transfer_usage_events_org_occurred",
            "transfer_usage_events",
            ["organization_id", "occurred_at"],
        ),
        (
            "ix_transfer_usage_events_user_occurred",
            "transfer_usage_events",
            ["user_id", "occurred_at"],
        ),
        (
            "ix_transfer_usage_events_occurred",
            "transfer_usage_events",
            ["occurred_at"],
        ),
    ]
    joined = "\n".join(executed)
    assert (
        "ALTER TYPE ledger_entry_kind ADD VALUE IF NOT EXISTS 'transfer_charge'"
        in joined
    )
    assert "CREATE TRIGGER trg_transfer_usage_events_append_only" in joined
    assert "CREATE TRIGGER compute_usage_view_ask" in joined
    assert "America/Los_Angeles" in joined

    executed.clear()
    module.downgrade()
    dropped = "\n".join(executed)
    assert "LOCK TABLE transfer_usage_events, transfer_ledger_watermarks" in dropped
    assert "kind::text = 'transfer_charge'" in dropped
    assert "DROP TRIGGER IF EXISTS compute_usage_view_ask" in dropped
    assert "DROP TRIGGER IF EXISTS trg_transfer_usage_events_append_only" in dropped
    assert dropped_tables == ["transfer_ledger_watermarks", "transfer_usage_events"]
