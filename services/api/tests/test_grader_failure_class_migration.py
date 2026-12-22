"""The failure-class CHECK swap scans the table only after its lock is released."""

import importlib.util
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest


def _load_migration():
    """Load the grader failure class migration module directly."""
    path = (
        Path(__file__).parents[1]
        / "migrations/versions/20261222_grader_failure_class.py"
    )
    spec = importlib.util.spec_from_file_location("grader_failure_class", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_each_direction_adds_the_check_unvalidated_and_validates_it_after(
    direction: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A validated add would scan every outcome under the swap's exclusive lock."""
    module = _load_migration()
    events: list[str] = []

    @contextmanager
    def released():
        """The autocommit block: its entry commits, releasing the swap's lock."""
        events.append("commit")
        yield

    operations = MagicMock()
    operations.f.side_effect = lambda name: name
    operations.get_context.return_value.autocommit_block.side_effect = released
    operations.create_check_constraint.side_effect = lambda *_, **options: (
        events.append(f"add not_valid={options.get('postgresql_not_valid', False)}")
    )
    operations.execute.side_effect = lambda sql: (
        events.append("validate") if "VALIDATE CONSTRAINT" in sql else None
    )
    monkeypatch.setattr(module, "op", operations)

    getattr(module, direction)()

    assert events == ["add not_valid=True", "commit", "validate"]
