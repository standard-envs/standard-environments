"""The billing migration adds its ledger kinds in its own transaction."""

from pathlib import Path
from runpy import run_path
from unittest.mock import MagicMock

import pytest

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


def test_the_upgrade_adds_both_kinds_in_its_own_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing commits early, so a lock lost to live traffic rolls the whole revision
    back and the migrate runner can replay it."""
    calls = [str(each) for each in _upgrade(monkeypatch).mock_calls]
    added = [each for each in calls if "ALTER TYPE ledger_entry_kind" in each]

    assert len(added) == 2
    for kind in ("starter_grant", "credit_grant"):
        assert len([each for each in added if f"'{kind}'" in each]) == 1
    assert not [each for each in calls if "autocommit_block" in each]
