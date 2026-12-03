"""The stored campaign keys' SQL, held equal to the copy its migration installed."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from ge_api.services.campaign_keys import campaign_key_sql

#: The migration that installed these functions and triggers, as a frozen copy.
MIGRATION = Path(__file__).parents[1] / "migrations/versions/20261130_campaign_keys.py"


def test_the_installed_functions_and_triggers_are_the_ones_this_module_states() -> None:
    """Migration 20261130_campaign_keys.py (d2f7a9c4e6b1) runs these statements, then
    its backfill; a later migration replacing them moves this comparison to that one."""
    spec = importlib.util.spec_from_file_location(MIGRATION.stem, MIGRATION)
    assert spec is not None and spec.loader is not None
    migration: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    migration.op = MagicMock()

    migration.upgrade()

    ran = [call.args[0] for call in migration.op.execute.call_args_list]
    stated = list(campaign_key_sql())
    assert ran[: len(stated)] == stated
    assert ran[len(stated) :] == [migration.BACKFILL]


def test_the_migration_names_the_test_that_holds_its_copy_equal() -> None:
    """A reader of the frozen copy finds its guard by the name the migration gives."""
    guard = test_the_installed_functions_and_triggers_are_the_ones_this_module_states
    assert f"`{guard.__name__}`" in MIGRATION.read_text()
