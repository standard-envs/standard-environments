"""The board timing script runs only against a local `ge_test*` database."""

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from scripts import time_board_rebuild

ACCEPTED = [
    "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_board_timing",
    "postgresql+asyncpg://ge:ge@127.0.0.1/ge_test",
    "postgresql+psycopg://ge:ge@[::1]:5432/ge_test_eq01",
]
REFUSED = [
    pytest.param(
        "postgresql+asyncpg://ge:ge@db.example.com/ge_test_x", id="remote-host"
    ),
    pytest.param("postgresql+asyncpg://ge:ge@localhost:5432/ge", id="not-a-test-db"),
    pytest.param("postgresql+asyncpg://ge:ge@localhost/ge_test_x/y", id="extra-path"),
    pytest.param("postgresql+asyncpg://ge:ge@localhost/ge_test_X", id="uppercase-name"),
    pytest.param("postgresql+asyncpg://ge:ge@localhost/ge_test_x?host=/s", id="query"),
    pytest.param("postgresql+asyncpg://ge:ge@localhost/ge_test_x#frag", id="fragment"),
    pytest.param("mysql://ge:ge@localhost:3306/ge_test_x", id="other-scheme"),
    pytest.param("postgresql://ge:ge@localhost/ge_test_x", id="sync-driver"),
]


@pytest.mark.parametrize("dsn", ACCEPTED)
def test_a_local_test_database_url_is_the_one_the_script_uses(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A local `ge_test*` URL is returned as given, whichever driver names it."""
    monkeypatch.setenv("GE_API_TEST_DATABASE_URL", dsn)
    assert time_board_rebuild.local_dsn() == dsn


@pytest.mark.parametrize("dsn", ACCEPTED)
def test_every_accepted_url_builds_the_async_engine_the_script_times_with(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The script opens `create_async_engine` on the URL it accepted, so a URL that
    names a synchronous driver must be refused up front, not fail after the copy."""
    monkeypatch.setenv("GE_API_TEST_DATABASE_URL", dsn)
    create_async_engine(time_board_rebuild.local_dsn())


@pytest.mark.parametrize("dsn", REFUSED)
def test_any_other_database_url_is_refused(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A remote host, a database not named `ge_test*`, a query, a fragment or another
    scheme stops the script before it creates a database."""
    monkeypatch.setenv("GE_API_TEST_DATABASE_URL", dsn)
    with pytest.raises(ValueError, match="local ge_test database"):
        time_board_rebuild.local_dsn()


def test_the_scripts_own_default_is_a_local_test_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no URL set the script's default passes its own guard."""
    monkeypatch.delenv("GE_API_TEST_DATABASE_URL", raising=False)
    assert time_board_rebuild.local_dsn() == time_board_rebuild.DEFAULT_DSN
