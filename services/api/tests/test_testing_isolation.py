"""Proofs for destructive-test database isolation."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from psycopg import errors as pg_errors

from ge_api import testing
from ge_api.testing import ensure_database, temporary_migrated_database


class _InterruptedTest(RuntimeError):
    pass


class _MissingDatabaseResult:
    def scalar(self):
        return None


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
