"""Autogenerate leaves alone the tables that exist with no class to map them."""

from __future__ import annotations

import ast

import sqlalchemy as sa
from alembic.autogenerate.api import AutogenContext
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
    """Alembic, given env.py's own filter, reads `users` and skips unmapped tables."""
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"include_name": getattr(unmapped_tables, _online_filter())},
    )
    autogenerate = AutogenContext(context, sa.MetaData())
    in_database = ["ledger_entries", "another_builds_table", "users"]

    compared = [
        name
        for name in in_database
        if autogenerate.run_name_filters(name, "table", {"schema_name": None})
    ]

    assert compared == ["users"]
    assert autogenerate.run_name_filters(
        "added", "column", {"schema_name": None, "table_name": "users"}
    )
