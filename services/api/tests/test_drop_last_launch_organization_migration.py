"""The launch organization column leaves the profile row, and comes back as made."""

from pathlib import Path
from runpy import run_path
from unittest.mock import Mock, call

import pytest
import sqlalchemy as sa

from ge_api.db.tables.identity import AccountProfileRow

_VERSIONS = Path(__file__).parents[1] / "migrations/versions"
_COLUMN = "last_launch_organization_id"


def _operations(name: str, direction: str, monkeypatch: pytest.MonkeyPatch) -> Mock:
    """The mocked `op` after the migration *name* runs *direction*."""
    migration = run_path(str(_VERSIONS / name))
    operations = Mock()
    monkeypatch.setitem(migration[direction].__globals__, "op", operations)
    migration[direction]()
    return operations


def _shape(column: sa.Column) -> tuple[object, ...]:
    """What the database holds for *column*: name, type, nullability and its keys."""
    keys = {
        (key.target_fullname, key.name, key.ondelete) for key in column.foreign_keys
    }
    return column.name, type(column.type), column.nullable, keys


def test_the_upgrade_drops_only_the_column(monkeypatch: pytest.MonkeyPatch) -> None:
    """One drop of the column, which takes its foreign key with it."""
    operations = _operations(
        "20261211_drop_last_launch_organization.py", "upgrade", monkeypatch
    )
    assert operations.mock_calls == [call.drop_column("account_profile_rows", _COLUMN)]


def test_the_downgrade_adds_the_column_back_as_it_was_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The re-added column matches the creating migration's, set-null key included."""
    made = _operations("20261207_last_launch_organization.py", "upgrade", monkeypatch)
    restored = _operations(
        "20261211_drop_last_launch_organization.py", "downgrade", monkeypatch
    )
    assert len(restored.mock_calls) == 1
    (table, column), _ = restored.add_column.call_args
    (made_table, made_column), _ = made.add_column.call_args
    assert table == made_table == "account_profile_rows"
    assert (
        _shape(column)
        == _shape(made_column)
        == (
            _COLUMN,
            sa.Uuid,
            True,
            {
                (
                    "organizations.organization_id",
                    "fk_account_profile_rows_last_launch_organization",
                    "SET NULL",
                )
            },
        )
    )


def test_the_profile_row_model_has_no_launch_organization() -> None:
    """The model no longer maps the dropped column."""
    assert _COLUMN not in AccountProfileRow.__table__.c
