"""Database errors shaped as SQLAlchemy's asyncpg adapter raises them."""

from __future__ import annotations

import asyncpg
import sqlalchemy as sa
import sqlalchemy.dialects.postgresql.asyncpg  # noqa: F401 -- the adapter errors translate through


def asyncpg_error(
    driver_error: asyncpg.PostgresError, statement: str
) -> sa.exc.DBAPIError:
    """*statement*'s error as the adapter raises it: the driver's error translated to
    its DBAPI class, with the SQLSTATE copied onto it."""
    dbapi = sa.dialects.postgresql.asyncpg.PGDialect_asyncpg.import_dbapi()
    translated = dbapi._asyncpg_error_translate[asyncpg.PostgresError](
        f"{type(driver_error)}: {driver_error}"
    )
    translated.pgcode = translated.sqlstate = driver_error.sqlstate
    return sa.exc.DBAPIError(statement, {}, translated)


def lock_timeout() -> sa.exc.DBAPIError:
    """A row lock waited past `lock_timeout` (SQLSTATE 55P03)."""
    return asyncpg_error(
        asyncpg.exceptions.LockNotAvailableError(
            "canceling statement due to lock timeout"
        ),
        "SELECT ... FOR UPDATE",
    )
