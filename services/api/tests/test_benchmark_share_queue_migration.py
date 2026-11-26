"""The benchmark share queue trigger installs and drops with its own revision, and the
upgrade queues each member family of every share already stored."""

from uuid import UUID

import sqlalchemy as sa
from alembic import command
from migration_seed import insert_migration_row
from sqlalchemy.orm import Session
from test_migrations import _alembic_config
from test_replacement_failure_messages_migration import _seed_user
from test_task_share_queue_migration import QUEUED, _task

from ge_api.testing import temporary_migrated_database

BEFORE = "b93eba7a8b05"
REVISION = "e2a58c3f91d7"
QUEUE = {"score_refresh_insert"}


def test_benchmark_share_queue_trigger_roundtrip(database_url):
    """Downgrade drops the queue trigger and no other custom_benchmark_shares trigger,
    and no trigger there queues a delete."""
    with temporary_migrated_database(database_url, purpose="bshare-queue") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))

        def triggers() -> set[str]:
            """The user triggers custom_benchmark_shares has, as PostgreSQL reports."""
            with engine.connect() as connection:
                return set(
                    connection.scalars(
                        sa.text(
                            "SELECT tgname FROM pg_trigger "
                            "WHERE tgrelid = 'custom_benchmark_shares'::regclass "
                            "AND NOT tgisinternal"
                        )
                    )
                )

        try:
            others = triggers() - QUEUE
            assert triggers() >= QUEUE
            assert others and "score_refresh_delete" not in others
            command.downgrade(config, BEFORE)
            assert triggers() == others
            command.upgrade(config, "head")
            assert triggers() == others | QUEUE
        finally:
            engine.dispose()


def _benchmark(session: Session, name: str, members: list[UUID]) -> UUID:
    """Seed a benchmark owned by `owner` over *members*, pinned to their digests."""
    benchmark_id = insert_migration_row(
        session,
        "custom_benchmarks",
        owner_id="owner",
        name=name,
        domain_keys=[],
        capability_keys=[],
        taxonomy_version="v1",
    )["benchmark_id"]
    for ordinal, task_id in enumerate(members):
        digest = session.scalar(
            sa.text("SELECT digest FROM tasks WHERE task_id = :id"), {"id": task_id}
        )
        insert_migration_row(
            session,
            "custom_benchmark_tasks",
            benchmark_id=benchmark_id,
            ordinal=ordinal,
            task_id=task_id,
            task_digest=digest,
        )
    return benchmark_id


def _seed(engine) -> None:
    """Share a two-member benchmark with a reader, leave a second benchmark unshared,
    and empty the queue the task inserts filled, as it was before this revision."""
    with Session(engine) as session:
        for user in ("owner", "reader"):
            _seed_user(session, user)
        one, two, other = (_task(session, name) for name in ("one", "two", "other"))
        shared = _benchmark(session, "shared", [one, two])
        _benchmark(session, "alone", [other])
        insert_migration_row(
            session,
            "custom_benchmark_shares",
            benchmark_id=shared,
            user_id="reader",
            granted_by="owner",
        )
        session.execute(sa.text("DELETE FROM score_refresh_queue"))
        session.commit()


def test_the_upgrade_queues_each_member_family_of_every_existing_share(
    database_url,
) -> None:
    """A share stored before the revision queues every member family on upgrade, so a
    board built before that grant is rebuilt, and an unshared benchmark's is left."""
    with temporary_migrated_database(database_url, purpose="bshare-queue-old") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            _seed(engine)

            command.upgrade(config, REVISION)

            with engine.connect() as connection:
                queued = set(connection.execute(sa.text(QUEUED)).tuples())
            assert queued == {("acme", "one", None), ("acme", "two", None)}
        finally:
            engine.dispose()
