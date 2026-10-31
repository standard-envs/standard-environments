"""The shared SQL recorder stays engine-wide for both async session bindings."""

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.testing import (  # noqa: F401
    database_url,
    migrated_database,
    statement_log,
)
from ge_api.testing import (
    engine as shared_engine,
)

engine = shared_engine


@pytest.mark.parametrize("binding", ["engine", "connection"])
async def test_statement_log_captures_both_connections_for_each_binding(
    engine, binding
):
    """A session query and a separate connection query share the engine recorder."""
    async with engine.connect() as connection:
        bind = engine if binding == "engine" else connection
        async with async_sessionmaker(bind, expire_on_commit=False)() as session:
            with statement_log(session) as statements:
                await session.execute(sa.text("SELECT 17 AS statement_log_session"))
                async with engine.connect() as other:
                    await other.execute(sa.text("SELECT 19 AS statement_log_other"))
            assert statements == [
                "SELECT 17 AS statement_log_session",
                "SELECT 19 AS statement_log_other",
            ]
