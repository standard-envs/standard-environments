"""Publication DDL wakes listeners only with the transaction that makes it durable."""

import runpy
from argparse import Namespace
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext

from ge_api.db.migration_retry import (
    LockLossAfterCommit,
    replay_only_from_a_stamp,
    upgrade_until_applied,
)
from ge_api.db.zero_publication import (
    PUBLICATION_CHANNEL,
    converge,
    notify,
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
        connection.exec_driver_sql(
            "CREATE TABLE IF NOT EXISTS public.zero_publication_revisions "
            "(name text PRIMARY KEY, generation bigint NOT NULL)"
        )
        connection.execute(
            sa.text("INSERT INTO public.zero_publication_revisions VALUES (:name, 0)"),
            {"name": name},
        )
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
            connection.execute(
                sa.text(
                    "DELETE FROM public.zero_publication_revisions WHERE name = :name"
                ),
                {"name": name},
            )
        engine.dispose()


def notifications(listener) -> list[str]:
    """Collect committed events until the listener's bounded quiet test deadline."""
    return [notice.payload for notice in listener.notifies(timeout=0.05)]


def generation(engine, name: str) -> int:
    """Read a committed revision through a separate connection."""
    with engine.connect() as connection:
        return connection.scalar(
            sa.text(
                "SELECT generation FROM public.zero_publication_revisions "
                "WHERE name = :name"
            ),
            {"name": name},
        )


def test_wake_before_revision_migration_rolls_back(publication_database) -> None:
    """Older migration commits can reach the wake before the new table exists."""
    engine, listener, name, _ = publication_database
    with engine.connect() as connection:
        connection.exec_driver_sql("DROP TABLE public.zero_publication_revisions")
        notify(connection, name)
        connection.rollback()
    assert notifications(listener) == []
    assert generation(engine, name) == 0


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
        assert generation(engine, name) == 0
        connection.rollback()
        assert notifications(listener) == []
        assert generation(engine, name) == 0
        converge(connection, document)
        connection.commit()
        assert notifications(listener) == [name]
        assert generation(engine, name) == 1
        assert connection.scalar(
            sa.text(
                "SELECT has_column_privilege('pg_signal_backend', "
                "'public.zero_publication_revisions', 'generation', 'SELECT')"
            )
        )
        assert "already lists" in converge(connection, document)
        connection.commit()
        assert notifications(listener) == []
        assert generation(engine, name) == 1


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


def write_revision(versions: Path, revision: str, down: str | None, sql: str) -> None:
    """Write a revision whose upgrade runs `sql` and whose downgrade does nothing."""
    (versions / f"{revision}.py").write_text(
        '"""Run one statement."""\n'
        "from alembic import op\n"
        f"revision = {revision!r}\n"
        f"down_revision = {down!r}\n"
        "branch_labels = None\n"
        "depends_on = None\n"
        'def upgrade():\n    """Run the statement."""\n'
        f"    op.execute({sql!r})\n"
        'def downgrade():\n    """No downgrade needed."""\n    pass\n'
    )


@pytest.fixture
def alembic_runner(publication_database, monkeypatch, tmp_path):
    """A config that runs the real env.py on the fixture publication, over revisions
    written to the yielded directory, with `alembic_version` in its own schema."""
    from ge_api.db import zero_publication

    engine, _, name, _ = publication_database

    def publication_document() -> dict[str, str]:
        """Select the fixture publication for the migration runner."""
        return {"publication": name}

    monkeypatch.setattr(zero_publication, "load_document", publication_document)
    api_root = Path(__file__).resolve().parents[1]
    (tmp_path / "versions").mkdir()
    (tmp_path / "env.py").write_text((api_root / "migrations/env.py").read_text())
    config = Config(str(api_root / "alembic.ini"))
    config.set_main_option("script_location", str(tmp_path))
    schema = f"ge_alembic_{uuid4().hex}"
    with engine.begin() as connection:
        connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
        connection.exec_driver_sql(
            f"CREATE TABLE {schema}.alembic_version "
            "(version_num varchar(32) PRIMARY KEY)"
        )
    try:
        url = engine.url.update_query_dict(
            {"options": f"-csearch_path={schema},public"}
        )
        config.cmd_opts = Namespace(
            x=[f"url={url.render_as_string(hide_password=False)}"]
        )
        yield config, tmp_path / "versions"
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")


def test_alembic_runner_notifies_after_lock_and_commit(
    publication_database, alembic_runner, monkeypatch
) -> None:
    """The configured runner arms under its advisory lock and wakes on commit."""
    from ge_api.db import zero_publication

    engine, listener, name, table = publication_database
    config, versions = alembic_runner
    original_published = zero_publication.published

    def locked_published(connection, publication):
        """Require the runner's session lock before taking its first snapshot."""
        assert connection.scalar(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = pg_backend_pid() "
                "AND locktype = 'advisory' AND granted "
                "AND (classid::bigint << 32 | objid::bigint) = 20046916911228754)"
            )
        )
        return original_published(connection, publication)

    monkeypatch.setattr(zero_publication, "published", locked_published)
    write_revision(
        versions, "test_publication", None, f"ALTER TABLE {table} ADD COLUMN c int"
    )
    write_revision(
        versions,
        "test_unrelated",
        "test_publication",
        "CREATE TABLE unrelated (id int)",
    )
    command.upgrade(config, "test_publication")
    assert notifications(listener) == [name]
    assert generation(engine, name) == 1
    command.upgrade(config, "head")
    assert notifications(listener) == []
    assert generation(engine, name) == 1
    command.upgrade(config, "head")
    assert notifications(listener) == []
    assert generation(engine, name) == 1
    with engine.connect() as connection:
        assert published(connection, name)[table] == ["a", "b", "c"]


def test_alembic_runner_notifies_once_per_publication_changing_revision(
    publication_database, alembic_runner
) -> None:
    """Each revision commits with its stamp, so two that change the publication in one
    upgrade wake listeners twice and advance the generation twice."""
    engine, listener, name, table = publication_database
    config, versions = alembic_runner
    write_revision(
        versions, "test_add_c", None, f"ALTER TABLE {table} ADD COLUMN c int"
    )
    write_revision(
        versions, "test_add_d", "test_add_c", f"ALTER TABLE {table} ADD COLUMN d int"
    )
    command.upgrade(config, "head")
    assert notifications(listener) == [name, name]
    assert generation(engine, name) == 2
    with engine.connect() as connection:
        assert published(connection, name)[table] == ["a", "b", "c", "d"]


def test_autocommit_entry_commits_publication_wake_before_later_failure(
    publication_database,
) -> None:
    """A later migration error cannot undo a preceding commit or permit its replay."""
    engine, listener, name, table = publication_database
    with (
        pytest.raises(LockLossAfterCommit),
        engine.connect() as connection,
        publication_notifications(connection, name) as arm,
        replay_only_from_a_stamp(connection),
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
                replay_only_from_a_stamp(connection),
            ):
                arm()
                connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN c int")
                if attempts == 1:
                    connection.exec_driver_sql(f"INSERT INTO {table} (a) VALUES (1)")
                connection.commit()

        def skip_retry_delay(_: float) -> None:
            """Keep the isolated retry test free of waiting."""

        upgrade_until_applied(upgrade, sleep=skip_retry_delay)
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

    def publication_document() -> dict:
        """Select the fixture publication and its granted column."""
        return {
            "publication": name,
            "tables": [{"table": table, "columns": ["a"]}],
        }

    monkeypatch.setattr(zero_publication, "load_document", publication_document)
    script = Path(__file__).resolve().parents[3] / "infra/zero/bootstrap.py"
    sql = runpy.run_path(str(script))["bootstrap_sql"]("pg_signal_backend", "ge_test")
    ddl = sql[sql.index("CREATE PUBLICATION") : sql.index("COMMIT;")]
    assert ddl.index("ALTER PUBLICATION") < ddl.index("SELECT pg_notify")
    assert ddl.index("zero_publication_revisions") < ddl.index("SELECT pg_notify")
    columns = ("name", "generation")
    privilege = sa.text(
        "SELECT has_column_privilege('pg_signal_backend', "
        "'public.zero_publication_revisions', :column, 'SELECT')"
    )
    with engine.begin() as connection:
        assert not connection.scalar(
            sa.text(
                "SELECT has_table_privilege('pg_signal_backend', "
                "'public.zero_publication_revisions', 'SELECT')"
            )
        )
        original = {
            column: connection.scalar(privilege, {"column": column})
            for column in columns
        }
        connection.exec_driver_sql(
            "REVOKE SELECT (name, generation) ON public.zero_publication_revisions "
            "FROM pg_signal_backend"
        )
        assert not any(
            connection.scalar(privilege, {"column": column}) for column in columns
        )
        assert (
            connection.scalar(
                sa.text(
                    "SELECT generation FROM public.zero_publication_revisions "
                    "WHERE name = :name"
                ),
                {"name": name},
            )
            is None
        )
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(ddl)
            assert notifications(listener) == []
        assert notifications(listener) == [name]
        assert generation(engine, name) == 1
        with engine.connect() as connection:
            assert all(
                connection.scalar(privilege, {"column": column}) for column in columns
            )
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP PUBLICATION IF EXISTS {name}")
            connection.execute(
                sa.text(
                    "DELETE FROM public.zero_publication_revisions WHERE name = :name"
                ),
                {"name": name},
            )
            connection.exec_driver_sql(
                "REVOKE SELECT (name, generation) ON public.zero_publication_revisions "
                "FROM pg_signal_backend"
            )
            for column in columns:
                if original[column]:
                    connection.exec_driver_sql(
                        f"GRANT SELECT ({column}) ON public.zero_publication_revisions "
                        "TO pg_signal_backend"
                    )
