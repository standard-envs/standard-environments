"""The sibling databases the race and durability suites keep between runs."""

from __future__ import annotations

import sqlalchemy as sa
from harbor_dataset_test_support import create_second_database

from ge_api.db.schema_revision import ALEMBIC_HEAD


def _stamped(url: str) -> list[str]:
    """The revisions *url*'s database is stamped at."""
    engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
    try:
        with engine.connect() as connection:
            return list(
                connection.scalars(sa.text("SELECT version_num FROM alembic_version"))
            )
    finally:
        engine.dispose()


def test_a_sibling_another_branch_migrated_is_rebuilt(migrated_database: str) -> None:
    """A sibling stamped at a revision this checkout lacks is dropped and migrated
    again, where an upgrade would fail on the unknown revision."""
    url = create_second_database(
        migrated_database, suffix="stale_head", purpose="the stale-head test"
    )
    engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = 'feedfacecafe'")
            )
    finally:
        engine.dispose()

    again = create_second_database(
        migrated_database, suffix="stale_head", purpose="the stale-head test"
    )

    assert again == url
    assert _stamped(again) == [ALEMBIC_HEAD]
