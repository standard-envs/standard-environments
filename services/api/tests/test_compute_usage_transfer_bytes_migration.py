"""The Batch measurement migration keeps the four observed byte counters."""

import importlib.util
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock

from sqlalchemy import BigInteger, CheckConstraint, Table

from ge_api.db.tables import ComputeUsageMeasurement

EXPECTED = {"cas_read_bytes", "registry_pull_bytes", "net_rx_bytes", "net_tx_bytes"}


def _load_migration():
    """Load the Batch transfer measurement migration module directly."""
    path = (
        Path(__file__).parents[1]
        / "migrations/versions/20261219_batch_transfer_measurements.py"
    )
    spec = importlib.util.spec_from_file_location("batch_transfer_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_upgrade_adds_nullable_bytes_and_validates_checks(monkeypatch) -> None:
    """An upgrade creates each byte column and validates its nonnegative check."""
    module = _load_migration()
    operations = MagicMock()
    operations.f.side_effect = lambda name: name
    operations.get_context.return_value.autocommit_block.return_value = nullcontext()
    monkeypatch.setattr(module, "op", operations)

    module.upgrade()

    columns = [call.args[1] for call in operations.add_column.call_args_list]
    assert {column.name for column in columns} == EXPECTED
    assert all(
        column.nullable and isinstance(column.type, BigInteger) for column in columns
    )
    checks = operations.create_check_constraint.call_args_list
    assert {call.args[0] for call in checks} == {
        f"ck_compute_usage_measurements_{column}_non_negative" for column in EXPECTED
    }
    assert all(call.kwargs["postgresql_not_valid"] is True for call in checks)
    validated = [
        call.args[0]
        for call in operations.execute.call_args_list
        if "VALIDATE CONSTRAINT" in call.args[0]
    ]
    assert len(validated) == 4
    assert all(
        any(column in statement for statement in validated) for column in EXPECTED
    )


def test_downgrade_locks_guards_populated_rows_and_drops_columns(monkeypatch) -> None:
    """Downgrade locks the table, guards populated byte rows, and drops columns."""
    module = _load_migration()
    operations = MagicMock()
    operations.f.side_effect = lambda name: name
    monkeypatch.setattr(module, "op", operations)

    module.downgrade()

    executed = [call.args[0] for call in operations.execute.call_args_list]
    assert any("ACCESS EXCLUSIVE MODE" in sql for sql in executed)
    guard = next(sql for sql in executed if "IF EXISTS" in sql)
    assert all(f"{column} IS NOT NULL" in guard for column in EXPECTED)
    assert "RAISE EXCEPTION" in guard
    dropped_checks = {
        call.args[0] for call in operations.drop_constraint.call_args_list
    }
    assert dropped_checks == {
        f"ck_compute_usage_measurements_{column}_non_negative" for column in EXPECTED
    }
    dropped_columns = {call.args[1] for call in operations.drop_column.call_args_list}
    assert dropped_columns == EXPECTED


def test_orm_measurement_columns_and_checks_match_migration() -> None:
    """ComputeUsageMeasurement defines the four BigInteger columns and checks."""
    table = ComputeUsageMeasurement.__table__
    assert isinstance(table, Table)
    for column_name in EXPECTED:
        column = table.c[column_name]
        assert column.nullable is True
        assert isinstance(column.type, BigInteger)
    check_names = {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }
    for column_name in EXPECTED:
        assert any(
            isinstance(name, str) and f"{column_name}_non_negative" in name
            for name in check_names
        )
