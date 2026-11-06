"""The publication marker follows and preserves the integrated migration chain."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory
from test_migrations import _alembic_config

from ge_api.db.tables import Base
from ge_api.testing import _create_database, _drop


def test_fresh_cli_head_upgrades_to_publication_without_losing_prior_schema(
    database_url,
):
    """Preserve Docs, Worker, QA, and CLI objects across the marker upgrade."""
    base = sa.make_url(database_url)
    assert base.database and base.database.startswith("ge_test")
    name = f"ge_test_zero_publication_chain_{uuid4().hex[:12]}"
    admin = sa.create_engine(
        base.set(database="postgres", drivername="postgresql+psycopg"),
        isolation_level="AUTOCOMMIT",
    )
    target = base.set(database=name)
    url = target.render_as_string(hide_password=False)
    engine = sa.create_engine(target.set(drivername="postgresql+psycopg"))
    created = False
    try:
        with admin.connect() as connection:
            _create_database(connection, name)
            created = True
        config = _alembic_config(url)
        scripts = ScriptDirectory.from_config(config)
        assert scripts.get_heads() == ["b32e4c81a709"]
        revision = scripts.get_revision("b32e4c81a709")
        assert (
            Path(revision.path).resolve()
            == (
                Path.cwd()
                / "services/api/migrations/versions"
                / "20261106_zero_publication_revision.py"
            ).resolve()
        )
        assert revision.down_revision == "a6d8f2c19e43"
        command.upgrade(config, "a6d8f2c19e43")

        def snapshot():
            """Read the existing docs columns and named wake triggers."""
            with engine.connect() as connection:
                columns = {
                    column["name"]
                    for column in sa.inspect(connection).get_columns("doc_proposals")
                }
                triggers = set(
                    connection.execute(
                        sa.text(
                            "SELECT c.relname, t.tgname FROM pg_trigger t "
                            "JOIN pg_class c ON c.oid = t.tgrelid "
                            "WHERE NOT t.tgisinternal AND "
                            "(t.tgname IN ('live_change_update', "
                            "'live_user_runs_write', "
                            "'live_user_runs_update', 'task_qa_command', "
                            "'task_qa_command_write', 'task_qa_command_update', "
                            "'cli_model_listing_insert_delete', "
                            "'cli_model_listing_update'))"
                        )
                    ).tuples()
                )
                return columns, triggers

        before = snapshot()
        assert {"decided_by", "decided_by_name", "decided_at"} <= before[0]
        assert ("users", "live_change_update") in before[1]
        assert sum(name.startswith("live_user_runs_") for _, name in before[1]) == 4
        assert ("task_qa_sessions", "task_qa_command") in before[1]
        assert ("task_qa_turns", "task_qa_command_write") in before[1]
        assert ("task_qa_turns", "task_qa_command_update") in before[1]
        assert ("user_cli_models", "cli_model_listing_insert_delete") in before[1]
        assert ("user_cli_models", "cli_model_listing_update") in before[1]
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text("SELECT to_regclass('public.zero_publication_revisions')")
                )
                is None
            )
        command.upgrade(config, "head")
        assert snapshot() == before
        assert "zero_publication_revisions" in Base.metadata.tables
        with engine.connect() as connection:
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
                == "b32e4c81a709"
            )
            assert (
                connection.scalar(
                    sa.text(
                        "SELECT generation FROM public.zero_publication_revisions "
                        "WHERE name = 'ge_zero_display'"
                    )
                )
                == 0
            )
    finally:
        engine.dispose()
        if created:
            with admin.connect() as connection:
                _drop(connection, name)
        admin.dispose()
