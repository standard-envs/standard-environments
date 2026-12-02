"""Connections keep PostgreSQL auto planning outside the campaign comparison read."""

from __future__ import annotations

import ast
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

from ge_api.db import plan_mode

INSTANCE = "general-envs-poc-20260824:us-east1:ge-dev-pg"
DEFAULT = "auto"


async def _mode(connection: AsyncConnection) -> str | None:
    """The connection's `plan_cache_mode`."""
    return await connection.scalar(sa.text("SHOW plan_cache_mode"))


def test_the_plan_mode_module_keeps_docstrings_to_two_lines() -> None:
    """Code rule 2 holds every docstring the plan pin added to two lines."""
    assert plan_mode.__file__ is not None
    tree = ast.parse(Path(plan_mode.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ):
            docstring = ast.get_docstring(node)
            if docstring is not None:
                lines = docstring.splitlines()
                assert len(lines) <= 2, (getattr(node, "name", "<module>"), lines)
