"""The page key table, its ask queue and their triggers survive a round trip."""

import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

PARENT = "e3a9c7d1f254"
REVISION = "f4b8d2e6a371"
TABLES = {"analyze_page_keys", "analyze_page_key_asks"}
#: The ask queue's wake, the task drop and the account ask: each function and trigger.
INSTALLED = sa.text(
    "SELECT (SELECT count(*) FROM pg_proc WHERE proname IN"
    " ('wake_analyze_page_key_asks', 'analyze_page_keys_narrow',"
    " 'ask_analyze_page_keys_account')),"
    " (SELECT count(*) FROM pg_trigger WHERE tgname IN"
    " ('analyze_page_key_asks_wake', 'analyze_page_keys_narrow',"
    " 'analyze_page_keys_account'))"
)
#: Whether a board row's delete trigger still names the page key table.
BOARD_DROP = sa.text(
    "SELECT prosrc LIKE '%analyze_page_keys%' FROM pg_proc"
    " WHERE proname = 'analyze_board_parts_drop'"
)


#: The revision that makes the account trigger's function drop before it asks.
ACCOUNT_DROP_REVISION = "a5c9e1f3b7d2"
#: Whether that function deletes the account's own page and board keys itself.
ACCOUNT_DROPS = sa.text(
    "SELECT prosrc LIKE '%DELETE FROM analyze_page_keys%'"
    " AND prosrc LIKE '%DELETE FROM analyze_board_keys%' FROM pg_proc"
    " WHERE proname = 'ask_analyze_page_keys_account'"
)


def test_account_key_drop_migration_round_trip(database_url: str) -> None:
    """Downgrade leaves the account trigger's function asking only, and upgrade makes
    it drop the account's own keys first."""
    with temporary_migrated_database(database_url, purpose="account-drop") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            # A downgrade stops at the revision it names, whatever the head.
            command.downgrade(config, ACCOUNT_DROP_REVISION)
            with engine.connect() as connection:
                assert connection.execute(ACCOUNT_DROPS).scalar_one() is True
            command.downgrade(config, REVISION)
            with engine.connect() as connection:
                assert connection.execute(ACCOUNT_DROPS).scalar_one() is False
            command.upgrade(config, ACCOUNT_DROP_REVISION)
            with engine.connect() as connection:
                assert connection.execute(ACCOUNT_DROPS).scalar_one() is True
        finally:
            engine.dispose()


def test_analyze_page_keys_migration_round_trip(database_url: str) -> None:
    """Downgrade drops both tables, their functions and triggers and nothing else, and
    upgrade restores them with the shape the key writers and the worker read."""
    with temporary_migrated_database(database_url, purpose="page-keys") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            # Pinned at its own revision first, so a later migration's tables stay out.
            command.downgrade(config, REVISION)
            with engine.connect() as connection:
                before = set(sa.inspect(connection).get_table_names()) - TABLES
            command.downgrade(config, PARENT)
            with engine.connect() as connection:
                assert set(sa.inspect(connection).get_table_names()) == before
                assert tuple(connection.execute(INSTALLED).one()) == (0, 0)
                assert connection.execute(BOARD_DROP).scalar_one() is False
            command.upgrade(config, REVISION)
            with engine.connect() as connection:
                inspector = sa.inspect(connection)
                assert set(inspector.get_table_names()) - TABLES == before
                asks = inspector.get_columns("analyze_page_key_asks")
                assert {column["name"] for column in asks} == {
                    "ask_id",
                    "board_id",
                    "benchmark_id",
                    "task_id",
                    "user_id",
                }
                keyed = inspector.get_pk_constraint("analyze_page_keys")
                assert keyed["constrained_columns"] == ["board_id", "page_id", "key"]
                assert tuple(connection.execute(INSTALLED).one()) == (3, 3)
                assert connection.execute(BOARD_DROP).scalar_one() is True
        finally:
            engine.dispose()
