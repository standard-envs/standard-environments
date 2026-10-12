"""Test databases kept between runs, and one another checkout migrated differently."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from harbor_dataset_test_support import create_second_database

from ge_api.db.schema_revision import ALEMBIC_HEAD
from ge_api.testing import API_ROOT, _rebuild, migrate_test_database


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


def _stamped(engine: sa.Engine) -> list[str]:
    """The revisions the database is stamped at."""
    with engine.connect() as connection:
        return list(
            connection.scalars(sa.text("SELECT version_num FROM alembic_version"))
        )


def test_a_schema_another_chain_built_is_rebuilt_when_the_upgrade_trips_on_it(
    migrated_database: str,
) -> None:
    """A known stamp can sit on another chain's schema, as after a re-parented
    migration: the upgrade trips on an object, and the database is rebuilt once."""
    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    base = ScriptDirectory.from_config(config).get_base()
    with _sibling(migrated_database, "other_chain") as engine:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TABLE left_behind (id integer)"))
            # At head, but stamped as if only the first migration had run.
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :base"),
                {"base": base},
            )

        migrate_test_database(engine.url)

        stamped = _stamped(engine)
        with engine.connect() as connection:
            rebuilt = connection.scalar(sa.text("SELECT to_regclass('left_behind')"))
    assert stamped == [ALEMBIC_HEAD]
    assert rebuilt is None


def test_a_database_another_run_is_using_is_never_rebuilt(
    migrated_database: str,
) -> None:
    """Dropping a database takes its users' runs with it, so one with a connection
    open is left alone and the run is told what to do."""
    with _sibling(migrated_database, "in_use") as engine:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TABLE evidence (id integer)"))
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = 'feedfacecafe'")
            )
        with (
            engine.connect() as other_run,
            pytest.raises(RuntimeError, match=r"in use by 1 connection") as refused,
        ):
            other_run.execute(sa.text("SELECT 1"))
            migrate_test_database(engine.url)

        with engine.connect() as connection:
            kept = connection.scalar(sa.text("SELECT to_regclass('evidence')"))
    assert kept == "evidence"
    assert "feedfacecafe" in str(refused.value.__cause__)


def test_only_a_ge_test_database_is_ever_rebuilt(migrated_database: str) -> None:
    """The rebuild refuses any name outside the test databases before it connects."""
    url = sa.engine.make_url(migrated_database)

    for name in ("postgres", "ge", "ge_production", "ge_test-x"):
        with pytest.raises(ValueError, match="only a ge_test database"):
            _rebuild(url.set(database=name))
