"""The workflow session format is an additive, reversible schema change."""

import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from ge_api.db.tables import TraceSession
from ge_api.testing import API_ROOT


def test_stream_format_is_nullable_text_without_a_default() -> None:
    """Legacy rows and writers may omit the format."""
    column = TraceSession.__table__.c.stream_format
    assert isinstance(column.type, sa.Text)
    assert column.nullable
    assert column.default is None
    assert column.server_default is None


def test_stream_format_migration_adds_and_drops_column(monkeypatch) -> None:
    """The migration changes only the named column on trace_sessions."""
    from alembic import op

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    revision = ScriptDirectory.from_config(config).get_revision("b92f7c61a504")
    assert revision is not None
    assert revision.down_revision == "e38f2a6c91b4"
    added = []
    dropped = []
    monkeypatch.setattr(
        op, "add_column", lambda table, column: added.append((table, column))
    )
    monkeypatch.setattr(
        op, "drop_column", lambda table, name: dropped.append((table, name))
    )
    revision.module.upgrade()
    revision.module.downgrade()
    assert len(added) == 1
    table, column = added[0]
    assert table == "trace_sessions"
    assert column.name == "stream_format"
    assert isinstance(column.type, sa.Text)
    assert column.nullable
    assert column.default is None and column.server_default is None
    assert dropped == [("trace_sessions", "stream_format")]
