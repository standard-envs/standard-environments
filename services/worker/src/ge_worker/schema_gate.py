"""Refuse worker startup when deployed code and database schema disagree."""

from __future__ import annotations

import asyncpg
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.schema_revision import alembic_heads


class WorkerFailFast(RuntimeError):
    """A worker-wide fault that must escape the polling loop."""


class DatabaseSchemaMismatch(WorkerFailFast):
    """The database migration heads do not match this worker build."""

    def __init__(self, database_revisions: tuple[str, ...]) -> None:
        """Record expected effective heads beside the revisions found in Postgres."""
        self.code_revisions = alembic_heads()
        self.code_revision = ", ".join(self.code_revisions)
        self.database_revisions = database_revisions
        actual = ", ".join(database_revisions) or "none"
        super().__init__(
            f"database schema mismatch: code={self.code_revision} database={actual}"
        )


class WorkerRestartRequired(WorkerFailFast):
    """The database is current but this process holds stale schema state."""


class DatabaseSchemaUnreadable(WorkerFailFast):
    """The worker cannot prove which migrations the database has applied."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(f"database schema check failed: {type(cause).__name__}")


def is_schema_programming_error(exc: BaseException) -> bool:
    """Classify database programming faults as non-retryable in-process."""
    return isinstance(
        exc,
        (sa.exc.ProgrammingError, asyncpg.exceptions.SyntaxOrAccessError),
    )


async def assert_database_schema_current(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Raise before polling when Alembic heads differ."""
    try:
        async with sessionmaker() as session:
            revisions = tuple(
                sorted(
                    await session.scalars(
                        sa.text("SELECT version_num FROM alembic_version")
                    )
                )
            )
    except sa.exc.SQLAlchemyError as exc:
        raise DatabaseSchemaUnreadable(exc) from None
    if revisions != alembic_heads():
        raise DatabaseSchemaMismatch(revisions)
