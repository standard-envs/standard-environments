"""The compute charge migration adds what the models name, and the kind on its own."""

from pathlib import Path
from runpy import run_path
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa

from ge_api.db.tables.identity import Organization
from ge_core.models.market import LedgerEntryKind

_MIGRATION = (
    Path(__file__).parents[1] / "migrations/versions/20261212_ledger_compute_charge.py"
)


def _upgrade(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The mocked `op` after the migration's upgrade runs."""
    upgrade = run_path(str(_MIGRATION))["upgrade"]
    operations = MagicMock()
    monkeypatch.setitem(upgrade.__globals__, "op", operations)
    upgrade()
    return operations


def _shape(column: sa.Column) -> tuple[object, ...]:
    """What the database holds for *column*: name, type, time zone and nullability."""
    return (
        column.name,
        type(column.type),
        getattr(column.type, "timezone", None),
        column.nullable,
    )


def test_the_upgrade_adds_the_boundary_as_the_model_maps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A nullable timestamptz, the column `Organization.charges_from` reads."""
    (table, column), _ = _upgrade(monkeypatch).add_column.call_args

    assert table == "organizations"
    assert (
        _shape(column)
        == _shape(Organization.__table__.c.charges_from)
        == ("charges_from", sa.DateTime, True, True)
    )


def test_the_upgrade_adds_the_models_kind_outside_the_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The enum value commits on its own, so a later write in this run can use it."""
    calls = [str(each) for each in _upgrade(monkeypatch).mock_calls]
    added = next(
        i for i, each in enumerate(calls) if "ALTER TYPE ledger_entry_kind" in each
    )

    assert f"'{LedgerEntryKind.COMPUTE_CHARGE.value}'" in calls[added]
    assert "autocommit_block().__enter__" in calls[added - 1]
    assert "autocommit_block().__exit__" in calls[added + 1]
