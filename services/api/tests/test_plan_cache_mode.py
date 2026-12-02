"""Connections keep PostgreSQL auto planning outside the campaign comparison read."""

from __future__ import annotations

import ast
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from test_cloud_sql_engine import _GoogleCredentials, _TokenService

from ge_api.db import cloud_sql, plan_mode, session
from ge_api.db.plan_mode import PlanMode, plan_as
from ge_api.settings import ApiSettings

INSTANCE = "general-envs-poc-20260824:us-east1:ge-dev-pg"
DEFAULT = "auto"
#: A statement cheap enough that `auto` switches to its generic plan from the sixth run.
LOOKUP = "SELECT count(*) FROM pg_class WHERE relname = :name"


class _LocalConnector:
    """Connector 1.22.0's asyncpg path aimed at the test Postgres: what it does not
    consume goes on to `asyncpg.connect`."""

    def __init__(self, url: URL) -> None:
        """Keep the test URL whose host, port and password every connection uses."""
        self._url = url

    async def connect_async(self, instance: str, driver: str, **kwargs: Any) -> Any:
        """Drop the IAM flag and dial the test host as the URL's user and database."""
        kwargs.pop("enable_iam_auth")
        return await asyncpg.connect(
            host=self._url.host,
            port=self._url.port,
            user=kwargs.pop("user"),
            password=self._url.password,
            database=kwargs.pop("db"),
            **kwargs,
        )

    async def close_async(self) -> None:
        """Nothing to stop: no certificate refresh runs."""


@pytest.fixture(params=["local", "cloud_sql"])
async def engine(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    migrated_database: str,
) -> AsyncIterator[AsyncEngine]:
    """`get_engine` on the URL as written, or through `CloudSqlCreator`."""
    url = make_url(migrated_database)
    await session.dispose_engine()
    if request.param == "local":
        settings = ApiSettings(database_url=migrated_database, cloud_sql_instance="")
    else:

        async def create(**kwargs: Any) -> _LocalConnector:
            """The connector `CloudSqlCreator` builds, on the test host."""
            return _LocalConnector(url)

        monkeypatch.setattr(cloud_sql, "create_async_connector", create)
        monkeypatch.setattr(
            cloud_sql.CloudSqlCreator,
            "_credentials",
            lambda _: _GoogleCredentials(_TokenService()),
        )
        host_less = url.set(host=None, port=None, password=None)
        settings = ApiSettings(
            database_url=host_less.render_as_string(hide_password=False),
            cloud_sql_instance=INSTANCE,
        )
    try:
        yield session.get_engine(settings)
    finally:
        await session.dispose_engine()


async def _mode(connection: AsyncConnection) -> str | None:
    """The connection's `plan_cache_mode`."""
    return await connection.scalar(sa.text("SHOW plan_cache_mode"))








async def _local_mode(held: AsyncSession, mode: str) -> None:
    """Set the transaction's mode the way a caller that had already pinned one would."""
    await held.execute(sa.select(sa.func.set_config("plan_cache_mode", mode, True)))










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
