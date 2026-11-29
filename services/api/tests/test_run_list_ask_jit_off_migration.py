"""Migration e3b7c9a1d4f2: run_list_ask_* functions lose and regain jit=off."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

REVISION = "e3b7c9a1d4f2"
PARENT = "c8e4a17b93d6"
FUNCTIONS = sa.text(
    "SELECT p.proname, p.proconfig FROM pg_proc p "
    "WHERE p.proname ~ '^run_list_ask_' "
    "AND p.pronamespace = 'public'::regnamespace "
    "ORDER BY p.proname"
)


@pytest.fixture
def migration_database(database_url: str) -> Iterator[str]:
    """A physical database at head this test may move between revisions."""
    with temporary_migrated_database(database_url, purpose="run-list-ask-jit") as url:
        yield url


def _settings(engine: sa.Engine) -> list[tuple[str, list[str] | None]]:
    """Read the name and proconfig of every run_list_ask_* function."""
    with engine.connect() as connection:
        rows = connection.execute(FUNCTIONS).all()
    return [(name, proconfig) for name, proconfig in rows]


def test_downgrade_clears_jit_off_and_upgrade_reapplies_it(
    migration_database: str,
) -> None:
    """The parent revision leaves no jit=off entry; head puts it on the same
    functions."""
    config = _alembic_config(migration_database)
    engine = sa.create_engine(migration_database.replace("+asyncpg", "+psycopg"))
    try:
        command.downgrade(config, PARENT)
        downgraded = _settings(engine)
        assert downgraded
        for name, proconfig in downgraded:
            assert not proconfig or "jit=off" not in proconfig, name

        command.upgrade(config, REVISION)
        upgraded = _settings(engine)
        assert [name for name, _ in upgraded] == [name for name, _ in downgraded]
        for name, proconfig in upgraded:
            assert proconfig is not None and "jit=off" in proconfig, name
    finally:
        engine.dispose()
