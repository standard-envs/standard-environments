"""The sibling databases the race and durability suites keep between runs."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import sqlalchemy as sa
from harbor_dataset_test_support import create_second_database

from ge_api.db.schema_revision import ALEMBIC_HEAD


@contextmanager
def _sibling(migrated_database: str, suffix: str) -> Iterator[sa.Engine]:
    """A sibling made for one test, open as an engine, and dropped when it ends: it
    holds no evidence a later run needs."""
    url = create_second_database(migrated_database, suffix=suffix, purpose="this test")
    sync = sa.engine.make_url(url.replace("+asyncpg", "+psycopg"))
    engine = sa.create_engine(sync, poolclass=sa.pool.NullPool)
    try:
        yield engine
    finally:
        engine.dispose()
        admin = sa.create_engine(
            sync.set(database="postgres"), isolation_level="AUTOCOMMIT"
        )
        with admin.connect() as connection:
            connection.execute(
                sa.text(f'DROP DATABASE IF EXISTS "{sync.database}" WITH (FORCE)')
            )
        admin.dispose()


def _exists(migrated_database: str, name: str) -> bool:
    """Whether the server has a database called *name*."""
    sync = sa.engine.make_url(migrated_database.replace("+asyncpg", "+psycopg"))
    admin = sa.create_engine(sync.set(database="postgres"))
    try:
        with admin.connect() as connection:
            return bool(
                connection.scalar(
                    sa.text("SELECT 1 FROM pg_database WHERE datname = :name"),
                    {"name": name},
                )
            )
    finally:
        admin.dispose()


def test_a_sibling_another_branch_migrated_is_rebuilt(migrated_database: str) -> None:
    """A sibling stamped at a revision this checkout lacks is dropped and migrated
    again, where an upgrade would fail on the unknown revision."""
    with _sibling(migrated_database, "stale_head") as engine:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TABLE left_behind (id integer)"))
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = 'feedfacecafe'")
            )

        create_second_database(
            migrated_database, suffix="stale_head", purpose="this test"
        )

        with engine.connect() as connection:
            stamped = connection.scalars(
                sa.text("SELECT version_num FROM alembic_version")
            ).all()
            rebuilt = connection.scalar(sa.text("SELECT to_regclass('left_behind')"))
        name = engine.url.database
    assert stamped == [ALEMBIC_HEAD]
    assert rebuilt is None
    assert name is not None and not _exists(migrated_database, name)


def test_a_sibling_this_checkout_migrated_keeps_its_rows(
    migrated_database: str,
) -> None:
    """A sibling stamped inside this checkout's history is reused as it is: what a
    race or durability run committed to it is still there on the next call."""
    with _sibling(migrated_database, "kept_head") as engine:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TABLE evidence (id integer)"))
            connection.execute(sa.text("INSERT INTO evidence VALUES (7)"))

        create_second_database(
            migrated_database, suffix="kept_head", purpose="this test"
        )

        with engine.connect() as connection:
            kept = connection.scalars(sa.text("SELECT id FROM evidence")).all()
    assert kept == [7]


def test_a_sibling_left_before_its_first_migration_is_migrated(
    migrated_database: str,
) -> None:
    """A run that stopped after creating a sibling leaves it with no alembic table:
    the next call migrates it instead of failing on the missing stamp."""
    sync = sa.engine.make_url(migrated_database.replace("+asyncpg", "+psycopg"))
    name = f"{sync.database}_bare_head"
    admin = sa.create_engine(
        sync.set(database="postgres"), isolation_level="AUTOCOMMIT"
    )
    drop = sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    try:
        with admin.connect() as connection:
            connection.execute(drop)
            connection.execute(sa.text(f'CREATE DATABASE "{name}"'))

        with (
            _sibling(migrated_database, "bare_head") as engine,
            engine.connect() as connection,
        ):
            stamped = connection.scalars(
                sa.text("SELECT version_num FROM alembic_version")
            ).all()
    finally:
        # Also when the call under test fails, before `_sibling` can clean up.
        with admin.connect() as connection:
            connection.execute(drop)
        admin.dispose()
    assert stamped == [ALEMBIC_HEAD]
