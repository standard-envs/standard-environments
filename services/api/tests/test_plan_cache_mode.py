"""Every engine connection plans each execution with its own values, on the local URL
and on the Cloud SQL creator production uses."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ge_api.db import cloud_sql, session
from ge_api.settings import ApiSettings

INSTANCE = "general-envs-poc-20260824:us-east1:ge-dev-pg"
FORCED = "force_custom_plan"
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
    database_url: str,
) -> AsyncIterator[AsyncEngine]:
    """`get_engine` on the URL as written, or through `CloudSqlCreator`."""
    url = make_url(database_url)
    await session.dispose_engine()
    if request.param == "local":
        settings = ApiSettings(database_url=database_url, cloud_sql_instance="")
    else:

        async def create(**kwargs: Any) -> _LocalConnector:
            """The connector `CloudSqlCreator` builds, on the test host."""
            return _LocalConnector(url)

        monkeypatch.setattr(cloud_sql, "create_async_connector", create)
        monkeypatch.setattr(cloud_sql.CloudSqlCreator, "_credentials", lambda _: None)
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


async def test_a_connection_keeps_custom_plans_through_rollback_and_checkout(
    engine: AsyncEngine,
) -> None:
    """New, rolled back and checked out again, a connection forces custom plans."""
    async with engine.connect() as connection:
        assert await _mode(connection) == FORCED
        backend = await connection.scalar(sa.text("SELECT pg_backend_pid()"))
        await connection.execute(sa.text("SELECT 1"))
        await connection.rollback()
        assert await _mode(connection) == FORCED
    async with engine.connect() as connection:
        again = await connection.scalar(sa.text("SELECT pg_backend_pid()"))
        assert again == backend
        assert await _mode(connection) == FORCED


async def test_a_lease_or_listen_connection_plans_custom_and_keeps_its_name(
    database_url: str,
) -> None:
    """`connect_one` adds the setting beside the `application_name` its caller sets."""
    connection = await cloud_sql.connect_one(
        database_url, server_settings={"application_name": "ge-plan-test"}
    )
    try:
        assert await connection.fetchval("SHOW plan_cache_mode") == FORCED
        assert await connection.fetchval("SHOW application_name") == "ge-plan-test"
    finally:
        await connection.close()


async def test_a_statement_run_seven_times_never_takes_the_generic_plan(
    engine: AsyncEngine,
) -> None:
    """The prepared statement the driver caches is planned for its values each run."""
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
    # Review finding (fragile catalog read) stands as designed: red on main as
    # `[(2, 5)] == [(0, 7)]`, an empty result fails the equality, and the columns exist
    # from PostgreSQL 14; Cloud SQL is pinned to 18 (`modules/cloud-sql/variables.tf`).
    assert [tuple(row) for row in plans] == [(0, 7)]
