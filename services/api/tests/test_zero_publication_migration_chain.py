"""The publication marker follows and preserves the integrated migration chain."""

from __future__ import annotations

from io import StringIO
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory
from test_migrations import _alembic_config

from ge_api.db.schema_revision import ALEMBIC_HEAD
from ge_api.db.tables import Base
from ge_api.testing import _create_database, _drop


@pytest.mark.parametrize("publication", ["absent", "active", "missing-role"])
def test_fresh_cli_head_upgrades_to_publication_without_losing_prior_schema(
    database_url,
    monkeypatch,
    publication,
):
    """Preserve prior schema and grant an existing Zero publication's login."""
    from ge_api.db import zero_publication

    login = (
        "ge_missing_" + uuid4().hex
        if publication == "missing-role"
        else "pg_signal_backend"
    )

    def document():
        """Name the isolated publication and role for the migration."""
        return {"publication": "ge_zero_display", "zero_server_db_login": login}

    monkeypatch.setattr(zero_publication, "load_document", document)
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
        # The marker sits in the one chain; later revisions (PR 1529's) follow it.
        chain = {step.revision for step in scripts.walk_revisions("base", ALEMBIC_HEAD)}
        assert "b32e4c81a709" in chain
        assert scripts.get_heads() == [ALEMBIC_HEAD]
        revision = scripts.get_revision("b32e4c81a709")
        assert (
            Path(revision.path).resolve()
            == (
                Path.cwd()
                / "services/api/migrations/versions"
                / "20261106_zero_publication_revision.py"
            ).resolve()
        )
        assert revision.down_revision == "4143d196bb03"
        command.upgrade(config, "4143d196bb03")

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
                            "'cli_model_listing_update', "
                            "'run_group_summary_asks_wake', 'live_change_write', "
                            "'run_group_ask_insert', 'run_group_ask_update'))"
                        )
                    ).tuples()
                )
                dataset_columns = {
                    column["name"]
                    for column in sa.inspect(connection).get_columns(
                        "analyze_dataset_stats"
                    )
                }
                indexes = {
                    index["name"]
                    for index in sa.inspect(connection).get_indexes(
                        "analyze_dataset_stats"
                    )
                }
                functions = dict(
                    connection.execute(
                        sa.text(
                            "SELECT proname, pg_get_functiondef(oid) FROM pg_proc "
                            "WHERE proname IN ('refresh_stored_page_flags', "
                            "'refresh_stored_page_mark_flag', "
                            "'queue_score_refresh', 'wake_run_group_summaries')"
                        )
                    )
                    .tuples()
                    .all()
                )
                summary_columns = {
                    column["name"]
                    for column in sa.inspect(connection).get_columns(
                        "run_group_summaries"
                    )
                }
                ask_columns = {
                    column["name"]
                    for column in sa.inspect(connection).get_columns(
                        "run_group_summary_asks"
                    )
                }
                ask_indexes = {
                    index["name"]
                    for index in sa.inspect(connection).get_indexes(
                        "run_group_summary_asks"
                    )
                }
                score_columns = {
                    column["name"]
                    for column in sa.inspect(connection).get_columns(
                        "score_refresh_queue"
                    )
                }
                campaign_columns = {
                    column["name"]: column["nullable"]
                    for column in sa.inspect(connection).get_columns("campaigns")
                }
                campaign_indexes = {
                    index["name"]
                    for index in sa.inspect(connection).get_indexes("campaigns")
                }
                campaign_checks = {
                    check["name"]
                    for check in sa.inspect(connection).get_check_constraints(
                        "campaigns"
                    )
                }
                campaign_foreign_keys = {
                    key["name"]
                    for key in sa.inspect(connection).get_foreign_keys("campaigns")
                }
                return (
                    columns,
                    triggers,
                    dataset_columns,
                    indexes,
                    functions,
                    summary_columns,
                    ask_columns,
                    ask_indexes,
                    score_columns,
                    campaign_columns,
                    campaign_indexes,
                    campaign_checks,
                    campaign_foreign_keys,
                )

        before = snapshot()
        assert {"page", "page_id", "scores_updating", "scores_stale"} <= before[2]
        assert "ix_analyze_dataset_stats_page_id" in before[3]
        assert {
            "refresh_stored_page_flags",
            "refresh_stored_page_mark_flag",
            "queue_score_refresh",
            "wake_run_group_summaries",
        } <= set(before[4])
        assert all(
            "analyze_dataset_stats" in before[4][name]
            for name in ("refresh_stored_page_flags", "refresh_stored_page_mark_flag")
        )
        assert "queued_by_insert" in before[4]["queue_score_refresh"]
        assert {"group_id", "summary", "detail", "digest", "shape"} <= before[5]
        assert {"ask_id", "group_id"} <= before[6]
        assert "ix_run_group_summary_asks_group_id" in before[7]
        assert "queued_by_insert" in before[8]
        assert before[9]["dataset_id"] and before[9]["custom_benchmark_id"]
        assert {
            "ix_campaigns_custom_benchmark_id",
            "uq_campaigns_open_custom_setup",
        } <= before[10]
        assert "ck_campaigns_one_task_source" in before[11]
        assert "fk_campaigns_custom_benchmark_id" in before[12]
        assert ("run_group_summary_asks", "run_group_summary_asks_wake") in before[1]
        assert ("run_group_summaries", "live_change_write") in before[1]
        assert ("trials", "run_group_ask_insert") in before[1]
        assert ("trials", "run_group_ask_update") in before[1]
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
        if publication != "absent":
            with engine.begin() as connection:
                connection.exec_driver_sql("CREATE PUBLICATION ge_zero_display")
        if publication == "missing-role":
            with pytest.raises(sa.exc.ProgrammingError, match="does not exist"):
                command.upgrade(config, "b32e4c81a709")
            with engine.connect() as connection:
                assert (
                    connection.scalar(
                        sa.text(
                            "SELECT to_regclass('public.zero_publication_revisions')"
                        )
                    )
                    is None
                )
                assert (
                    connection.scalar(
                        sa.text("SELECT version_num FROM alembic_version")
                    )
                    == "4143d196bb03"
                )
            return
        command.upgrade(config, "b32e4c81a709")
        assert snapshot() == before
        assert "zero_publication_revisions" in Base.metadata.tables
        with engine.connect() as connection:
            for column in ("name", "generation"):
                assert connection.scalar(
                    sa.text(
                        "SELECT has_column_privilege(:role, "
                        "'public.zero_publication_revisions', :column, 'SELECT')"
                    ),
                    {"role": login, "column": column},
                ) is (publication == "active")
            assert not connection.scalar(
                sa.text(
                    "SELECT has_table_privilege(:role, "
                    "'public.zero_publication_revisions', 'SELECT')"
                ),
                {"role": login},
            )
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
        command.downgrade(config, "4143d196bb03")
        assert snapshot() == before
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text("SELECT to_regclass('public.zero_publication_revisions')")
                )
                is None
            )
        command.upgrade(config, "b32e4c81a709")
        assert snapshot() == before
        with engine.connect() as connection:
            assert connection.scalar(
                sa.text(
                    "SELECT has_column_privilege(:role, "
                    "'public.zero_publication_revisions', 'generation', 'SELECT')"
                ),
                {"role": login},
            ) is (publication == "active")
    finally:
        engine.dispose()
        if created:
            with admin.connect() as connection:
                _drop(connection, name)
        admin.dispose()


def test_publication_marker_migration_emits_offline_sql(database_url):
    """The marker and conditional grant remain available in Alembic SQL output."""
    config = _alembic_config(database_url)
    output = StringIO()
    config.output_buffer = output
    command.upgrade(config, "4143d196bb03:b32e4c81a709", sql=True)
    script = output.getvalue()
    assert "IF EXISTS (SELECT 1 FROM pg_publication" in script
    assert "GRANT SELECT (name, generation)" in script
