"""Autogenerate leaves alone the tables that exist with no class to map them."""

from __future__ import annotations

import ast

import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from ge_api.db import unmapped_tables
from ge_api.testing import API_ROOT


def _online_filter() -> str:
    """The name `env.py` passes as `include_name` where it reads a live database.

    Importing `env.py` migrates, so this reads its source.
    """
    tree = ast.parse((API_ROOT / "migrations" / "env.py").read_text())
    calls = [
        {each.arg: each.value for each in node.keywords}
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "context.configure"
    ]
    (online,) = (each for each in calls if "connection" in each)
    return ast.unparse(online["include_name"])


def test_autogenerate_compares_mapped_tables_and_drops_no_other() -> None:
    """With env.py's own filter, `users` gains its column and no table is dropped."""
    database, classes = sa.MetaData(), sa.MetaData()
    for name in ("ledger_entries", "another_builds_table", "users"):
        sa.Table(name, database, sa.Column("id", sa.Integer, primary_key=True))
    sa.Table(
        "users",
        classes,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("added", sa.Integer),
    )
    engine = sa.create_engine("sqlite://")
    with engine.connect() as connection:
        database.create_all(connection)
        context = MigrationContext.configure(
            connection,
            opts={"include_name": getattr(unmapped_tables, _online_filter())},
        )
        changes = compare_metadata(context, classes)

    assert [each[0] for each in changes] == ["add_column"]
