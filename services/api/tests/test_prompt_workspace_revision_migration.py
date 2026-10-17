"""Workspace content revisions preserve existing drafts when added to the schema."""

from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from sqlalchemy.orm import Session
from test_migrations import _alembic_config

from ge_api.db.tables import CustomBenchmark, User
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
            with Session(engine) as db:
                user = User(user_id=str(uuid4()), role=Role.ADMIN)
                db.add(user)
                db.flush()
                benchmark = CustomBenchmark(
                    owner_id=user.user_id,
                    name="Existing workspace",
                    domain_keys=[],
                    capability_keys=[],
                    taxonomy_version="1",
                )
                db.add(benchmark)
                db.flush()
                db.execute(
                    sa.text(
                        "INSERT INTO prompt_workspaces (workspace_id, benchmark_id) "
                        "VALUES (:workspace_id, :benchmark_id)"
                    ),
                    {
                        "workspace_id": workspace_id,
                        "benchmark_id": benchmark.benchmark_id,
                    },
                )
                db.commit()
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
