"""Test databases kept between runs, and one another checkout migrated differently."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from harbor_dataset_test_support import create_second_database

from ge_api.db.schema_revision import alembic_head
from ge_api.testing import API_ROOT, _drop, _rebuild, migrate_test_database


def _wait_for_closed_backends(url: sa.URL, pids: set[int]) -> None:
    """Wait for test-owned closed clients to leave the server's activity relation."""
    if not pids:
        return
    admin = sa.create_engine(
        url.set(database="postgres", drivername="postgresql+psycopg"),
        isolation_level="AUTOCOMMIT",
    )
    deadline = time.monotonic() + 5
    observed = False
    try:
        with admin.connect() as connection:
            while True:
                remaining = list(
                    connection.execute(
                        sa.text(
                            "SELECT pid, state, left(query, 160) AS query "
                            "FROM pg_catalog.pg_stat_activity "
                            "WHERE datname = :database AND pid = ANY(:closed_pids)"
                        ),
                        {"database": url.database, "closed_pids": sorted(pids)},
                    ).mappings()
                )
                if not remaining:
                    return
                if not observed:
                    print(
                        "Waiting for closed test-owned PostgreSQL backends:", remaining
                    )
                    observed = True
                assert time.monotonic() < deadline, (
                    f"Closed test-owned PostgreSQL backends did not exit: {remaining}"
                )
                time.sleep(0.01)
    finally:
        admin.dispose()


@pytest.fixture(autouse=True)
def settled_backends(migrated_database: str, monkeypatch):
    """Keep client close timing out of the real database-occupancy assertions."""
    base = sa.engine.make_url(migrated_database).database
    opened: list[tuple[str, int, sa.Connection]] = []

    def record(connection: sa.Connection) -> None:
        """Retain only this test's sibling identities before their clients close."""
        name = connection.engine.url.database
        if name is not None and base is not None and name.startswith(base + "_"):
            native = connection.connection.driver_connection
            assert native is not None
            opened.append((name, native.info.backend_pid, connection))

    def rebuild(url: sa.URL) -> None:
        """Drain already-closed test clients before applying the unmodified guard."""
        closed = {
            pid
            for name, pid, client in opened
            if name == url.database and client.closed
        }
        _wait_for_closed_backends(url, closed)
        _rebuild(url)

    sa.event.listen(sa.Engine, "engine_connect", record)
    monkeypatch.setattr("ge_api.testing._rebuild", rebuild)
    try:
        yield rebuild
    finally:
        sa.event.remove(sa.Engine, "engine_connect", record)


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
            assert sync.database is not None
            _drop(connection, sync.database)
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
    assert stamped == [alembic_head()]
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
    try:
        with admin.connect() as connection:
            _drop(connection, name)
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
            _drop(connection, name)
        admin.dispose()
    assert stamped == [alembic_head()]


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
            missing_autovacuum = connection.scalars(
                sa.text(
                    "SELECT c.relname FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                    "AND NOT COALESCE("
                    "'autovacuum_enabled=false' = ANY(c.reloptions), false)"
                )
            ).all()
    assert stamped == [alembic_head()]
    assert rebuilt is None
    assert missing_autovacuum == []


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


@pytest.mark.parametrize(
    "backend_type,refused",
    [("autovacuum worker", False), ("logical replication worker", True), (None, False)],
)
def test_rebuild_ignores_only_autovacuum_workers(
    migrated_database: str, backend_type: str | None, refused: bool, settled_backends
) -> None:
    """A NULL backend type is an unseen vacuum and does not block the rebuild.
    A named type other than an autovacuum worker still does."""
    with _sibling(migrated_database, "autovacuum") as engine:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TABLE old_evidence (id integer)"))
        injected = 0

        def with_autovacuum(
            connection, cursor, statement, parameters, context, executemany
        ):
            """Add one controlled worker to the real guard query's activity relation."""
            nonlocal injected
            if (
                "FROM pg_stat_activity" not in statement
                or not isinstance(parameters, dict)
                or parameters.get("name") != engine.url.database
            ):
                return statement, parameters
            injected += 1
            return (
                "WITH pg_stat_activity AS ("
                "SELECT datname, pid, backend_type FROM pg_catalog.pg_stat_activity "
                "UNION ALL SELECT %(name)s::name, -2147483647, "
                "%(synthetic_backend_type)s) " + statement,
                {**parameters, "synthetic_backend_type": backend_type},
            )

        refusal = None
        sa.event.listen(
            sa.Engine, "before_cursor_execute", with_autovacuum, retval=True
        )
        try:
            try:
                settled_backends(engine.url)
            except RuntimeError as error:
                refusal = str(error)
        finally:
            sa.event.remove(sa.Engine, "before_cursor_execute", with_autovacuum)
        assert injected == 1
        if refused:
            assert refusal is not None and "in use by 1 connection" in refusal
        else:
            assert refusal is None, refusal
        with engine.connect() as connection:
            evidence = connection.scalar(sa.text("SELECT to_regclass('old_evidence')"))
        assert (evidence == "old_evidence") is refused
