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


def test_the_upgrade_adds_the_models_kind_in_its_own_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing commits early, so a lock lost to live traffic rolls the whole revision
    back and the migrate runner can replay it."""
    calls = [str(each) for each in _upgrade(monkeypatch).mock_calls]
    added = [each for each in calls if "ALTER TYPE ledger_entry_kind" in each]

    assert len(added) == 1
    assert f"'{LedgerEntryKind.COMPUTE_CHARGE.value}'" in added[0]
    assert not [each for each in calls if "autocommit_block" in each]


def test_the_triggers_compare_with_the_clock_at_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`now()` is when the transaction began, so a boundary already past by the
    write would pass it; both triggers read `clock_timestamp()` instead."""
    triggers = [
        str(each.args[0])
        for each in _upgrade(monkeypatch).execute.call_args_list
        if "CREATE TRIGGER" in str(each.args[0])
    ]

    assert len(triggers) == 2
    for trigger in triggers:
        assert "NEW.charges_from < clock_timestamp()" in trigger
        assert "now()" not in trigger
