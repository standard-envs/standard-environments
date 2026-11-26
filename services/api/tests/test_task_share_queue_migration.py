"""The task share queue triggers install and drop with their own revision, and the
upgrade queues the family of each share already stored."""

from hashlib import sha256
from uuid import UUID

import sqlalchemy as sa
from alembic import command
from migration_seed import insert_migration_row
from sqlalchemy.orm import Session
from test_migrations import _alembic_config
from test_replacement_failure_messages_migration import _seed_user

from ge_api.testing import temporary_migrated_database

BEFORE = "7d41c0e9a5b3"
REVISION = "b93eba7a8b05"
QUEUE = {"score_refresh_insert", "score_refresh_delete"}
QUEUED = "SELECT task_org, task_name, job_id FROM score_refresh_queue"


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


def _task(session: Session, name: str) -> UUID:
    """Seed a private task of the acme family *name*, with the head schema's columns."""
    return session.execute(
        sa.text(
            "INSERT INTO tasks (org, name, version, digest, contributor_id, title, "
            "domain, state) VALUES ('acme', :name, 1, :digest, 'owner', :name, "
            "'office', 'draft') RETURNING task_id"
        ),
        {"name": name, "digest": "sha256:" + sha256(name.encode()).hexdigest()},
    ).scalar_one()


def _seed(engine) -> None:
    """Share one task with a reader, leave a second task unshared, and empty the queue
    the task inserts filled, as it was before this revision."""
    with Session(engine) as session:
        for user in ("owner", "reader"):
            _seed_user(session, user)
        shared, _alone = (_task(session, name) for name in ("shared", "alone"))
        insert_migration_row(
            session, "task_shares", task_id=shared, user_id="reader", granted_by="owner"
        )
        session.execute(sa.text("DELETE FROM score_refresh_queue"))
        session.commit()


def test_the_upgrade_queues_the_family_of_each_existing_share(database_url) -> None:
    """A share stored before the revision queues its task's family on upgrade, so a
    board built before that grant is rebuilt, and an unshared task's family is left."""
    with temporary_migrated_database(database_url, purpose="share-queue-old") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            _seed(engine)

            command.upgrade(config, REVISION)

            with engine.connect() as connection:
                queued = set(connection.execute(sa.text(QUEUED)).tuples())
            assert queued == {("acme", "shared", None)}
        finally:
            engine.dispose()
