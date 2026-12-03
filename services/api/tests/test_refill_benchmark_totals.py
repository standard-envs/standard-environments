"""STA-155's migration drops the benchmark totals the builds would first fold, so the
start pass stores them again from current evidence; dataset rows stay."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import MagicMock, patch

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261203_refill_benchmark_totals.py"
)


def _executed(step: str) -> list[str]:
    """The SQL the migration's *step* (upgrade or downgrade) executes."""
    spec = spec_from_file_location("refill_benchmark_totals", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    op = MagicMock()
    with patch.object(module, "op", op):
        getattr(module, step)()
    return [call.args[0] for call in op.execute.call_args_list]


def test_the_upgrade_drops_only_benchmark_totals() -> None:
    """Rows stored before the holders fix or the access triggers go, so the start pass
    stores each benchmark whole; dataset owners and creators keep theirs."""
    assert _executed("upgrade") == [
        "DELETE FROM leaderboard_task_totals WHERE owner_kind = 'benchmark'"
    ]


def test_the_downgrade_restores_nothing() -> None:
    """The older code folds no totals, and its start pass stores the rows again."""
    assert _executed("downgrade") == []
