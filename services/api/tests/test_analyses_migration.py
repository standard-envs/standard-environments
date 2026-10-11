"""Migration e4b7c2a91d35: round analyses become round-target rows of `analyses`."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_round_identity_migration import (
    DOCUMENT,
    _alembic,
    _dataset,
    _insert_round,
    _insert_trial,
    _whole,
)

from ge_api.testing import temporary_migrated_database

BEFORE = "3f1c9d2e7a40"
COLUMNS = (
    "analysis_id, round_id, round_revision, membership_digest, manifest_digest, "
    "file_count, unpacked_bytes, producer, model, submitted_by"
)


@pytest.fixture
def migration_database(database_url: str) -> Iterator[str]:
    """A physical database at head this test may move between revisions."""
    with temporary_migrated_database(database_url, purpose="analyses-targets") as url:
        yield url


async def test_round_analyses_survive_the_upgrade_and_the_downgrade(
    migration_database: str,
) -> None:
    """A stored round analysis reads back unchanged as a round target after upgrade,
    and downgrade returns it to `round_analyses` with every column intact."""
    from alembic import command

    dataset = await _dataset(migration_database)
    config = _alembic(migration_database)
    command.downgrade(config, BEFORE)
    engine = sa.create_engine(migration_database.replace("+asyncpg", "+psycopg"))
    try:
        with engine.begin() as conn:
            trial = _insert_trial(conn, DOCUMENT)
            round_id = _insert_round(
                conn,
                dataset,
                [trial],
                _whole(DOCUMENT),
                datetime(2026, 10, 8, tzinfo=UTC),
            )
            row = (
                uuid4(),
                round_id,
                1,
                "sha256:" + "1" * 64,
                "sha256:" + "2" * 64,
                3,
                4096,
                "run-analysis@0.2.0",
                "claude-opus-5-5",
                "dev-admin",
            )
            conn.execute(
                sa.text(
                    f"INSERT INTO round_analyses ({COLUMNS}) VALUES "
                    "(:a, :b, :c, :d, :e, :f, :g, :h, :i, :j)"
                ),
                dict(zip("abcdefghij", row, strict=True)),
            )

        command.upgrade(config, "head")
        with engine.connect() as conn:
            upgraded = conn.execute(
                sa.text(f"SELECT {COLUMNS}, target_kind, group_id FROM analyses")
            ).all()
        assert [tuple(found) for found in upgraded] == [(*row, "round", None)]

        command.downgrade(config, BEFORE)
        with engine.connect() as conn:
            restored = conn.execute(
                sa.text(f"SELECT {COLUMNS} FROM round_analyses")
            ).all()
        assert [tuple(found) for found in restored] == [row]
    finally:
        with engine.begin() as conn:
            for table in ("round_analyses", "completed_rounds", "trials"):
                conn.execute(sa.text(f"DELETE FROM {table}"))
        command.upgrade(config, "head")
        engine.dispose()
