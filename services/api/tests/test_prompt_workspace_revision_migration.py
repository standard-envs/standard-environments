"""Workspace content revisions preserve existing drafts when added to the schema."""

from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database
from ge_core.ports.identity import Role


def test_workspace_content_revision_backfills_existing_workspaces(database_url):
    """The additive revision starts at zero without replacing an existing workspace."""
    with temporary_migrated_database(database_url, purpose="prompt-revision") as url:
        config = _alembic_config(url)
        command.downgrade(config, "c4d2f8a17e05")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        workspace_id = uuid4()
        try:
            with engine.begin() as db:
                schema = sa.MetaData()
                users = sa.Table("users", schema, autoload_with=db)
                benchmarks = sa.Table("custom_benchmarks", schema, autoload_with=db)
                user_id = str(uuid4())
                db.execute(sa.insert(users).values(user_id=user_id, role=Role.ADMIN))
                benchmark_id = db.scalar(
                    sa.insert(benchmarks)
                    .values(
                        owner_id=user_id,
                        name="Existing workspace",
                        domain_keys=[],
                        capability_keys=[],
                        taxonomy_version="1",
                    )
                    .returning(benchmarks.c.benchmark_id)
                )
                db.execute(
                    sa.text(
                        "INSERT INTO prompt_workspaces (workspace_id, benchmark_id) "
                        "VALUES (:workspace_id, :benchmark_id)"
                    ),
                    {
                        "workspace_id": workspace_id,
                        "benchmark_id": benchmark_id,
                    },
                )
            command.upgrade(config, "head")
            with engine.connect() as connection:
                assert (
                    connection.scalar(
                        sa.text(
                            "SELECT content_revision FROM prompt_workspaces "
                            "WHERE workspace_id=:workspace_id"
                        ),
                        {"workspace_id": workspace_id},
                    )
                    == 0
                )
            command.check(config)
        finally:
            engine.dispose()
