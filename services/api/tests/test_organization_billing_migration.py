"""The billing migration creates what the models name, and adds its kinds on its own."""

from pathlib import Path
from runpy import run_path
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa

from ge_api.db.base import Base
from ge_api.db.tables.identity import OrganizationBilling, StarterGrant
from ge_core.models.market import LedgerEntryKind

_MIGRATION = (
    Path(__file__).parents[1] / "migrations/versions/20261213_organization_billing.py"
)


def _upgrade(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The mocked `op` after the migration's upgrade runs."""
    upgrade = run_path(str(_MIGRATION))["upgrade"]
    operations = MagicMock()
    operations.f.side_effect = lambda name: name
    monkeypatch.setitem(upgrade.__globals__, "op", operations)
    upgrade()
    return operations


def _shape(column: sa.Column) -> tuple[object, ...]:
    """What the database holds for *column*: name, key, nullability and default."""
    default = column.server_default
    return (
        column.name,
        column.primary_key,
        column.nullable,
        None if default is None else str(getattr(default, "arg", default)),
        sorted(str(key.target_fullname) for key in column.foreign_keys),
    )


@pytest.mark.parametrize(
    "name", [OrganizationBilling.__tablename__, StarterGrant.__tablename__]
)
def test_each_table_is_created_as_its_model_maps_it(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Same columns, keys, nullability, defaults and checks."""
    table = Base.metadata.tables[name]
    created = {
        call.args[0]: call.args[1:]
        for call in _upgrade(monkeypatch).create_table.call_args_list
    }
    items = created[table.name]
    columns = [item for item in items if isinstance(item, sa.Column)]
    checks = {
        item.name: str(item.sqltext)
        for item in items
        if isinstance(item, sa.CheckConstraint)
    }

    assert [_shape(each) for each in columns] == [
        _shape(each) for each in table.columns
    ]
    assert checks == {
        each.name: str(each.sqltext)
        for each in table.constraints
        if isinstance(each, sa.CheckConstraint)
    }


def test_the_upgrade_adds_the_models_kinds_in_its_own_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing commits early, so a lock lost to live traffic rolls the whole revision
    back and the migrate runner can replay it."""
    calls = [str(each) for each in _upgrade(monkeypatch).mock_calls]
    added = [each for each in calls if "ALTER TYPE ledger_entry_kind" in each]

    assert len(added) == 2
    for kind in (LedgerEntryKind.STARTER_GRANT, LedgerEntryKind.CREDIT_GRANT):
        assert len([each for each in added if f"'{kind.value}'" in each]) == 1
    assert not [each for each in calls if "autocommit_block" in each]


def test_the_reversal_index_is_the_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """One reversal per entry, in the database as the model declares it."""
    [index] = [
        each
        for each in Base.metadata.tables["ledger_entries"].indexes
        if each.name == "uq_ledger_entries_reverses_entry_id"
    ]
    [call] = _upgrade(monkeypatch).create_index.call_args_list

    assert call.args == (index.name, "ledger_entries", ["reverses_entry_id"])
    assert call.kwargs["unique"] is index.unique is True
    assert str(call.kwargs["postgresql_where"]) == str(
        index.dialect_options["postgresql"]["where"]
    )
