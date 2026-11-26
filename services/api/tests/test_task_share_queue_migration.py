"""The task share queue triggers install and drop with their own revision."""

import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

BEFORE = "7d41c0e9a5b3"
QUEUE = {"score_refresh_insert", "score_refresh_delete"}


def test_task_share_queue_triggers_roundtrip(database_url):
    """Downgrade drops the two queue triggers and no other task_shares trigger."""
    with temporary_migrated_database(database_url, purpose="share-queue") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))

        def triggers() -> set[str]:
            """The user triggers task_shares has, as PostgreSQL reports them."""
            with engine.connect() as connection:
                return set(
                    connection.scalars(
                        sa.text(
                            "SELECT tgname FROM pg_trigger "
                            "WHERE tgrelid = 'task_shares'::regclass "
                            "AND NOT tgisinternal"
                        )
                    )
                )

        try:
            others = triggers() - QUEUE
            assert triggers() >= QUEUE
            assert "trg_skill2env_shares" in others
            command.downgrade(config, BEFORE)
            assert triggers() == others
            command.upgrade(config, "head")
            assert triggers() == others | QUEUE
        finally:
            engine.dispose()
