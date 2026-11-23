"""The private CLI queue trigger upgrades and downgrades independently of its data."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database


def test_cli_listing_queue_migration_roundtrip(database_url):
    """Only the new revision installs its two private queue triggers."""
    path = (
        Path(__file__).resolve().parents[3]
        / "services/api/migrations/versions/20261105_cli_listing_queue_wakes.py"
    )
    spec = importlib.util.spec_from_file_location("cli_listing_queue_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    qa_path = (
        Path(__file__).resolve().parents[3]
        / "services/api/migrations/versions/20261105_task_qa_commands.py"
    )
    qa_spec = importlib.util.spec_from_file_location(
        "task_qa_command_migration", qa_path
    )
    assert qa_spec is not None and qa_spec.loader is not None
    qa_migration = importlib.util.module_from_spec(qa_spec)
    qa_spec.loader.exec_module(qa_migration)
    with temporary_migrated_database(database_url, purpose="cli-wakes") as url:
        config = _alembic_config(url)
        scripts = ScriptDirectory.from_config(config)
        heads = scripts.get_heads()
        assert len(heads) == 1
        lineage = [
            revision.revision
            for revision in scripts.iterate_revisions(heads[0], "base")
        ]
        assert lineage.index(migration.revision) < lineage.index(qa_migration.revision)
        assert migration.down_revision == qa_migration.revision
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))

        def triggers():
            """Read the queue's actual trigger names from PostgreSQL."""
            with engine.connect() as connection:
                return set(
                    connection.scalars(
                        sa.text(
                            "SELECT tgname FROM pg_trigger "
                            "WHERE tgrelid = 'user_cli_models'::regclass "
                            "AND tgname LIKE 'cli_model_listing_%'"
                        )
                    )
                )

        try:
            expected = {"cli_model_listing_insert_delete", "cli_model_listing_update"}
            assert triggers() == expected
            command.downgrade(config, qa_migration.revision)
            assert triggers() == set()
            command.upgrade(config, "head")
            assert triggers() == expected
        finally:
            engine.dispose()
