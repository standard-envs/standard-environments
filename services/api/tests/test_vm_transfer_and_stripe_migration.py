"""Structure, constraint and downgrade guards for `20261214_vm_transfer_and_stripe`."""

from __future__ import annotations

from importlib import util as importlib_util
from typing import Any

import alembic.op
import pytest

from ge_api.db.tables import ComputeUsageMeasurement, StripeUsageDelivery
from ge_api.testing import API_ROOT

_MIGRATION = API_ROOT / "migrations" / "versions" / "20261214_vm_transfer_and_stripe.py"


def _load_migration() -> Any:
    """Load the VM transfer and Stripe delivery migration module from disk."""
    spec = importlib_util.spec_from_file_location(
        "m_20261214_vm_transfer_and_stripe", _MIGRATION
    )
    assert spec is not None and spec.loader is not None
    module = importlib_util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_models_define_vm_transfer_columns_and_stripe_xor_source() -> None:
    """Measurement table adds 4 nullable byte cols; Stripe outbox allows transfer."""
    m_cols = ComputeUsageMeasurement.__table__.columns
    for name in (
        "cas_read_bytes",
        "registry_pull_bytes",
        "net_rx_bytes",
        "net_tx_bytes",
    ):
        assert name in m_cols
        assert m_cols[name].nullable is True

    s_cols = StripeUsageDelivery.__table__.columns
    assert s_cols["attempt_id"].nullable is True
    assert "transfer_event_id" in s_cols
    assert s_cols["transfer_event_id"].nullable is True
    assert s_cols["transfer_event_id"].unique is True
    constraint_names = {c.name for c in StripeUsageDelivery.__table__.constraints}
    assert "ck_stripe_usage_deliveries_exactly_one_source" in constraint_names


def test_upgrade_and_downgrade_manage_columns_xor_and_data_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrade adds columns, XOR check and unique key; downgrade guards live data."""
    module = _load_migration()
    added_cols: list[tuple[str, str, bool]] = []
    altered_cols: list[tuple[str, str, bool | None]] = []
    created_checks: list[tuple[str, str, str, bool]] = []
    dropped_constraints: list[tuple[str, str]] = []
    dropped_cols: list[tuple[str, str]] = []
    dropped_indexes: list[tuple[str, str | None, bool]] = []
    executed: list[str] = []
    autocommit_executed: list[str] = []
    in_autocommit = False
    index_valid: bool | None = None

    from contextlib import contextmanager

    class _FakeScalar:
        def scalar(self) -> bool | None:
            return index_valid

    class _FakeBind:
        def execute(self, *_a: Any, **_kw: Any) -> _FakeScalar:
            return _FakeScalar()

    class _FakeCtx:
        as_sql = False

        @contextmanager
        def autocommit_block(self) -> Any:
            nonlocal in_autocommit
            in_autocommit = True
            try:
                yield
            finally:
                in_autocommit = False

    def _exec(sql: str) -> None:
        executed.append(sql)
        if in_autocommit:
            autocommit_executed.append(sql)

    monkeypatch.setattr(alembic.op, "f", lambda name: name)
    monkeypatch.setattr(alembic.op, "get_context", lambda: _FakeCtx())
    monkeypatch.setattr(alembic.op, "get_bind", lambda: _FakeBind())
    monkeypatch.setattr(
        alembic.op,
        "drop_index",
        lambda name, table_name=None, **kw: dropped_indexes.append(
            (name, table_name, bool(kw.get("postgresql_concurrently")))
        ),
    )
    monkeypatch.setattr(
        alembic.op,
        "add_column",
        lambda table, col, **kw: added_cols.append(
            (table, col.name, bool(kw.get("if_not_exists")))
        ),
    )
    monkeypatch.setattr(
        alembic.op,
        "alter_column",
        lambda table, col, **kw: altered_cols.append((table, col, kw.get("nullable"))),
    )
    monkeypatch.setattr(
        alembic.op,
        "create_check_constraint",
        lambda name, table, expr, **kw: created_checks.append(
            (name, table, expr, bool(kw.get("postgresql_not_valid")))
        ),
    )
    monkeypatch.setattr(
        alembic.op,
        "drop_constraint",
        lambda name, table, **_kw: dropped_constraints.append((name, table)),
    )
    monkeypatch.setattr(
        alembic.op,
        "drop_column",
        lambda table, col, **_kw: dropped_cols.append((table, col)),
    )
    monkeypatch.setattr(alembic.op, "execute", _exec)

    module.upgrade()
    assert added_cols == [
        ("compute_usage_measurements", "cas_read_bytes", True),
        ("compute_usage_measurements", "registry_pull_bytes", True),
        ("compute_usage_measurements", "net_rx_bytes", True),
        ("compute_usage_measurements", "net_tx_bytes", True),
        ("stripe_usage_deliveries", "transfer_event_id", True),
    ]
    assert altered_cols == [("stripe_usage_deliveries", "attempt_id", True)]
    upgrade_sql = "\n".join(executed)
    autocommit_sql = "\n".join(autocommit_executed)
    assert (
        "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "
        "uq_stripe_usage_deliveries_transfer_event_id "
        "ON stripe_usage_deliveries (transfer_event_id)" in autocommit_executed
    )
    assert "UNIQUE USING INDEX uq_stripe_usage_deliveries_transfer_event_id" in (
        autocommit_sql
    )
    assert "pg_constraint" in autocommit_sql
    assert "UNIQUE (transfer_event_id)" not in upgrade_sql
    check_map = {name: (table, expr, nv) for name, table, expr, nv in created_checks}
    assert check_map["ck_stripe_usage_deliveries_exactly_one_source"] == (
        "stripe_usage_deliveries",
        "(attempt_id IS NOT NULL) <> (transfer_event_id IS NOT NULL)",
        True,
    )
    for col in (
        "cas_read_bytes",
        "registry_pull_bytes",
        "net_rx_bytes",
        "net_tx_bytes",
    ):
        cname = f"ck_compute_usage_measurements_{col}_non_negative"
        assert check_map[cname] == (
            "compute_usage_measurements",
            f"{col} IS NULL OR {col} >= 0",
            True,
        )
        assert (
            f"ALTER TABLE compute_usage_measurements VALIDATE CONSTRAINT {cname}"
            in autocommit_executed
        )
    assert (
        "ALTER TABLE stripe_usage_deliveries VALIDATE CONSTRAINT "
        "ck_stripe_usage_deliveries_exactly_one_source" in autocommit_executed
    )
    assert dropped_indexes == []

    # An interrupted concurrent index build (indisvalid=False) is dropped
    # concurrently before recreating the unique index.
    index_valid = False
    module.upgrade()
    assert dropped_indexes == [
        (
            "uq_stripe_usage_deliveries_transfer_event_id",
            "stripe_usage_deliveries",
            True,
        )
    ]

    altered_cols.clear()
    executed.clear()
    module.downgrade()
    sql = "\n".join(executed)
    assert "LOCK TABLE compute_usage_measurements, stripe_usage_deliveries" in sql
    assert "transfer_event_id IS NOT NULL" in sql
    assert "cas_read_bytes IS NOT NULL" in sql
    assert altered_cols == [("stripe_usage_deliveries", "attempt_id", False)]
    assert ("stripe_usage_deliveries", "transfer_event_id") in dropped_cols
    for col in (
        "cas_read_bytes",
        "registry_pull_bytes",
        "net_rx_bytes",
        "net_tx_bytes",
    ):
        assert ("compute_usage_measurements", col) in dropped_cols
        assert (
            f"ck_compute_usage_measurements_{col}_non_negative",
            "compute_usage_measurements",
        ) in dropped_constraints
    assert (
        "ck_stripe_usage_deliveries_exactly_one_source",
        "stripe_usage_deliveries",
    ) in dropped_constraints
    assert (
        "uq_stripe_usage_deliveries_transfer_event_id",
        "stripe_usage_deliveries",
    ) in dropped_constraints
    assert "DROP INDEX IF EXISTS uq_stripe_usage_deliveries_transfer_event_id" in sql
