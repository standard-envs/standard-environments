"""Migration 3c5e91a7d2b4: the round registry's marks, seeded one per dataset."""

from __future__ import annotations

from argparse import Namespace
from collections.abc import Iterator
from uuid import UUID

import pytest
import sqlalchemy as sa
from dataset_reads_api_support import _member, _publication
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ge_api.db.tables.identity import User
from ge_api.testing import API_ROOT, temporary_migrated_database
from ge_core.ports.identity import Role

BEFORE = "f6b967361a4f"
REVISION = "3c5e91a7d2b4"


@pytest.fixture
def migration_database(database_url: str) -> Iterator[str]:
    """A physical database at head this test may move between revisions."""
    with temporary_migrated_database(database_url, purpose="round-marks") as url:
        yield url


def _alembic(url: str):
    """Alembic aimed at `url` through the documented `-x url=` override."""
    from alembic.config import Config

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    config.cmd_opts = Namespace(x=[f"url={url}"])
    return config


async def _datasets(url: str) -> tuple[UUID, UUID]:
    """A published dataset with two tasks and one with none, as their ids."""
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine)() as session:
            session.add(User(user_id="dev-admin", role=Role.ADMIN))
            await session.flush()
            full = await _publication(session, name="full", seed="full", task_count=2)
            for ordinal in range(2):
                await _member(session, full, ordinal=ordinal, seed="full")
            # A committed dataset must bind each app identity; these tasks name none.
            await session.execute(
                sa.text("UPDATE canonical_dataset_tasks SET app_identities = '{}'")
            )
            empty = await _publication(
                session, name="empty", seed="empty", task_count=0
            )
            await session.commit()
            return full, empty
    finally:
        await engine.dispose()


async def test_the_upgrade_marks_each_dataset_with_tasks_once_and_downgrade_drops_them(
    migration_database: str,
) -> None:
    """A dataset with tasks gets one mark however many tasks it has, one with none
    gets none, and the downgrade drops the table."""
    from alembic import command

    full, _ = await _datasets(migration_database)
    config = _alembic(migration_database)
    engine = sa.create_engine(migration_database.replace("+asyncpg", "+psycopg"))
    try:
        command.downgrade(config, BEFORE)
        with engine.connect() as conn:
            assert (
                conn.scalar(sa.text("SELECT to_regclass('round_registry_marks')"))
                is None
            )

        command.upgrade(config, REVISION)

        with engine.connect() as conn:
            marked = conn.scalars(
                sa.text("SELECT dataset_id FROM round_registry_marks")
            ).all()
        assert marked == [full]
    finally:
        engine.dispose()
