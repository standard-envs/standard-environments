"""STA-155's migration adds `writer_version`: every existing row and every row an older
pod writes takes 1, which `stored_owners` reads as unstored; nothing is deleted."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import MagicMock, patch

import sqlalchemy as sa

from ge_api.db.tables import LeaderboardTaskTotals

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261203_leaderboard_totals_writer_version.py"
)


def _ran(step: str) -> MagicMock:
    """The `op` the migration's *step* (upgrade or downgrade) called."""
    spec = spec_from_file_location("leaderboard_totals_writer_version", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    op = MagicMock()
    with patch.object(module, "op", op):
        getattr(module, step)()
    return op


def test_the_upgrade_gives_every_row_the_older_writers_version():
    """The column's default, the model's, fills existing rows and older pods' writes, so
    the start pass stores every owner whole; no row is deleted."""
    op = _ran("upgrade")

    (table, column), _ = op.add_column.call_args
    model = LeaderboardTaskTotals.__table__.c.writer_version
    assert table == "leaderboard_task_totals"
    assert column.name == "writer_version"
    assert isinstance(column.type, sa.SmallInteger) and column.nullable is False
    assert column.server_default.arg == model.server_default.arg == "1"
    op.execute.assert_not_called()


def test_the_downgrade_drops_the_column():
    """The older code names no writer version, so the downgrade drops it."""
    op = _ran("downgrade")

    op.drop_column.assert_called_once_with("leaderboard_task_totals", "writer_version")
