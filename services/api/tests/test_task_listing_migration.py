"""Recovery of a failed concurrent task-list index build."""

import pytest
import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database


def test_task_listing_migration_recovers_an_interrupted_index(
    database_url: str,
) -> None:
    """A failed concurrent build cannot strand the catalog-index migration."""
    from ge_core.ports.identity import Role

    with temporary_migrated_database(database_url, purpose="catalogindex") as url:
        config = _alembic_config(url)
        command.downgrade(config, "e4b7c2a91d35")
        engine = sa.create_engine(
            url.replace("+asyncpg", "+psycopg"), isolation_level="AUTOCOMMIT"
        )
        try:
            with engine.connect() as connection:
                schema = sa.MetaData()
                users = sa.Table("users", schema, autoload_with=connection)
                tasks = sa.Table("tasks", schema, autoload_with=connection)
                connection.execute(
                    sa.insert(users).values(user_id="index-test", role=Role.ADMIN)
                )
                connection.execute(
                    sa.insert(tasks),
                    [
                        {
                            "org": "index-test",
                            "name": f"task-{index}",
                            "version": 1,
                            "digest": f"sha256:{index:064x}",
                            "state": "draft",
                            "title": "Index test",
                            "contributor_id": "index-test",
                        }
                        for index in range(2)
                    ],
                )
                with pytest.raises(sa.exc.IntegrityError):
                    connection.execute(
                        sa.text(
                            "CREATE UNIQUE INDEX CONCURRENTLY ix_tasks_current_recent "
                            "ON tasks (contributor_id)"
                        )
                    )
                assert (
                    connection.scalar(
                        sa.text(
                            "SELECT indisvalid FROM pg_index "
                            "WHERE indexrelid = 'ix_tasks_current_recent'::regclass"
                        )
                    )
                    is False
                )
            command.upgrade(config, "head")
            with engine.connect() as connection:
                valid, definition = connection.execute(
                    sa.text(
                        "SELECT indisvalid, pg_get_indexdef(indexrelid) FROM pg_index "
                        "WHERE indexrelid = 'ix_tasks_current_recent'::regclass"
                    )
                ).one()
                assert valid
                assert "created_at DESC, task_id DESC" in definition
                assert "superseded_by_task_id IS NULL" in definition
        finally:
            engine.dispose()
