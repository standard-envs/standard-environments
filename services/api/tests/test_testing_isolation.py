"""Proofs for destructive-test database isolation."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from ge_api.testing import temporary_migrated_database


class _InterruptedTest(RuntimeError):
    pass


@pytest.mark.parametrize(
    "database_url,purpose",
    (
        ("postgresql+asyncpg://ge:ge@localhost:5432/ge", "destructive"),
        ("postgresql+asyncpg://ge:ge@localhost:5432/ge_test", "unsafe_purpose"),
        ("postgresql+asyncpg://ge:ge@localhost:5432/ge_test", "x" * 43),
    ),
)
def test_temporary_database_refuses_an_unsafe_target(
    database_url: str, purpose: str
) -> None:
    with (
        pytest.raises(ValueError, match="safe purpose"),
        temporary_migrated_database(database_url, purpose=purpose),
    ):
        pytest.fail("an unsafe target must not be created")


def _constraint_exists(database_url: str, constraint_name: str) -> bool:
    engine = sa.create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        with engine.connect() as connection:
            return bool(
                connection.scalar(
                    sa.text(
                        "SELECT 1 FROM pg_constraint WHERE conname = :constraint_name"
                    ),
                    {"constraint_name": constraint_name},
                )
            )
    finally:
        engine.dispose()


def _database_exists(database_url: str) -> bool:
    target = sa.engine.make_url(database_url)
    admin_url = target.set(database="postgres", drivername="postgresql+psycopg")
    engine = sa.create_engine(admin_url)
    try:
        with engine.connect() as connection:
            return bool(
                connection.scalar(
                    sa.text("SELECT 1 FROM pg_database WHERE datname = :name"),
                    {"name": target.database},
                )
            )
    finally:
        engine.dispose()


async def test_api_suite_exports_the_isolated_engine(isolated_engine) -> None:
    async with isolated_engine.connect() as connection:
        database = await connection.scalar(sa.text("SELECT current_database()"))

    assert database is not None
    assert "_destructive_" in database


def test_temporary_database_is_destroyed_after_an_interrupted_destructive_change(
    migrated_database: str,
) -> None:
    constraint = "fk_task_drafts_current_revision_same_draft"

    with (
        pytest.raises(_InterruptedTest),
        temporary_migrated_database(
            migrated_database, purpose="interrupted-ddl"
        ) as isolated_url,
    ):
        engine = sa.create_engine(
            isolated_url.replace("+asyncpg", "+psycopg"),
            isolation_level="AUTOCOMMIT",
        )
        try:
            with engine.connect() as connection:
                connection.execute(
                    sa.text("ALTER TABLE task_drafts DROP CONSTRAINT " + constraint)
                )
        finally:
            engine.dispose()
        assert not _constraint_exists(isolated_url, constraint)
        raise _InterruptedTest

    assert not _database_exists(isolated_url)
    assert _constraint_exists(migrated_database, constraint)
