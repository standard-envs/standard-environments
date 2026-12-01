"""Proofs for destructive-test database isolation."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from psycopg import errors as pg_errors

from ge_api import testing
from ge_api.testing import ensure_database, temporary_migrated_database


class _InterruptedTest(RuntimeError):
    pass


class _MissingDatabaseResult:
    def scalar(self):
        return None


def test_mixed_api_worker_api_keeps_the_migrated_database() -> None:
    """A worker fixture between API tests must not erase their migrated database."""
    base = sa.engine.make_url(testing.test_database_url())
    name = f"ge_test_mix_{uuid4().hex[:12]}"
    env = os.environ.copy()
    env["GE_API_TEST_DATABASE_URL"] = base.set(database=name).render_as_string(
        hide_password=False
    )
    worker = env.get("PYTEST_XDIST_WORKER")
    env["PYTEST_XDIST_WORKER"] = worker if worker and worker != "master" else "gw0"
    env.pop("PYTEST_CURRENT_TEST", None)
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "--tb=short",
                "services/api/tests/test_trial_keys.py::test_an_added_grading_is_keyed_to_the_owner_of_the_run_it_grades",
                "services/worker/tests/test_billing_job.py::test_a_pass_prices_the_lines_it_imported",
                "services/api/tests/test_trial_keys.py::test_an_owner_only_trial_holds_its_submitters_key_and_no_other",
            ],
            cwd=Path(__file__).resolve().parents[3],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout
        assert "3 passed" in result.stdout
    finally:
        admin = testing._admin_engine(base)
        try:
            with admin.connect() as connection:
                owned = connection.scalars(
                    sa.text(
                        "SELECT datname FROM pg_database "
                        "WHERE starts_with(datname, :prefix)"
                    ),
                    {"prefix": f"{name}_"},
                ).all()
                for database in owned:
                    testing._drop(connection, database)
        finally:
            admin.dispose()


def test_api_app_does_not_inherit_platform_gateway_configuration(api_app) -> None:
    assert api_app.state.services.litellm_proxy is None
    assert api_app.state.services.gateway_route_lifecycle is None


class _DatabaseCreationConnection:
    def __init__(self, failures: list[sa.exc.SQLAlchemyError]) -> None:
        self.failures = failures
        self.create_attempts = 0

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def execute(self, statement, _parameters=None):
        if "pg_database" in str(statement):
            return _MissingDatabaseResult()
        self.create_attempts += 1
        if self.failures:
            raise self.failures.pop(0)
        return None


class _DatabaseCreationEngine:
    def __init__(self, connection: _DatabaseCreationConnection) -> None:
        self.connection = connection

    def connect(self) -> _DatabaseCreationConnection:
        return self.connection

    def dispose(self) -> None:
        return None


def _database_error(
    error_type: type[sa.exc.DBAPIError], driver_error: BaseException
) -> sa.exc.DBAPIError:
    return error_type("CREATE DATABASE", {}, driver_error)


def _database_creation_boundary(
    monkeypatch: pytest.MonkeyPatch,
    failures: list[sa.exc.SQLAlchemyError],
) -> tuple[_DatabaseCreationConnection, list[float]]:
    connection = _DatabaseCreationConnection(failures)
    monkeypatch.setattr(
        testing.sa,
        "create_engine",
        lambda *_args, **_kwargs: _DatabaseCreationEngine(connection),
    )
    sleeps: list[float] = []
    monkeypatch.setattr(testing.time, "sleep", sleeps.append)
    return connection, sleeps


def test_database_creation_accepts_duplicate_sqlstate_without_matching_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, sleeps = _database_creation_boundary(
        monkeypatch,
        [
            _database_error(
                sa.exc.ProgrammingError,
                pg_errors.DuplicateDatabase("localized or driver-specific text"),
            )
        ],
    )

    ensure_database("postgresql+asyncpg://ge:ge@localhost:5432/ge_test_136")

    assert connection.create_attempts == 1
    assert sleeps == []


def test_database_creation_does_not_trust_duplicate_message_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = _database_error(
        sa.exc.ProgrammingError,
        RuntimeError("database already exists"),
    )
    connection, sleeps = _database_creation_boundary(monkeypatch, [error])

    with pytest.raises(sa.exc.ProgrammingError) as raised:
        ensure_database("postgresql+asyncpg://ge:ge@localhost:5432/ge_test_136")

    assert raised.value is error
    assert connection.create_attempts == 1
    assert sleeps == []


def test_database_creation_retries_object_in_use_sqlstate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, sleeps = _database_creation_boundary(
        monkeypatch,
        [
            _database_error(
                sa.exc.OperationalError,
                pg_errors.ObjectInUse("localized or driver-specific text"),
            )
        ],
    )

    ensure_database("postgresql+asyncpg://ge:ge@localhost:5432/ge_test_136")

    assert connection.create_attempts == 2
    assert sleeps == [0.2]


def test_database_creation_bounds_object_in_use_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors = [
        _database_error(sa.exc.OperationalError, pg_errors.ObjectInUse("busy"))
        for _ in range(10)
    ]
    connection, sleeps = _database_creation_boundary(monkeypatch, errors)

    with pytest.raises(sa.exc.OperationalError):
        ensure_database("postgresql+asyncpg://ge:ge@localhost:5432/ge_test_136")

    assert connection.create_attempts == 10
    assert sleeps == [0.2 * attempt for attempt in range(1, 10)]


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


def _tables(database_url: str) -> set[str]:
    engine = sa.create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        with engine.connect() as connection:
            return set(sa.inspect(connection).get_table_names())
    finally:
        engine.dispose()


def _drop_templates_of(base_url: str) -> None:
    base = sa.engine.make_url(base_url)
    admin = base.set(database="postgres", drivername="postgresql+psycopg")
    engine = sa.create_engine(admin, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as connection:
            for name in connection.scalars(
                sa.text(
                    "SELECT datname FROM pg_database WHERE starts_with(datname, :p)"
                ),
                {"p": f"{base.database}_tp"},
            ).all():
                connection.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}"'))
    finally:
        engine.dispose()


def test_an_added_migration_reaches_databases_cloned_after_it(
    database_url: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The template is keyed on the migrations, so a new one is never cloned stale."""
    import shutil

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    api_root = tmp_path / "api"
    api_root.mkdir()
    shutil.copy(testing.API_ROOT / "alembic.ini", api_root / "alembic.ini")
    shutil.copytree(testing.API_ROOT / "migrations", api_root / "migrations")
    config = Config(str(api_root / "alembic.ini"))
    config.set_main_option("script_location", str(api_root / "migrations"))
    head = ScriptDirectory.from_config(config).get_current_head()
    monkeypatch.setattr(testing, "API_ROOT", api_root)
    base = sa.engine.make_url(database_url)
    probe_base = base.set(database=f"{base.database}_tplprobe").render_as_string(
        hide_password=False
    )
    try:
        with temporary_migrated_database(probe_base, purpose="before") as url:
            assert "template_probe" not in _tables(url)
        (api_root / "migrations" / "versions" / "9999_template_probe.py").write_text(
            f'revision = "templateprobe"\ndown_revision = "{head}"\n'
            "from alembic import op\n\n\n"
            "def upgrade():\n"
            '    op.execute("CREATE TABLE template_probe (id integer)")\n\n\n'
            "def downgrade():\n"
            '    op.execute("DROP TABLE template_probe")\n'
        )
        with temporary_migrated_database(probe_base, purpose="after") as url:
            assert "template_probe" in _tables(url)
    finally:
        _drop_templates_of(probe_base)


def test_isolated_databases_are_clones_of_one_migrated_template(
    database_url: str,
) -> None:
    with (
        temporary_migrated_database(database_url, purpose="first") as first,
        temporary_migrated_database(database_url, purpose="second") as second,
    ):
        assert first != second
        assert _tables(first) == _tables(second)
        assert "alembic_version" in _tables(first)
    assert testing.migrated_template(database_url).startswith(
        f"{sa.engine.make_url(database_url).database[:46]}_tpl_"
    )


def test_long_base_names_sharing_a_prefix_never_share_a_template() -> None:
    first = "ge_test_" + "a" * 40 + "_gw1"
    second = "ge_test_" + "a" * 40 + "_gw10"

    stems = {testing._template_stem(first), testing._template_stem(second)}

    assert len(stems) == 2
    assert all(len(stem) + len("_tpl_") + 12 <= 63 for stem in stems)


def test_long_parent_names_differing_past_42_chars_keep_distinct_children() -> None:
    """Child names keep distinct identities even when parents share a 42+ prefix."""
    short = "ge_test_short"
    assert testing.database_prefix(short, len("_mconftest_gw98")) == short

    for padding in (35, 45):
        first = "ge_test_" + "a" * padding + "_gw1"
        second = "ge_test_" + "a" * padding + "_gw2"
        children = {
            f"{testing.database_prefix(parent, len('_mconftest_gw98'))}_mconftest"
            for parent in (first, second)
        }
        assert len(children) == 2
        assert all(len(f"{child}_gw98") <= 63 for child in children)


def test_a_scratch_create_retries_while_a_sibling_copies_template1() -> None:
    """CodeRabbit: xdist workers build their templates at once, and CREATE DATABASE
    fails with ObjectInUse while a sibling copies template1; it retried only in
    `ensure_database`."""
    from types import SimpleNamespace

    import sqlalchemy as sa
    from psycopg import errors as pg_errors

    from ge_api import testing

    busy = sa.exc.OperationalError(
        "CREATE DATABASE", {}, SimpleNamespace(sqlstate=pg_errors.ObjectInUse.sqlstate)
    )
    calls: list[str] = []

    class Connection:
        def execute(self, statement):
            calls.append(str(statement))
            if len(calls) < 3:
                raise busy

    testing._create_database(Connection(), "ge_test_x_tpb_1", sleep=lambda _: None)

    assert calls == ['CREATE DATABASE "ge_test_x_tpb_1"'] * 3


def _fixture_request() -> pytest.FixtureRequest:
    """Give direct fixture calls a stash separate from the running suite."""
    return cast(
        pytest.FixtureRequest,
        SimpleNamespace(config=SimpleNamespace(stash=pytest.Stash())),
    )


def test_each_lane_recreates_a_database_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Each distinct lane is recreated once, even when multiple suites ask for it."""
    recreated: list[str] = []
    monkeypatch.setattr(
        testing, "recreate_worker_database", lambda url, worker: recreated.append(url)
    )
    monkeypatch.setattr(testing, "configure_test_database_url", lambda url: None)
    monkeypatch.setenv(
        "GE_API_TEST_DATABASE_URL",
        "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_x",
    )
    urls = []
    isolated = _fixture_request()
    real = set(request.config.stash.get(testing._WORKER_DATABASES, set()))
    for lane in ("gw0", "gw1"):
        monkeypatch.setenv("PYTEST_XDIST_WORKER", lane)
        urls.append(testing.database_url.__wrapped__(isolated))
        assert testing.database_url.__wrapped__(isolated) == urls[-1]
    assert urls[0] != urls[1] and recreated == urls
    assert request.config.stash.get(testing._WORKER_DATABASES, set()) == real
    assert [sa.engine.make_url(u).database for u in urls] == [
        "ge_test_x_gw0",
        "ge_test_x_gw1",
    ]


def test_worker_database_is_retried_after_recreation_fails(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """A failed setup is not recorded as an initialized worker database."""
    attempts: list[str] = []

    def recreate(url: str, worker: str) -> None:
        """Fail the first setup and allow the next one."""
        attempts.append(url)
        if len(attempts) == 1:
            raise RuntimeError("failed to recreate")

    monkeypatch.setattr(testing, "recreate_worker_database", recreate)
    monkeypatch.setattr(testing, "configure_test_database_url", lambda url: None)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    monkeypatch.setenv(
        "GE_API_TEST_DATABASE_URL",
        "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_retry_fixture",
    )
    isolated = _fixture_request()
    real = set(request.config.stash.get(testing._WORKER_DATABASES, set()))
    with pytest.raises(RuntimeError, match="failed to recreate"):
        testing.database_url.__wrapped__(isolated)
    assert testing.database_url.__wrapped__(isolated) == attempts[0]
    assert attempts == [attempts[0], attempts[0]]
    assert request.config.stash.get(testing._WORKER_DATABASES, set()) == real


def test_migrated_database_reuses_only_successful_migrations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fixture registrations share a completed migration for a given database URL."""
    attempted: list[sa.URL] = []

    def migrate(url: sa.URL) -> None:
        """Give the first migration a failure and let later attempts complete."""
        attempted.append(url)
        if len(attempted) == 1:
            raise RuntimeError("migration failed")

    monkeypatch.setattr(testing, "_MIGRATED_SESSION_DATABASES", set(), raising=False)
    monkeypatch.setattr(testing, "migrate_test_database", migrate)
    first = "postgresql+asyncpg://ge:ge@[::1]:5432/ge_test_first"
    second = "postgresql+asyncpg://ge:ge@[::1]:5432/ge_test_second"
    setup = testing.migrated_database.__wrapped__

    with pytest.raises(RuntimeError, match="migration failed"):
        setup(first)
    assert setup(first) == first
    assert setup(first) == first
    assert setup(second) == second
    assert setup(second) == second
    assert attempted == list(map(sa.engine.make_url, (first, first, second)))


def test_a_clone_outlasts_the_servers_statement_timeout(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The local `postgres` database caps statements at a minute; a FILE_COPY clone
    waits on a checkpoint under parallel lanes (a 2026-11-11 gate lost one)."""
    testing.migrated_template(migrated_database)
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=1")

    with temporary_migrated_database(migrated_database, purpose="timeout") as url:
        assert "_timeout_" in url


def _table_autovacuum_state(
    database_url: str,
) -> list[tuple[str, float, list[str] | None, bool, bool, bool]]:
    """Return table statistics and autovacuum state for every ordinary public table."""
    engine = sa.create_engine(
        database_url.replace("+asyncpg", "+psycopg"), poolclass=sa.pool.NullPool
    )
    try:
        with engine.connect() as connection:
            rows = connection.execute(
                sa.text(
                    "SELECT c.relname, c.reltuples, c.reloptions, "
                    "s.last_analyze IS NOT NULL, s.last_autoanalyze IS NOT NULL, "
                    "s.last_autovacuum IS NOT NULL "
                    "FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid "
                    "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                    "ORDER BY c.relname"
                )
            ).all()
            return [
                (name, float(tuples), options, analyzed, autoanalyzed, autovacuumed)
                for name, tuples, options, analyzed, autoanalyzed, autovacuumed in rows
            ]
    finally:
        engine.dispose()


def _assert_autovacuum_disabled(
    database_url: str,
    *,
    require_unanalyzed: bool = True,
    expected_tuples: dict[str, float] | None = None,
) -> dict[str, float]:
    """Assert every public table disables autovacuum and stays un-autoanalyzed."""
    rows = _table_autovacuum_state(database_url)
    assert rows
    missing = [
        name
        for name, _tuples, options, _analyzed, _autoanalyzed, _autovacuumed in rows
        if "autovacuum_enabled=false" not in (options or ())
    ]
    assert missing == []
    tuples_by_table = {name: tuples for name, tuples, *_rest in rows}
    if require_unanalyzed:
        auto = [
            name
            for name, _tuples, _options, _analyzed, autoanalyzed, autovacuumed in rows
            if autoanalyzed or autovacuumed
        ]
        assert auto == []
        if expected_tuples is not None:
            assert tuples_by_table == expected_tuples
        else:
            analyzed = {
                name: tuples
                for name, tuples, _options, manually_analyzed, _aa, _av in rows
                if tuples != -1.0 and not manually_analyzed
            }
            assert analyzed == {}
    return tuples_by_table


def _legacy_migrations_digest() -> str:
    """Compute the pre-change migrations-only template digest."""
    import hashlib

    root = testing.API_ROOT / "migrations"
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()[:12]


def test_worker_and_cloned_databases_disable_autovacuum_on_app_tables(
    migrated_database: str,
) -> None:
    """Test databases disable autovacuum and reset stale stats on PG 18+."""
    _assert_autovacuum_disabled(migrated_database, require_unanalyzed=False)

    base = sa.engine.make_url(migrated_database)
    assert base.database is not None
    probe_name = (
        f"{testing.database_prefix(base.database, len('_avprobe_gw99'))}_avprobe"
    )
    probe_base = base.set(database=probe_name).render_as_string(hide_password=False)
    worker_url = testing.worker_database_url(probe_base, "gw99")
    worker_name = sa.engine.make_url(worker_url).database
    assert worker_name is not None
    stale_template = (
        f"{testing._template_stem(probe_name)}_tpl_{_legacy_migrations_digest()}"
    )
    admin = sa.create_engine(
        base.set(database="postgres", drivername="postgresql+psycopg"),
        isolation_level="AUTOCOMMIT",
        poolclass=sa.pool.NullPool,
    )
    try:
        with admin.connect() as connection:
            testing._create_database(connection, stale_template)
        testing.recreate_worker_database(worker_url, "gw99")
        testing.migrate_test_database(sa.engine.make_url(worker_url))
        expected_tuples = _assert_autovacuum_disabled(worker_url)

        # Simulate a reused test database that was vacuumed/analyzed on an earlier run.
        reused_engine = sa.create_engine(
            worker_url.replace("+asyncpg", "+psycopg"),
            isolation_level="AUTOCOMMIT",
            poolclass=sa.pool.NullPool,
        )
        try:
            with reused_engine.connect() as connection:
                connection.execute(
                    sa.text("ALTER TABLE run_groups RESET (autovacuum_enabled)")
                )
                connection.execute(sa.text("VACUUM (ANALYZE) run_groups"))
                connection.execute(sa.text("ANALYZE jobs"))
                connection.execute(sa.text("ANALYZE tasks"))
                connection.execute(sa.text("ANALYZE trials"))
                stale_tuples = connection.scalar(
                    sa.text(
                        "SELECT reltuples FROM pg_class WHERE relname = 'run_groups'"
                    )
                )
                assert stale_tuples == 0.0
                clears_stats = (reused_engine.dialect.server_version_info or ()) >= (
                    18,
                )
        finally:
            reused_engine.dispose()

        def with_auto_maintenance(
            _conn, _cursor, statement, parameters, _context, _executemany
        ):
            """Expose synthetic autoanalyze/autovacuum timestamps to the cleanup SQL."""
            target = "LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid"
            if target not in statement:
                return statement, parameters
            replacement = (
                "LEFT JOIN ("
                "SELECT relid, last_vacuum, "
                "CASE WHEN relname = 'tasks' THEN now() ELSE last_autovacuum END "
                "AS last_autovacuum, "
                "last_analyze, "
                "CASE WHEN relname = 'jobs' THEN now() ELSE last_autoanalyze END "
                "AS last_autoanalyze "
                "FROM pg_catalog.pg_stat_user_tables"
                ") s ON s.relid = c.oid"
            )
            return statement.replace(target, replacement, 1), parameters

        sa.event.listen(
            sa.Engine, "before_cursor_execute", with_auto_maintenance, retval=True
        )
        try:
            testing.migrate_test_database(sa.engine.make_url(worker_url))
        finally:
            sa.event.remove(sa.Engine, "before_cursor_execute", with_auto_maintenance)
        reused_rows = dict(
            (name, (tuples, options))
            for name, tuples, options, *_rest in _table_autovacuum_state(worker_url)
        )
        cleared_tuples = -1.0 if clears_stats else 0.0
        assert reused_rows["run_groups"][0] == cleared_tuples
        assert "autovacuum_enabled=false" in (reused_rows["run_groups"][1] or ())
        assert reused_rows["jobs"][0] == cleared_tuples
        assert reused_rows["tasks"][0] == cleared_tuples
        assert reused_rows["trials"][0] == 0.0

        with temporary_migrated_database(probe_base, purpose="autovacuum") as cloned:
            _assert_autovacuum_disabled(cloned, expected_tuples=expected_tuples)
        assert not _database_exists(
            base.set(database=stale_template).render_as_string(hide_password=False)
        )
    finally:
        with admin.connect() as connection:
            testing._drop(connection, worker_name)
        admin.dispose()
        _drop_templates_of(probe_base)


def test_upgrade_starts_with_the_version_table_autovacuum_off(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`alembic_version` already has autovacuum off when the first revision runs."""
    base = sa.engine.make_url(database_url)
    assert base.database is not None
    prefix = testing.database_prefix(base.database, len("_vtab_") + 8)
    scratch_name = f"{prefix}_vtab_{uuid4().hex[:8]}"
    scratch = base.set(database=scratch_name)
    probe = sa.create_engine(
        scratch.set(drivername="postgresql+psycopg"), poolclass=sa.pool.NullPool
    )
    seen: list[list[str] | None] = []

    def record_version_table_options(*_args, **_kwargs) -> None:
        """Stand in for `upgrade`, noting the options its first revision would find."""
        with probe.connect() as connection:
            seen.append(
                connection.scalar(
                    sa.text(
                        "SELECT reloptions FROM pg_class "
                        "WHERE relname = 'alembic_version'"
                    )
                )
            )

    # A finding that stubbing `upgrade` leaves this test hollow is invalid: autovacuum
    # cannot be made to run on demand (its naptime is cluster-wide), so this checks the
    # precondition, `alembic_version` already off when the upgrade starts, and the
    # end-to-end test above reads the timestamps after a real upgrade.
    monkeypatch.setattr(command, "upgrade", record_version_table_options)
    admin = sa.create_engine(
        base.set(database="postgres", drivername="postgresql+psycopg"),
        isolation_level="AUTOCOMMIT",
        poolclass=sa.pool.NullPool,
    )
    try:
        with admin.connect() as connection:
            testing._create_database(connection, scratch_name)
        testing._upgrade_to_head(scratch)
        assert seen == [["autovacuum_enabled=false"]]
    finally:
        probe.dispose()
        with admin.connect() as connection:
            testing._drop(connection, scratch_name)
        admin.dispose()


def test_autovacuum_disable_refuses_non_test_databases(migrated_database: str) -> None:
    """Autovacuum configuration refuses any database outside `ge_test*`."""
    url = sa.engine.make_url(migrated_database)

    for name in ("postgres", "ge", "ge_production", "ge_test-x"):
        with pytest.raises(ValueError, match="only a ge_test database"):
            testing._disable_autovacuum(url.set(database=name))


@pytest.mark.parametrize(
    ("version_info", "clears_stats"),
    [((17, 6), False), ((18, 0), True)],
)
def test_autovacuum_stats_reset_is_gated_on_server_version(
    monkeypatch: pytest.MonkeyPatch,
    version_info: tuple[int, ...],
    clears_stats: bool,
) -> None:
    """Only servers at PostgreSQL 18 or newer run `pg_clear_relation_stats`."""
    from types import SimpleNamespace

    executed: list[str] = []

    # Method docstrings stay on _Connection and _Engine: CLAUDE.md Code rule 2
    # requires a docstring on every function, method, and class.
    class _Connection:
        """Fake connection recording executed statements."""

        def __enter__(self):
            """Enter context manager."""
            return self

        def __exit__(self, *_args) -> None:
            """Exit context manager."""
            return None

        def execute(self, statement) -> None:
            """Record *statement*'s SQL string."""
            executed.append(str(statement))

    class _Engine:
        """Fake engine exposing a fixed server version."""

        dialect = SimpleNamespace(server_version_info=version_info)

        def connect(self) -> _Connection:
            """Return a recording connection."""
            return _Connection()

        def dispose(self) -> None:
            """No-op dispose."""
            return None

    monkeypatch.setattr(testing.sa, "create_engine", lambda *_a, **_kw: _Engine())
    testing._disable_autovacuum(
        sa.engine.make_url("postgresql+asyncpg://ge:ge@localhost:5432/ge_test_18")
    )
    expected = (
        [testing._DISABLE_AUTOVACUUM_SQL, testing._CLEAR_STALE_STATS_SQL]
        if clears_stats
        else [testing._DISABLE_AUTOVACUUM_SQL]
    )
    assert executed == expected


class _NoWaitObserver:
    """An observer session that never sees a backend waiting on a lock."""

    async def scalar(self, _statement):
        """Report no waiting sessions."""
        return 0

    async def rollback(self) -> None:
        """End the read transaction."""


async def test_lock_wait_check_surfaces_the_request_failure() -> None:
    """A request that fails before waiting raises its own error, not SetupStop."""

    async def fails() -> None:
        """Fail the request before it waits on a lock."""
        raise _InterruptedTest("request failed")

    pending = asyncio.ensure_future(fails())
    await asyncio.sleep(0)
    with pytest.raises(_InterruptedTest, match="request failed"):
        await testing.some_lock_waits(_NoWaitObserver(), pending, holder=1)


async def test_lock_wait_check_stops_setup_when_the_request_never_waits() -> None:
    """A request that finishes cleanly without waiting still raises SetupStop."""
    pending = asyncio.ensure_future(asyncio.sleep(0))
    await asyncio.sleep(0.01)
    with pytest.raises(testing.SetupStop):
        await testing.some_lock_waits(_NoWaitObserver(), pending, holder=1)
