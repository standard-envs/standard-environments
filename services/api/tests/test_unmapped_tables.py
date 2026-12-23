"""Autogenerate leaves alone the tables that exist with no class to map them."""

from __future__ import annotations

import ast

import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from ge_api.db import unmapped_tables
from ge_api.db.tables import Base
from ge_api.db.unmapped_tables import UNMAPPED_TABLES
from ge_api.testing import API_ROOT


def _online_filter() -> str:
    """The name `env.py` passes as `include_name` where it reads a live database."""
    tree = ast.parse((API_ROOT / "migrations" / "env.py").read_text())
    calls = [
        {each.arg: each.value for each in node.keywords}
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "context.configure"
    ]
    (online,) = (each for each in calls if "connection" in each)
    return ast.unparse(online["include_name"])


def test_autogenerate_drops_a_stray_table_and_none_of_these() -> None:
    """With env.py's own filter, only a table nobody lists is proposed for a drop."""
    database = sa.MetaData()
    for name in ("ledger_entries", "organization_billing", "a_stray_table"):
        sa.Table(name, database, sa.Column("id", sa.Integer, primary_key=True))
    engine = sa.create_engine("sqlite://")
    with engine.connect() as connection:
        database.create_all(connection)
        context = MigrationContext.configure(
            connection,
            opts={"include_name": getattr(unmapped_tables, _online_filter())},
        )
        changes = compare_metadata(context, sa.MetaData())

    assert [(each[0], each[1].name) for each in changes] == [
        ("remove_table", "a_stray_table")
    ]


def test_no_mapped_table_is_hidden_from_autogenerate() -> None:
    """A listed table that gains a class here would drift with nobody told."""
    assert not UNMAPPED_TABLES & set(Base.metadata.tables)
