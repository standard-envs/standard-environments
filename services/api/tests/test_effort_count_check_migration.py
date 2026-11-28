"""The effort-count check on `endpoint_models` is dropped, and restored on rollback."""

import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

PARENT = "b4d81f3c6e27"
REVISION = "9a3e5c71b2d4"
CHECK_NAME = "ck_endpoint_models_reasoning_efforts_bounded"


def _has_check(engine: sa.engine.Engine) -> bool:
    """Whether `endpoint_models` carries the effort-count check."""
    with engine.begin() as connection:
        return bool(
            connection.scalar(
                sa.text(
                    "SELECT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = :name "
                    "AND conrelid = 'endpoint_models'::regclass)"
                ),
                {"name": CHECK_NAME},
            )
        )


def test_the_effort_count_check_is_dropped_and_restored_on_rollback(
    database_url: str,
) -> None:
    """Head has no effort-count check; its parent has it back."""
    with temporary_migrated_database(database_url, purpose="effort-check") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            assert not _has_check(engine)
            command.downgrade(config, PARENT)
            assert _has_check(engine)
            command.upgrade(config, REVISION)
            assert not _has_check(engine)
        finally:
            engine.dispose()
