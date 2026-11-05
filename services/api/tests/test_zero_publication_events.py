"""Publication DDL wakes listeners only with the transaction that makes it durable."""

import runpy
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
import sqlalchemy as sa
from alembic.runtime.migration import MigrationContext

from ge_api.db.migration_retry import (
    LockLossAfterCommit,
    replay_only_if_nothing_committed,
    upgrade_until_applied,
)
from ge_api.db.zero_publication import (
    PUBLICATION_CHANNEL,
    converge,
    publication_notifications,
    published,
)


@pytest.fixture
def publication_database(database_url: str):
    """Own one publication and table in an explicitly configured metadata test DB."""
    url = sa.make_url(database_url).set(drivername="postgresql+psycopg")
    assert url.database and url.database.startswith("ge_test")
    name = f"ge_zero_events_{uuid4().hex}"
    table = f"ge_zero_rows_{uuid4().hex}"
    engine = sa.create_engine(url)
    with engine.begin() as connection:
        connection.exec_driver_sql(f"CREATE TABLE {table} (a int primary key, b int)")
        connection.exec_driver_sql(f"CREATE PUBLICATION {name} FOR TABLE {table}")
    listener = psycopg.connect(
        url.set(drivername="postgresql").render_as_string(hide_password=False),
        autocommit=True,
    )
    listener.execute(f"LISTEN {PUBLICATION_CHANNEL}")
    try:
        yield engine, listener, name, table
    finally:
        listener.close()
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP PUBLICATION {name}")
            connection.exec_driver_sql(f"DROP TABLE {table} CASCADE")
        engine.dispose()


def notifications(listener) -> list[str]:
    """Collect committed events until the listener's bounded quiet test deadline."""
    return [notice.payload for notice in listener.notifies(timeout=0.05)]


def test_converge_notifies_on_commit_only_and_noop_stays_quiet(
    publication_database,
) -> None:
    """Changing the list wakes once; rollback and an unchanged list wake nobody."""
    engine, listener, name, table = publication_database
    document = {
        "publication": name,
        "zero_server_db_login": "pg_signal_backend",
        "tables": [{"table": table, "columns": ["a"]}],
    }
    with engine.connect() as connection:
        converge(connection, document)
        assert notifications(listener) == []
        connection.rollback()
        assert notifications(listener) == []
        converge(connection, document)
        connection.commit()
        assert notifications(listener) == [name]
        assert "already lists" in converge(connection, document)
        connection.commit()
        assert notifications(listener) == []


def test_migration_notifies_when_converge_would_already_match(
    publication_database,
) -> None:
    """Whole-table columns can change before converge sees the desired document."""
    engine, listener, name, table = publication_database
    with (
        engine.connect() as connection,
        publication_notifications(connection, name) as arm,
    ):
        arm()
        connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN c int")
        connection.commit()
        assert notifications(listener) == [name]
        document = {
            "publication": name,
            "zero_server_db_login": "pg_signal_backend",
            "tables": [{"table": table, "columns": ["a", "b", "c"]}],
        }
        assert "already lists" in converge(connection, document)
        connection.commit()
        assert notifications(listener) == []
        connection.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN c")
        connection.rollback()
        assert notifications(listener) == []


def test_autocommit_entry_commits_publication_wake_before_later_failure(
    publication_database,
) -> None:
    """A later migration error cannot undo a preceding commit or permit its replay."""
    engine, listener, name, table = publication_database
    with (
        pytest.raises(LockLossAfterCommit),
        engine.connect() as connection,
        publication_notifications(connection, name) as arm,
        replay_only_if_nothing_committed(connection),
    ):
        context = MigrationContext.configure(connection)
        with context.begin_transaction():
            arm()
            connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN c int")
            with context.autocommit_block():
                assert notifications(listener) == [name]
                connection.exec_driver_sql("SELECT 1")
            connection.exec_driver_sql(
                "DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = '40P01'; END $$"
            )
    with engine.connect() as connection:
        assert published(connection, name)[table] == ["a", "b", "c"]
    assert notifications(listener) == []


def test_failed_commit_remains_retryable_and_delivers_no_notification(
    publication_database,
) -> None:
    """Fingerprint SQL before COMMIT must not convince the guard COMMIT succeeded."""
    engine, listener, name, table = publication_database
    attempts = 0
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"CREATE FUNCTION {table}_refuse() RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN RAISE EXCEPTION USING ERRCODE = '40P01'; END $$"
        )
        connection.exec_driver_sql(
            f"CREATE CONSTRAINT TRIGGER refuse_commit AFTER INSERT ON {table} "
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
            f"EXECUTE FUNCTION {table}_refuse()"
        )
    try:

        def upgrade() -> None:
            """Fail the first PostgreSQL COMMIT, then apply on a fresh attempt."""
            nonlocal attempts
            attempts += 1
            with (
                engine.connect() as connection,
                publication_notifications(connection, name) as arm,
                replay_only_if_nothing_committed(connection),
            ):
                arm()
                connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN c int")
                if attempts == 1:
                    connection.exec_driver_sql(f"INSERT INTO {table} (a) VALUES (1)")
                connection.commit()

        upgrade_until_applied(upgrade, sleep=lambda _: None)
        assert attempts == 2
        assert notifications(listener) == [name]
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP FUNCTION {table}_refuse() CASCADE")


def test_bootstrap_queues_its_publication_wake_before_commit(
    publication_database, monkeypatch
) -> None:
    """The generated CREATE and notification share bootstrap's transaction."""
    from ge_api.db import zero_publication

    engine, listener, name, table = publication_database
    name += "_boot"
    monkeypatch.setattr(
        zero_publication,
        "load_document",
        lambda: {
            "publication": name,
            "tables": [{"table": table, "columns": ["a"]}],
        },
    )
    script = Path(__file__).resolve().parents[3] / "infra/zero/bootstrap.py"
    sql = runpy.run_path(str(script))["bootstrap_sql"]("pg_signal_backend", "ge_test")
    ddl = sql[sql.index("CREATE PUBLICATION") : sql.index("COMMIT;")]
    assert ddl.index("ALTER PUBLICATION") < ddl.index("SELECT pg_notify")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(ddl)
            assert notifications(listener) == []
        assert notifications(listener) == [name]
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP PUBLICATION IF EXISTS {name}")
