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


async def test_a_connection_keeps_auto_planning_through_rollback_and_checkout(
    engine: AsyncEngine,
) -> None:
    """New, rolled back and checked out again, a connection keeps auto planning."""
    async with engine.connect() as connection:
        assert await _mode(connection) == DEFAULT
        backend = await connection.scalar(sa.text("SELECT pg_backend_pid()"))
        await connection.execute(sa.text("SELECT 1"))
        await connection.rollback()
        assert await _mode(connection) == DEFAULT
    async with engine.connect() as connection:
        again = await connection.scalar(sa.text("SELECT pg_backend_pid()"))
        assert again == backend
        assert await _mode(connection) == DEFAULT


async def test_a_lease_or_listen_connection_keeps_auto_planning_and_its_name(
    database_url: str,
) -> None:
    """`connect_one` preserves the caller's `application_name` and auto planning."""
    connection = await cloud_sql.connect_one(
        database_url, server_settings={"application_name": "ge-plan-test"}
    )
    try:
        assert await connection.fetchval("SHOW plan_cache_mode") == DEFAULT
        assert await connection.fetchval("SHOW application_name") == "ge-plan-test"
    finally:
        await connection.close()


async def test_a_statement_run_seven_times_reuses_the_generic_plan(
    engine: AsyncEngine,
) -> None:
    """Auto planning reuses a generic plan once five custom plans prove no cheaper."""
    async with engine.connect() as connection:
        for name in ("pg_class", "pg_type", "pg_proc") * 2 + ("pg_attribute",):
            await connection.execute(sa.text(LOOKUP), {"name": name})
        plans = (
            await connection.execute(
                sa.text(
                    "SELECT generic_plans, custom_plans FROM pg_prepared_statements"
                    " WHERE statement LIKE '%FROM pg_class WHERE relname%'"
                    " AND statement NOT LIKE '%pg_prepared_statements%'"
                )
            )
        ).all()
    assert [tuple(row) for row in plans] == [(2, 5)]


async def _local_mode(held: AsyncSession, mode: str) -> None:
    """Set the transaction's mode the way a caller that had already pinned one would."""
    await held.execute(sa.select(sa.func.set_config("plan_cache_mode", mode, True)))


@pytest.mark.parametrize("previous", ["auto", "force_generic_plan"])
@pytest.mark.parametrize("mode", ["force_custom_plan", "force_generic_plan"])
async def test_a_pinned_block_runs_under_its_mode_and_restores_the_one_it_found(
    engine: AsyncEngine, previous: str, mode: PlanMode
) -> None:
    """The block sees the pinned mode; the statement after it sees the old one."""
    async with AsyncSession(engine) as held:
        await _local_mode(held, previous)
        async with plan_as(held, mode):
            inside = await held.scalar(sa.text("SHOW plan_cache_mode"))
        after = await held.scalar(sa.text("SHOW plan_cache_mode"))
    assert (inside, after) == (mode, previous)


async def test_a_failed_pinned_read_in_a_savepoint_leaves_the_session_usable(
    engine: AsyncEngine,
) -> None:
    """A savepoint around the pin rolls the mode back with the failed statement."""
    async with AsyncSession(engine) as held:
        await _local_mode(held, "force_generic_plan")
        with pytest.raises(sa.exc.DBAPIError):
            async with held.begin_nested(), plan_as(held, "force_custom_plan"):
                await held.execute(sa.text("SELECT 1 / 0"))
        assert (
            await held.scalar(sa.text("SHOW plan_cache_mode")) == "force_generic_plan"
        )
        assert await held.scalar(sa.text("SELECT 42")) == 42


async def test_a_pinned_read_returns_to_auto_in_the_next_transaction(
    engine: AsyncEngine,
) -> None:
    """The setting lasts one transaction, so a connection's next lease is on auto."""
    async with AsyncSession(engine) as held:
        async with plan_as(held, "force_generic_plan"):
            await held.execute(sa.text("SELECT 1"))
        await held.commit()
        assert await held.scalar(sa.text("SHOW plan_cache_mode")) == DEFAULT


async def test_a_failed_pinned_read_raises_its_own_error_then_the_rollback_ends_the_pin(
    engine: AsyncEngine,
) -> None:
    """No restore runs over the read's error; the rollback is what ends the setting."""
    async with AsyncSession(engine) as held:
        with pytest.raises(sa.exc.DBAPIError) as error:
            async with plan_as(held, "force_generic_plan"):
                await held.execute(sa.text("SELECT 1 / 0"))
        assert getattr(error.value.orig, "sqlstate", None) == "22012"
        await held.rollback()
        assert await held.scalar(sa.text("SHOW plan_cache_mode")) == DEFAULT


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
