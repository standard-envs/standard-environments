"""Migrations apply cleanly -- and reverse cleanly.

`alembic upgrade head` working is the easy half. The half that actually breaks
is the *round trip*, and it breaks for a specific reason worth encoding in a
test: Postgres does not drop a native enum type when the table that caused its
creation is dropped. A downgrade that only drops tables therefore leaves fifteen
types behind, and the next upgrade fails with "type already exists" -- on a
developer's machine, days later, with no obvious cause.

The drift check is the other guard. `alembic check` compares the models against
the migrated database; if it reports work to do, someone edited a table and did
not generate a migration, and the schema the tests run against is not the schema
that will be deployed.
"""

from __future__ import annotations

import json
import re
import threading
import time
from argparse import Namespace
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from queue import Queue
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from ge_api.db.migration_retry import MIGRATION_LOCK_TIMEOUT_SECONDS
from ge_api.db.schema_revision import alembic_head
from ge_api.testing import API_ROOT, temporary_migrated_database


def _alembic_config(database_url: str) -> Config:
    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    sync_url = database_url.replace("+asyncpg", "+psycopg")
    config.set_main_option("sqlalchemy.url", sync_url)
    config.cmd_opts = Namespace(x=[f"url={sync_url}"])
    return config


def test_preference_projection_backfills_existing_parts_in_one_rewrite(
    migrated_database: str,
) -> None:
    """One rewrite preserves missing, null and valued preferences on upgrade."""
    config = _alembic_config(migrated_database)
    revision = ScriptDirectory.from_config(config).get_revision("e91a76c4b2d8")
    assert revision is not None and isinstance(revision.down_revision, str)
    command.downgrade(config, revision.down_revision)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    job_id = uuid4()
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO job_submissions "
                "(job_id, kind, status, environment, harbor_job_config) "
                "VALUES (:id, 'harbor_run', 'pending', 'docker', '{}')"
            ),
            {"id": job_id},
        )
        connection.execute(
            sa.text(
                "INSERT INTO run_list_rows (job_id, row, submitted_at, status, "
                "status_rank, has_reward, grouped, graded, purged, live_check, "
                "search_text, search_fields, digest, shape) VALUES (:id, '{}', now(), "
                "'pending', 0, false, false, false, false, false, '', '{}', '', '')"
            ),
            {"id": job_id},
        )
        for key, body in [
            ("bench:00000000-0000-4000-8000-000000000001", {"trial_rewards": {}}),
            ("bench:00000000-0000-4000-8000-000000000002", {"human_preference": None}),
            (
                "live:00000000-0000-4000-8000-000000000003",
                {
                    "human_preference": {
                        "machine_result_role": "execution_integrity",
                        "review_enabled": True,
                        "preferred_count": 1,
                        "decided_count": 1,
                        "leading": True,
                    },
                    "trial_rewards": {},
                },
            ),
        ]:
            connection.execute(
                sa.text(
                    "INSERT INTO run_list_parts (job_id, part, key, body) "
                    "VALUES (:id, 'share_part', :key, CAST(:body AS jsonb))"
                ),
                {"id": job_id, "key": key, "body": json.dumps(body)},
            )
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        """Keep SQL sent by the upgrade for the rewrite assertion."""
        statements.append(statement)

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", record)
    try:
        command.upgrade(config, "head")
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", record)
    with engine.connect() as connection:
        rows = connection.execute(
            sa.text(
                "SELECT key, has_preference, preference FROM run_list_parts "
                "WHERE job_id = :id ORDER BY key"
            ),
            {"id": job_id},
        ).all()
    engine.dispose()
    assert rows == [
        ("bench:00000000-0000-4000-8000-000000000001", False, None),
        (
            "bench:00000000-0000-4000-8000-000000000002",
            True,
            {"human_preference": None},
        ),
        (
            "live:00000000-0000-4000-8000-000000000003",
            True,
            {
                "human_preference": {
                    "machine_result_role": "execution_integrity",
                    "review_enabled": True,
                    "preferred_count": 1,
                    "decided_count": 1,
                    "leading": True,
                }
            },
        ),
    ]
    additions = [
        statement
        for statement in statements
        if re.search(r"ALTER TABLE\s+run_list_parts\s+ADD", statement, re.I)
    ]
    assert len(additions) == 1


def test_migration_round_trips(migrated_database: str) -> None:
    """upgrade -> downgrade -> upgrade, leaving nothing behind."""
    config = _alembic_config(migrated_database)
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")

    command.downgrade(config, "base")

    engine = sa.create_engine(sync_url)
    with engine.connect() as connection:
        tables = set(
            connection.scalars(
                sa.text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            )
        )
        enums = set(
            connection.scalars(
                sa.text(
                    "SELECT t.typname FROM pg_type t "
                    "JOIN pg_namespace n ON n.oid = t.typnamespace "
                    "WHERE n.nspname = 'public' AND t.typtype = 'e'"
                )
            )
        )
    engine.dispose()

    # alembic_version is alembic's own bookkeeping and legitimately survives.
    assert tables == {"alembic_version"}, f"downgrade left tables behind: {tables}"
    assert not enums, f"downgrade left enum types behind: {enums}"

    # The real assertion: this is the call that fails with "type already
    # exists" if the enums were not dropped.
    command.upgrade(config, "head")


def test_stored_page_migration_drops_grant_objects_and_downgrade_restores_them(
    migrated_database: str,
) -> None:
    """At head no grant, epoch or comparison-read table, function or trigger exists;
    one step down recreates them, and the next upgrade drops them again."""
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    tables = ("sync_read_grants", "sync_authorization_epoch", "comparison_reads")

    def objects() -> tuple[set[str], set[str], set[str]]:
        """The grant tables, trigger names and function names that exist now."""
        with engine.connect() as connection:
            found = set(
                connection.scalars(
                    sa.text(
                        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                        " AND (tablename = ANY(:t) OR tablename ="
                        " 'comparison_source_versions')"
                    ),
                    {"t": list(tables)},
                )
            )
            triggers = set(
                connection.scalars(
                    sa.text(
                        "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND"
                        " (tgname LIKE 'sync_authorization_%'"
                        " OR tgname LIKE 'comparison_read_%')"
                    )
                )
            )
            functions = set(
                connection.scalars(
                    sa.text(
                        "SELECT proname FROM pg_proc WHERE proname IN"
                        " ('dirty_comparison_reads', 'invalidate_sync_authorization',"
                        " 'set_sync_authorization_enabled')"
                    )
                )
            )
        return found, triggers, functions

    try:
        assert objects() == (set(), set(), set())
        command.downgrade(config, "e00393c4d6fd")
        found, triggers, functions = objects()
        assert found == {*tables, "comparison_source_versions"}
        assert triggers and functions
        command.upgrade(config, "head")
        assert objects() == (set(), set(), set())
    finally:
        engine.dispose()


def test_schema_matches_models(migrated_database: str) -> None:
    """No drift between the ORM models and the migrated database.

    `alembic check` raises `AutogenerateDiffsDetected` when they disagree,
    which is precisely the failure this test exists to catch.
    """
    command.check(_alembic_config(migrated_database))


def test_taxonomy_downgrade_refuses_to_delete_classifier_evidence(
    database_url: str,
) -> None:
    with temporary_migrated_database(database_url, purpose="taxonomy-downgrade") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        task_id = uuid4()
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES "
                    "('taxonomy-migration', 'admin'::role)"
                )
            )
            connection.execute(
                sa.text(
                    "INSERT INTO tasks "
                    "(task_id, org, name, version, digest, state, provenance, "
                    "contributor_id, title) VALUES "
                    "(:task_id, 'migration', 'taxonomy', 1, :digest, "
                    "'draft'::review_state, 'benchmark_reference'::task_provenance, "
                    "'taxonomy-migration', 'Taxonomy migration')"
                ),
                {"task_id": task_id, "digest": "sha256:" + "a" * 64},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO task_taxonomy_classification_runs "
                    "(task_id, evidence_digest, taxonomy_version, classifier_version, "
                    "provider, requested_model, resolved_model, status, decision, "
                    "report_digest) VALUES "
                    "(:task_id, :evidence, 'v1', 'test', 'test', 'test', 'test', "
                    "'accepted', '{}', :report)"
                ),
                {
                    "task_id": task_id,
                    "evidence": "sha256:" + "b" * 64,
                    "report": "sha256:" + "c" * 64,
                },
            )
            assert (
                connection.scalar(
                    sa.text("SELECT count(*) FROM task_taxonomy_classification_runs")
                )
                == 1
            )
        engine.dispose()

        # The taxonomy migration's parent, so a later head cannot absorb the step.
        with pytest.raises(RuntimeError, match="taxonomy evidence"):
            command.downgrade(config, "211a1b2c3d4e")


def test_alembic_commands_share_a_session_advisory_lock(
    migrated_database: str,
) -> None:
    config = _alembic_config(migrated_database)
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    blocker = engine.connect()
    lock_id = 20046916911228754
    blocker.execute(
        sa.text("SELECT pg_advisory_lock(:lock_id)"),
        {"lock_id": lock_id},
    )

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(command.current, config)
            time.sleep(0.2)
            assert not pending.done()
            blocker.execute(
                sa.text("SELECT pg_advisory_unlock(:lock_id)"),
                {"lock_id": lock_id},
            )
            pending.result(timeout=5)
    finally:
        blocker.close()
        engine.dispose()


def test_migrations_bound_lock_waits_once_they_hold_the_advisory_lock(
    migrated_database: str,
) -> None:
    """A migration gives up a blocked lock rather than hold its tables while waiting."""
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        """Keep every statement this process sends."""
        statements.append(statement)

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", record)
    try:
        command.upgrade(_alembic_config(migrated_database), "head")
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", record)

    advisory = next(i for i, s in enumerate(statements) if "pg_advisory_lock" in s)
    limit = f"SET LOCAL lock_timeout = '{MIGRATION_LOCK_TIMEOUT_SECONDS}s'"
    assert limit in statements[advisory + 1 :]


def test_every_migration_transaction_bounds_its_lock_waits(
    migrated_database: str,
) -> None:
    """Transactional DDL keeps its lock limit after autocommit DDL, which has none."""
    config = _alembic_config(migrated_database)
    seen: list[tuple[bool, str, str]] = []

    def record(_conn, cursor, statement, *_args) -> None:
        """Note each statement's lock wait limit and whether it runs in autocommit."""
        raw = cursor.connection
        limit = raw.execute("SELECT current_setting('lock_timeout')").fetchone()[0]
        seen.append((raw.autocommit, limit, statement))

    # e7a30c51d9b4 adds an enum value in an autocommit block, then alters tables.
    command.downgrade(config, "e7c3a91d5b20")
    sa.event.listen(sa.engine.Engine, "before_cursor_execute", record)
    try:
        command.upgrade(config, "head")
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", record)
        command.upgrade(config, "head")

    ddl = [
        (autocommit, limit, statement.split("\n")[0][:80])
        for autocommit, limit, statement in seen
        if statement.lstrip().upper().startswith(("ALTER", "CREATE", "DROP"))
    ]
    assert any(autocommit for autocommit, _, _ in ddl), ddl
    limit = f"{MIGRATION_LOCK_TIMEOUT_SECONDS}s"
    assert [d for d in ddl if not d[0] and d[1] != limit] == []
    assert [d for d in ddl if d[0] and d[1] != "0"] == []


def test_operator_retry_limit_downgrade_grandfathers_large_authority(
    migrated_database: str,
) -> None:
    config = _alembic_config(migrated_database)
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    request_id = uuid4()
    group_id = uuid4()
    dataset_id = uuid4()
    user_id = f"retry-limit-migration-{request_id}"

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) "
                    "VALUES (:user_id, 'contributor'::role)"
                ),
                {"user_id": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO datasets "
                    "(dataset_id, name, org, version, content_hash, task_count, "
                    "harbor_payload) VALUES "
                    "(:dataset_id, :name, 'migration', '1', :content_hash, 0, '{}')"
                ),
                {
                    "dataset_id": dataset_id,
                    "name": f"migration/retry-limit-{request_id}",
                    "content_hash": f"migration-{request_id}",
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO canonical_dataset_publications "
                    "(dataset_id, name, version, source_revision_kind, "
                    "source_revision_value, manifest_digest, manifest_format, "
                    "converter_name, converter_version, converter_mapping_digest, "
                    "harbor_version, source_upstream, license_expression, notices, "
                    "created_by) VALUES "
                    "(:dataset_id, :name, '1', 'opaque', 'migration', :manifest, "
                    "'ge.harbor-dataset-manifest/v1', 'migration', '1', :mapping, "
                    "'test', :upstream, 'UNKNOWN', '{}', :user_id)"
                ),
                {
                    "dataset_id": dataset_id,
                    "name": f"migration/retry-limit-{request_id}",
                    "manifest": "sha256:" + "a" * 64,
                    "mapping": "sha256:" + "b" * 64,
                    "upstream": f"urn:migration:{request_id}",
                    "user_id": user_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO run_groups "
                    "(group_id, dataset_id, dataset_manifest_digest, submitted_by, "
                    "idempotency_key, request_digest, task_set_digest, n_attempts, "
                    "selected_task_count, total_task_count, target_count, "
                    "retry_max_retries, retry_spend_ceiling_usd, "
                    "planned_trial_count, environment) VALUES "
                    "(:group_id, :dataset_id, :manifest, :user_id, :group_key, "
                    ":request_digest, :task_set_digest, 1, 1, 1, 1, 0, 0, 1, "
                    "'docker')"
                ),
                {
                    "group_id": group_id,
                    "dataset_id": dataset_id,
                    "manifest": "sha256:" + "a" * 64,
                    "user_id": user_id,
                    "group_key": f"group-{request_id}",
                    "request_digest": "sha256:" + "c" * 64,
                    "task_set_digest": "sha256:" + "d" * 64,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO run_group_operator_retry_requests "
                    "(request_id, group_id, submitted_by, idempotency_key, "
                    "request_digest, max_replacements, "
                    "affected_count, created_count, skipped_count) VALUES "
                    "(:request_id, :group_id, :user_id, :key, :request_digest, "
                    "256, 0, 0, 0)"
                ),
                {
                    "request_id": request_id,
                    "group_id": group_id,
                    "user_id": user_id,
                    "key": f"migration-{request_id}",
                    "request_digest": "sha256:" + "c" * 64,
                },
            )

        command.downgrade(config, "154g1a2b3c4d")

        with engine.connect() as connection:
            # The request was stored with no ceiling; the restored column reads 0.
            assert connection.execute(
                sa.text(
                    "SELECT max_replacements, spend_ceiling_usd "
                    "FROM run_group_operator_retry_requests "
                    "WHERE request_id = :request_id"
                ),
                {"request_id": request_id},
            ).one() == (256, 0)
            with pytest.raises(sa.exc.IntegrityError):
                connection.execute(
                    sa.text(
                        "INSERT INTO run_group_operator_retry_requests "
                        "(request_id, group_id, submitted_by, idempotency_key, "
                        "request_digest, max_replacements, spend_ceiling_usd, "
                        "affected_count, created_count, skipped_count) VALUES "
                        "(:request_id, :group_id, 'migration-canary', :key, "
                        ":digest, 256, 1.00, 0, 0, 0)"
                    ),
                    {
                        "request_id": uuid4(),
                        "group_id": group_id,
                        "key": f"migration-new-{request_id}",
                        "digest": "sha256:" + "b" * 64,
                    },
                )
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM run_groups WHERE group_id = :group_id"),
                {"group_id": group_id},
            )
            connection.execute(
                sa.text(
                    "DELETE FROM canonical_dataset_publications "
                    "WHERE dataset_id = :dataset_id"
                ),
                {"dataset_id": dataset_id},
            )
            connection.execute(
                sa.text("DELETE FROM datasets WHERE dataset_id = :dataset_id"),
                {"dataset_id": dataset_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user_id"),
                {"user_id": user_id},
            )
        engine.dispose()


def test_capacity_unavailable_downgrade_discards_the_authorized_reason_row(
    migrated_database: str,
) -> None:
    """182: downgrading past the capacity_unavailable registration must not
    fail on an existing row naming it (Macroscope PR 244 review) -- the row
    is audit trail, not durable data, so downgrade discards it."""
    config = _alembic_config(migrated_database)
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    request_id = uuid4()
    group_id = uuid4()
    dataset_id = uuid4()
    user_id = f"capacity-migration-{request_id}"

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) "
                    "VALUES (:user_id, 'contributor'::role)"
                ),
                {"user_id": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO datasets "
                    "(dataset_id, name, org, version, content_hash, task_count, "
                    "harbor_payload) VALUES "
                    "(:dataset_id, :name, 'migration', '1', :content_hash, 0, '{}')"
                ),
                {
                    "dataset_id": dataset_id,
                    "name": f"migration/capacity-{request_id}",
                    "content_hash": f"migration-{request_id}",
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO canonical_dataset_publications "
                    "(dataset_id, name, version, source_revision_kind, "
                    "source_revision_value, manifest_digest, manifest_format, "
                    "converter_name, converter_version, converter_mapping_digest, "
                    "harbor_version, source_upstream, license_expression, notices, "
                    "created_by) VALUES "
                    "(:dataset_id, :name, '1', 'opaque', 'migration', :manifest, "
                    "'ge.harbor-dataset-manifest/v1', 'migration', '1', :mapping, "
                    "'test', :upstream, 'UNKNOWN', '{}', :user_id)"
                ),
                {
                    "dataset_id": dataset_id,
                    "name": f"migration/capacity-{request_id}",
                    "manifest": "sha256:" + "a" * 64,
                    "mapping": "sha256:" + "b" * 64,
                    "upstream": f"urn:migration:{request_id}",
                    "user_id": user_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO run_groups "
                    "(group_id, dataset_id, dataset_manifest_digest, submitted_by, "
                    "idempotency_key, request_digest, task_set_digest, n_attempts, "
                    "selected_task_count, total_task_count, target_count, "
                    "retry_max_retries, retry_spend_ceiling_usd, "
                    "planned_trial_count, environment) VALUES "
                    "(:group_id, :dataset_id, :manifest, :user_id, :group_key, "
                    ":request_digest, :task_set_digest, 1, 1, 1, 1, 0, 0, 1, "
                    "'docker')"
                ),
                {
                    "group_id": group_id,
                    "dataset_id": dataset_id,
                    "manifest": "sha256:" + "a" * 64,
                    "user_id": user_id,
                    "group_key": f"group-{request_id}",
                    "request_digest": "sha256:" + "c" * 64,
                    "task_set_digest": "sha256:" + "d" * 64,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO run_group_operator_retry_requests "
                    "(request_id, group_id, submitted_by, idempotency_key, "
                    "request_digest, max_replacements, "
                    "affected_count, created_count, skipped_count) VALUES "
                    "(:request_id, :group_id, :user_id, :key, :request_digest, "
                    "256, 0, 0, 0)"
                ),
                {
                    "request_id": request_id,
                    "group_id": group_id,
                    "user_id": user_id,
                    "key": f"migration-{request_id}",
                    "request_digest": "sha256:" + "c" * 64,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO run_group_operator_retry_reasons "
                    "(request_id, reason_code) VALUES "
                    "(:request_id, 'capacity_unavailable'::system_error_kind)"
                ),
                {"request_id": request_id},
            )

        command.downgrade(config, "164a1b2c3d4e")

        with engine.connect() as connection:
            remaining = connection.execute(
                sa.text(
                    "SELECT count(*) FROM run_group_operator_retry_reasons "
                    "WHERE request_id = :request_id"
                ),
                {"request_id": request_id},
            ).scalar_one()
            assert remaining == 0
            with pytest.raises(sa.exc.IntegrityError):
                connection.execute(
                    sa.text(
                        "INSERT INTO run_group_operator_retry_reasons "
                        "(request_id, reason_code) VALUES "
                        "(:request_id, 'capacity_unavailable'::system_error_kind)"
                    ),
                    {"request_id": request_id},
                )
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "DELETE FROM run_group_operator_retry_requests "
                    "WHERE request_id = :request_id"
                ),
                {"request_id": request_id},
            )
            connection.execute(
                sa.text("DELETE FROM run_groups WHERE group_id = :group_id"),
                {"group_id": group_id},
            )
            connection.execute(
                sa.text(
                    "DELETE FROM canonical_dataset_publications "
                    "WHERE dataset_id = :dataset_id"
                ),
                {"dataset_id": dataset_id},
            )
            connection.execute(
                sa.text("DELETE FROM datasets WHERE dataset_id = :dataset_id"),
                {"dataset_id": dataset_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user_id"),
                {"user_id": user_id},
            )
        engine.dispose()


def test_catalog_app_slug_has_one_uniqueness_rule(migrated_database: str) -> None:
    """Catalog ownership is global by slug, not separately versioned."""
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    try:
        constraints = sa.inspect(engine).get_unique_constraints("catalog_apps")
    finally:
        engine.dispose()

    unique_columns = {tuple(item["column_names"]) for item in constraints}
    assert unique_columns == {("slug",)}


def test_a_standing_score_mark_stays_readable_across_the_changes_column(
    migrated_database: str,
) -> None:
    """The column's migration leaves a standing mark's value as the running release
    reads it (`value["changes"]`); its downgrade merges a column's changes back in."""
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    standing, later, both = uuid4(), uuid4(), uuid4()
    # As `mark_boards` wrote a score mark before the column: reason with changes.
    scored = [["org", "task", ["sha256:d1"]]]
    whole = {"why": "score", "changes": scored}
    after = {"why": "score", "changes": [["org", "other", ["sha256:d2"]]]}
    mark = (
        "INSERT INTO analyze_board_parts (board_id, part, digest, value{also})"
        " VALUES (:b, '[\"stale\"]', 'd', CAST(:v AS jsonb){cast})"
    )
    read = sa.text("SELECT value FROM analyze_board_parts WHERE board_id = :b")
    try:
        command.downgrade(config, "5d1a7c3e9b42")
        with engine.begin() as connection:
            connection.execute(
                sa.text(mark.format(also="", cast="")),
                {"b": standing, "v": json.dumps(whole)},
            )
        command.upgrade(config, "head")
        with engine.begin() as connection:
            assert connection.scalar(read, {"b": standing}) == whole
            connection.execute(
                sa.text(mark.format(also=", changes", cast=", CAST(:c AS jsonb)")),
                {"b": later, "v": '{"why": "score"}', "c": json.dumps(scored)},
            )
            # The older release scoring after the newer one: a list in each place.
            connection.execute(
                sa.text(mark.format(also=", changes", cast=", CAST(:c AS jsonb)")),
                {"b": both, "v": json.dumps(after), "c": json.dumps(scored)},
            )
        command.downgrade(config, "5d1a7c3e9b42")
        with engine.connect() as connection:
            assert connection.scalar(read, {"b": later}) == whole
            assert connection.scalar(read, {"b": standing}) == whole
            assert connection.scalar(read, {"b": both}) == {
                "why": "score",
                "changes": scored + after["changes"],
            }
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "DELETE FROM analyze_board_parts WHERE board_id IN (:s, :l, :b)"
                ),
                {"s": standing, "l": later, "b": both},
            )
        engine.dispose()


def test_saved_groups_move_into_rows_and_back(migrated_database: str) -> None:
    """Three saved groups become three rows in order, `task_families` kept; an untouched
    benchmark gets none; the downgrade restores each list exactly."""
    from ge_api.schemas import LeaderboardComparisonGroup

    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    user, saved, untouched = f"groups-{uuid4()}", uuid4(), uuid4()
    task = str(uuid4())
    # As `write_groups` stores them: the validated group plus each task's family.
    listed = [
        {
            **LeaderboardComparisonGroup(
                group_id=uuid4(),
                name=f"Group {index}",
                task_ids=[task],
                harness_versions={"codex": ["1.0.0"]},
            ).model_dump(mode="json"),
            "task_families": {task: ["owner", f"family-{index}"]},
        }
        for index in range(3)
    ]
    try:
        command.downgrade(config, "e00393c4d6fd")
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"),
                {"u": user},
            )
            for benchmark, groups in ((saved, json.dumps(listed)), (untouched, None)):
                connection.execute(
                    sa.text(
                        "INSERT INTO custom_benchmarks (benchmark_id, owner_id, name,"
                        " domain_keys, capability_keys, taxonomy_version,"
                        " leaderboard_groups) VALUES (:id, :u, :name,"
                        " '{software_computing}', '{coding_software_maintenance}',"
                        " 'v1', CAST(:groups AS jsonb))"
                    ),
                    {
                        "id": benchmark,
                        "u": user,
                        "name": str(benchmark),
                        "groups": groups,
                    },
                )
        command.upgrade(config, "head")
        with engine.connect() as connection:
            rows = connection.execute(
                sa.text(
                    "SELECT custom_benchmark_id, group_id, kind, position, definition"
                    " FROM leaderboard_groups"
                    " WHERE custom_benchmark_id IN (:s, :u) ORDER BY position"
                ),
                {"s": saved, "u": untouched},
            ).all()
        assert [(r[0], str(r[1]), r[2], r[3]) for r in rows] == [
            (saved, g["group_id"], "benchmark", i) for i, g in enumerate(listed)
        ]
        assert [r[4] for r in rows] == listed
        command.downgrade(config, "e00393c4d6fd")
        with engine.connect() as connection:
            restored = dict(
                connection.execute(
                    sa.text(
                        "SELECT benchmark_id, leaderboard_groups FROM custom_benchmarks"
                        " WHERE benchmark_id IN (:s, :u)"
                    ),
                    {"s": saved, "u": untouched},
                ).all()
            )
        assert restored == {saved: listed, untouched: None}
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM custom_benchmarks WHERE owner_id = :u"),
                {"u": user},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :u"), {"u": user}
            )
        engine.dispose()


def test_eval_sets_migration_leaves_every_import_unnamed(
    migrated_database: str,
) -> None:
    """Review (PR 945): an owner may have moved a source's path since an import, so no
    import is named from the path stored now; downgrade drops the column."""
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    user, named, default = f"eval-sets-{uuid4()}", uuid4(), uuid4()
    try:
        command.downgrade(config, "b38ca917f052")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:u, 'contributor'::role)"
                ),
                {"u": user},
            )
            for source_id, repo_id, path in (
                (named, 1, "config/ge.toml"),
                (default, 2, "ge.toml"),
            ):
                connection.execute(
                    sa.text(
                        "INSERT INTO repo_sources (source_id, owner_id,"
                        " installation_id,"
                        " github_repo_id, full_name, default_branch, github_user_id,"
                        " manifest_path)"
                        " VALUES (:s, :u, 1, :r, 'acme/repo', 'main', 3, :p)"
                    ),
                    {"s": source_id, "u": user, "r": repo_id, "p": path},
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO repo_imports (import_id, source_id, commit_sha,"
                        " gate_evidence, state)"
                        " VALUES (:i, :s, :c, 'gate.json', 'done')"
                    ),
                    {"i": uuid4(), "s": source_id, "c": "a" * 40},
                )

        command.upgrade(config, "head")

        with engine.connect() as connection:
            paths = dict(
                connection.execute(
                    sa.text(
                        "SELECT source_id, manifest_path FROM repo_imports"
                        " WHERE source_id IN (:n, :d)"
                    ),
                    {"n": named, "d": default},
                ).all()
            )
        assert paths == {named: None, default: None}
        command.downgrade(config, "b38ca917f052")
        with engine.connect() as connection:
            columns = set(
                connection.scalars(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_name = 'repo_imports'"
                    )
                )
            )
        assert "manifest_path" not in columns
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :u"), {"u": user}
            )
        engine.dispose()


def test_pipeline_git_evidence_nullability_round_trips(
    migrated_database: str,
) -> None:
    config = _alembic_config(migrated_database)
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    definition_id = uuid4()

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO dataset_pipeline_definitions "
                    "(definition_id, catalog_dataset_id, dataset_root, tasks_path, "
                    "manifest_path, task_index_path, source_id, source_revision, "
                    "family, readiness, task_count, adapter_name, adapter_version, "
                    "mapping_digest, "
                    "catalog_commit, catalog_digest, plugin_commit, blocked_reasons) "
                    "VALUES (:definition_id, :catalog_dataset_id, 'example', "
                    "'example/tasks', :manifest_path, :task_index_path, "
                    "'example/source', "
                    "'release-1', 'example', 'runnable', 1, 'catalog-adoption', '1', "
                    ":mapping_digest, NULL, :catalog_digest, NULL, '{}')"
                ),
                {
                    "definition_id": definition_id,
                    "catalog_dataset_id": f"example/{definition_id}",
                    "manifest_path": f"example/{definition_id}/dataset.toml",
                    "task_index_path": f"example/{definition_id}/task-index.json",
                    "mapping_digest": "sha256:" + "a" * 64,
                    "catalog_digest": "sha256:" + "b" * 64,
                },
            )

        command.downgrade(config, "149a1b2c3d4e")

        with engine.connect() as connection:
            row = connection.execute(
                sa.text(
                    "SELECT catalog_commit, plugin_commit "
                    "FROM dataset_pipeline_definitions "
                    "WHERE definition_id = :definition_id"
                ),
                {"definition_id": definition_id},
            ).one()
            nullability = dict(
                connection.execute(
                    sa.text(
                        "SELECT column_name, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_schema = 'public' "
                        "AND table_name = 'dataset_pipeline_definitions' "
                        "AND column_name IN ('catalog_commit', 'plugin_commit')"
                    )
                ).all()
            )

        assert row == ("legacy-unavailable", "legacy-unavailable")
        assert nullability == {
            "catalog_commit": "NO",
            "plugin_commit": "NO",
        }

        command.upgrade(config, "head")
        with engine.connect() as connection:
            upgraded_nullability = dict(
                connection.execute(
                    sa.text(
                        "SELECT column_name, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_schema = 'public' "
                        "AND table_name = 'dataset_pipeline_definitions' "
                        "AND column_name IN ('catalog_commit', 'plugin_commit')"
                    )
                ).all()
            )
        assert upgraded_nullability == {
            "catalog_commit": "YES",
            "plugin_commit": "YES",
        }
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "DELETE FROM dataset_pipeline_definitions "
                    "WHERE definition_id = :definition_id"
                ),
                {"definition_id": definition_id},
            )
        engine.dispose()


def test_task_taxonomy_and_source_date_migration_round_trip(
    migrated_database: str,
) -> None:
    config = _alembic_config(migrated_database)
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    marker = uuid4().hex
    user_id = f"taxonomy-migration-{marker}"
    task_id = uuid4()
    publication_ids = [uuid4() for _ in range(8)]
    names = [
        "apex-agents/apex-agents",
        "gair/agencybench",
        "apexintelligence-ai/asi-bench-seed31415-b1",
        "apexintelligence-ai/asi-bench-seed31415-b2",
        "apexintelligence-ai/asi-bench-seed31415-b3",
        "apexintelligence-ai/asi-bench-seed31415-b4",
        "kumo/kumo",
        "spreadsheetbench-verified/spreadsheetbench-verified",
    ]

    try:
        command.downgrade(config, "150a1b2c3d4e")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:user_id, 'admin'::role)"
                ),
                {"user_id": user_id},
            )
            for ordinal, (dataset_id, name) in enumerate(
                zip(publication_ids, names, strict=True)
            ):
                version = f"migration-{marker}-{ordinal}"
                connection.execute(
                    sa.text(
                        "INSERT INTO datasets "
                        "(dataset_id, name, org, version, content_hash, task_count, "
                        "harbor_payload) VALUES "
                        "(:dataset_id, :name, :org, :version, :content_hash, 0, "
                        "'{}'::jsonb)"
                    ),
                    {
                        "dataset_id": dataset_id,
                        "name": name,
                        "org": name.split("/", maxsplit=1)[0],
                        "version": version,
                        "content_hash": f"migration-{marker}-{ordinal}",
                    },
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO canonical_dataset_publications "
                        "(dataset_id, name, version, source_revision_kind, "
                        "source_revision_value, manifest_digest, manifest_format, "
                        "converter_name, converter_version, converter_mapping_digest, "
                        "harbor_version, source_upstream, source_published_at, "
                        "license_expression, notices, created_by) VALUES "
                        "(:dataset_id, :name, :version, 'opaque', :revision, "
                        ":manifest_digest, 'ge.harbor-dataset-manifest/v1', "
                        "'migration-test', '1', :mapping_digest, 'test', "
                        ":source_upstream, NULL, 'UNKNOWN', '{}', :created_by)"
                    ),
                    {
                        "dataset_id": dataset_id,
                        "name": name,
                        "version": version,
                        "revision": f"migration-{marker}-{ordinal}",
                        "manifest_digest": f"sha256:{ordinal + 1:064x}",
                        "mapping_digest": f"sha256:{ordinal + 3:064x}",
                        "source_upstream": f"urn:migration:{marker}:{ordinal}",
                        "created_by": user_id,
                    },
                )
            connection.execute(
                sa.text(
                    "INSERT INTO tasks "
                    "(task_id, org, name, version, digest, state, contributor_id, "
                    "title, domain) VALUES "
                    "(:task_id, 'migration', :name, 1, :digest, "
                    "'draft'::review_state, :user_id, 'Taxonomy migration', "
                    "' UnCaTeGoRiZeD ')"
                ),
                {
                    "task_id": task_id,
                    "name": f"taxonomy-{marker}",
                    "digest": "sha256:" + marker * 2,
                    "user_id": user_id,
                },
            )

        command.upgrade(config, "head")

        with engine.connect() as connection:
            assert connection.execute(
                sa.text("SELECT domain, category FROM tasks WHERE task_id = :task_id"),
                {"task_id": task_id},
            ).one() == (None, None)
            dates = dict(
                connection.execute(
                    sa.text(
                        "SELECT name, source_published_at "
                        "FROM canonical_dataset_publications "
                        "WHERE dataset_id = ANY(:dataset_ids)"
                    ),
                    {"dataset_ids": publication_ids},
                ).all()
            )
            assert dates == {
                "apex-agents/apex-agents": datetime(
                    2026, 1, 14, 15, 14, 34, tzinfo=UTC
                ),
                "gair/agencybench": datetime(2026, 1, 19, 10, 43, 31, tzinfo=UTC),
                "apexintelligence-ai/asi-bench-seed31415-b1": datetime(
                    2026, 7, 28, 9, 59, 52, tzinfo=UTC
                ),
                "apexintelligence-ai/asi-bench-seed31415-b2": datetime(
                    2026, 7, 28, 9, 59, 52, tzinfo=UTC
                ),
                "apexintelligence-ai/asi-bench-seed31415-b3": datetime(
                    2026, 7, 28, 9, 59, 52, tzinfo=UTC
                ),
                "apexintelligence-ai/asi-bench-seed31415-b4": datetime(
                    2026, 7, 28, 9, 59, 52, tzinfo=UTC
                ),
                "kumo/kumo": datetime(2026, 3, 2, 4, 25, 10, tzinfo=UTC),
                "spreadsheetbench-verified/spreadsheetbench-verified": datetime(
                    2024, 6, 7, 5, 53, 15, tzinfo=UTC
                ),
            }
            assert {
                "task_taxonomy_terms",
                "task_taxonomy_aliases",
                "task_taxonomy_suggestions",
            }.issubset(sa.inspect(connection).get_table_names())

        command.downgrade(config, "150a1b2c3d4e")
        with engine.connect() as connection:
            columns = {
                column["name"]: column
                for column in sa.inspect(connection).get_columns("tasks")
            }
            assert columns["domain"]["nullable"] is False
            assert "category" not in columns
            assert (
                connection.execute(
                    sa.text("SELECT domain FROM tasks WHERE task_id = :task_id"),
                    {"task_id": task_id},
                ).scalar_one()
                == "uncategorized"
            )

        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert dict(
                connection.execute(
                    sa.text(
                        "SELECT name, source_published_at "
                        "FROM canonical_dataset_publications "
                        "WHERE dataset_id = ANY(:dataset_ids)"
                    ),
                    {"dataset_ids": publication_ids},
                ).all()
            ) == {
                "apex-agents/apex-agents": datetime(
                    2026, 1, 14, 15, 14, 34, tzinfo=UTC
                ),
                "gair/agencybench": datetime(2026, 1, 19, 10, 43, 31, tzinfo=UTC),
                "apexintelligence-ai/asi-bench-seed31415-b1": datetime(
                    2026, 7, 28, 9, 59, 52, tzinfo=UTC
                ),
                "apexintelligence-ai/asi-bench-seed31415-b2": datetime(
                    2026, 7, 28, 9, 59, 52, tzinfo=UTC
                ),
                "apexintelligence-ai/asi-bench-seed31415-b3": datetime(
                    2026, 7, 28, 9, 59, 52, tzinfo=UTC
                ),
                "apexintelligence-ai/asi-bench-seed31415-b4": datetime(
                    2026, 7, 28, 9, 59, 52, tzinfo=UTC
                ),
                "kumo/kumo": datetime(2026, 3, 2, 4, 25, 10, tzinfo=UTC),
                "spreadsheetbench-verified/spreadsheetbench-verified": datetime(
                    2024, 6, 7, 5, 53, 15, tzinfo=UTC
                ),
            }
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = :task_id"),
                {"task_id": task_id},
            )
            connection.execute(
                sa.text(
                    "DELETE FROM canonical_dataset_publications "
                    "WHERE dataset_id = ANY(:dataset_ids)"
                ),
                {"dataset_ids": publication_ids},
            )
            connection.execute(
                sa.text("DELETE FROM datasets WHERE dataset_id = ANY(:dataset_ids)"),
                {"dataset_ids": publication_ids},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user_id"),
                {"user_id": user_id},
            )
        engine.dispose()


def test_catalog_source_date_backfill_prefers_sibling_then_upstream_date(
    migrated_database: str,
) -> None:
    """A missing date takes a sibling's earliest, else the listed upstream date."""
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    marker = uuid4().hex
    user_id = f"source-date-{marker}"
    sibling = f"source-date-{marker}/sibling"
    rows = [
        (uuid4(), sibling, "1", datetime(2026, 3, 1, tzinfo=UTC)),
        (uuid4(), sibling, "2", datetime(2026, 2, 1, tzinfo=UTC)),
        (uuid4(), sibling, "3", None),
        (uuid4(), "ale/ale", "1", None),
        (uuid4(), f"source-date-{marker}/unlisted", "1", None),
        (uuid4(), "spreadsheetbench-verified/spreadsheetbench-verified", "1", None),
    ]
    dataset_ids = [row[0] for row in rows]

    try:
        command.downgrade(config, "453d5f70e2e0")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:user_id, 'admin'::role)"
                ),
                {"user_id": user_id},
            )
            for ordinal, (dataset_id, name, version, published) in enumerate(rows):
                tag = f"source-date-{marker}-{ordinal}"
                connection.execute(
                    sa.text(
                        "INSERT INTO datasets "
                        "(dataset_id, name, org, version, content_hash, task_count, "
                        "harbor_payload) VALUES "
                        "(:dataset_id, :name, :org, :version, :tag, 0, '{}'::jsonb)"
                    ),
                    {
                        "dataset_id": dataset_id,
                        "name": name,
                        "org": name.split("/", maxsplit=1)[0],
                        "version": version,
                        "tag": tag,
                    },
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO canonical_dataset_publications "
                        "(dataset_id, name, version, source_revision_kind, "
                        "source_revision_value, manifest_digest, manifest_format, "
                        "converter_name, converter_version, converter_mapping_digest, "
                        "harbor_version, source_upstream, source_published_at, "
                        "license_expression, notices, created_by) VALUES "
                        "(:dataset_id, :name, :version, 'opaque', :tag, "
                        ":manifest_digest, 'ge.harbor-dataset-manifest/v1', "
                        "'migration-test', '1', :mapping_digest, 'test', "
                        "'urn:migration:' || :tag, :published, 'UNKNOWN', '{}', "
                        ":created_by)"
                    ),
                    {
                        "dataset_id": dataset_id,
                        "name": name,
                        "version": version,
                        "tag": tag,
                        "manifest_digest": f"sha256:{ordinal + 1:064x}",
                        "mapping_digest": f"sha256:{ordinal + 3:064x}",
                        "published": published,
                        "created_by": user_id,
                    },
                )

        command.upgrade(config, "head")

        with engine.connect() as connection:
            dates = dict(
                connection.execute(
                    sa.text(
                        "SELECT dataset_id, source_published_at "
                        "FROM canonical_dataset_publications "
                        "WHERE dataset_id = ANY(:dataset_ids)"
                    ),
                    {"dataset_ids": dataset_ids},
                ).all()
            )
        assert [dates[dataset_id] for dataset_id in dataset_ids] == [
            datetime(2026, 3, 1, tzinfo=UTC),
            datetime(2026, 2, 1, tzinfo=UTC),
            datetime(2026, 2, 1, tzinfo=UTC),
            datetime(2026, 5, 4, tzinfo=UTC),
            None,
            None,
        ]
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            for table in ("canonical_dataset_publications", "datasets"):
                connection.execute(
                    sa.text(f"DELETE FROM {table} WHERE dataset_id = ANY(:ids)"),
                    {"ids": dataset_ids},
                )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user_id"),
                {"user_id": user_id},
            )
        engine.dispose()


def test_cost_source_migration_backfills_populated_trials_with_deferred_triggers(
    migrated_database: str,
) -> None:
    """142 upgrades retained costs after 110 installed its deferred trial guard."""
    config = _alembic_config(migrated_database)
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    trial_id = uuid4()

    try:
        command.downgrade(config, "136a1b2c3d4e")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO trials "
                    "(trial_id, trial_name, task_name, agent_name, cost_usd, "
                    "credential_source, harbor_payload) VALUES "
                    "(:trial, 'retained-cost', 'migration-canary', 'nop', 0.61, "
                    "'unknown'::credential_source, '{}'::jsonb)"
                ),
                {"trial": trial_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO cost_attribution (trial_id, cost_usd) "
                    "VALUES (:trial, 0.61)"
                ),
                {"trial": trial_id},
            )

        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert (
                connection.execute(
                    sa.text(
                        "SELECT cost_measurement_source FROM trials "
                        "WHERE trial_id = :trial"
                    ),
                    {"trial": trial_id},
                ).scalar_one()
                == "harbor_context"
            )
            assert (
                connection.execute(
                    sa.text(
                        "SELECT cost_measurement_source FROM cost_attribution "
                        "WHERE trial_id = :trial"
                    ),
                    {"trial": trial_id},
                ).scalar_one()
                == "harbor_context"
            )
    finally:
        command.upgrade(config, "head")
        # This test performs committed, out-of-band migration work rather than
        # using the per-test transaction fixture. Remove its canary so later
        # suites that assert exact trial counts still begin from an empty DB.
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM trials WHERE trial_id = :trial"),
                {"trial": trial_id},
            )
        engine.dispose()


def test_job_env_surface_derives_from_the_provider_table(
    migrated_database: str,
) -> None:
    """Migrated trigger body and ORM CHECK are byte-what the renderer emits.

    Table drift goes red HERE; the fix is the next migration, authored by
    pasting renderer output (138.A; db/job_env_sql.py).
    """
    import sqlalchemy as sa

    from ge_api.db import tables  # noqa: F401  (populates Base.metadata)
    from ge_api.db.base import Base
    from ge_api.db.job_env_sql import (
        render_exact_selector_check,
        render_mapping_function_body,
    )

    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    try:
        with engine.connect() as connection:
            prosrc = connection.execute(
                sa.text(
                    "SELECT prosrc FROM pg_proc "
                    "WHERE proname = 'enforce_job_env_complete_mapping'"
                )
            ).scalar_one()
    finally:
        engine.dispose()
    assert prosrc == render_mapping_function_body()

    check = next(
        str(constraint.sqltext)
        for constraint in Base.metadata.tables["job_env"].constraints
        if isinstance(constraint, sa.CheckConstraint)
        and "exact_selector" in str(constraint.name)
    )
    assert check == render_exact_selector_check()


def test_a_run_group_can_freeze_every_selector_a_job_accepts(
    migrated_database: str,
) -> None:
    """A group copies its first job's selectors, so both tables hold one CHECK."""
    import sqlalchemy as sa

    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    try:
        with engine.connect() as connection:
            checks = dict(
                connection.execute(
                    sa.text(
                        "SELECT conrelid::regclass::text, pg_get_constraintdef(oid) "
                        "FROM pg_constraint WHERE conname LIKE '%exact_selector'"
                    )
                )
                .tuples()
                .all()
            )
    finally:
        engine.dispose()
    assert set(checks) == {"job_env", "run_group_env"}
    assert "openai/byok" in checks["job_env"]
    assert checks["run_group_env"] == checks["job_env"]


def test_gateway_funding_route_check_derives_from_the_provider_table(
    migrated_database: str,
) -> None:
    """ORM and migrated funding-route CHECKs are the renderer's text (460);
    drift goes red here, and the fix is a migration pasting renderer output."""
    from ge_api.db import tables  # noqa: F401  (populates Base.metadata)
    from ge_api.db.base import Base
    from ge_api.db.gateway_routes_sql import render_funding_route_check

    rendered = render_funding_route_check()
    orm_check = next(
        str(constraint.sqltext)
        for constraint in Base.metadata.tables["job_gateway_routes"].constraints
        if isinstance(constraint, sa.CheckConstraint)
        and "funding_route_coherent" in str(constraint.name)
    )
    assert orm_check == rendered

    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    try:
        with engine.connect() as connection:
            installed = connection.scalar(
                sa.text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE "
                    "conname = 'ck_job_gateway_routes_funding_route_coherent'"
                )
            )
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE parity_routes "
                    "(LIKE job_gateway_routes INCLUDING DEFAULTS)"
                )
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE parity_routes ADD CONSTRAINT parity_check "
                    f"CHECK ({rendered})"
                )
            )
            expected = connection.scalar(
                sa.text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conname = 'parity_check'"
                )
            )
            connection.rollback()
    finally:
        engine.dispose()
    assert installed == expected
    assert "'deepseek'" in installed


def test_a_platform_route_may_name_only_a_self_hosted_entry(
    migrated_database: str,
) -> None:
    """A self-hosted route keeps platform funding and names its endpoint model's
    alias as its entry; any other entry on a platform route is still refused."""
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    user_id = f"self-hosted-route-{uuid4()}"
    job_id = uuid4()
    insert_route = sa.text(
        "INSERT INTO job_gateway_routes "
        "(job_id,gateway_id,key_alias,model,protocol,secret_ref,funding_route,"
        "deployment_alias,model_context_length) "
        "VALUES (:j,'litellm-primary','ge-job-' || :j,"
        "'self-hosted/unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF',"
        "'anthropic_compatible','file:opaque','platform',:entry,128000)"
    )
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"),
                {"u": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions "
                    "(job_id,submitted_by,status,harbor_job_config) "
                    "VALUES (:j,:u,'pending','{}'::jsonb)"
                ),
                {"j": job_id, "u": user_id},
            )
        for refused in ("ge-own-0123456789abcdef-0123456789ab", "sh-nothex00-model"):
            with (
                pytest.raises(sa.exc.DBAPIError, match="funding_route_coherent"),
                engine.begin() as connection,
            ):
                connection.execute(insert_route, {"j": job_id, "entry": refused})
        with engine.begin() as connection:
            connection.execute(
                insert_route,
                {
                    "j": job_id,
                    "entry": "sh-a08ef901-unsloth-nvidia-nemotron-ud-q4-k-xl",
                },
            )
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_gateway_routes WHERE job_id=:j"),
                {"j": job_id},
            )
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id=:j"), {"j": job_id}
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:u"), {"u": user_id}
            )
        engine.dispose()


def test_a_deepseek_byok_route_passes_the_funding_route_check(
    migrated_database: str,
) -> None:
    """460: the byo_api_key branch admits a DeepSeek key's route; a provider with
    no upstream row (google) is still refused by the same CHECK."""
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    user_id = f"deepseek-route-{uuid4()}"
    credential_id, job_id = uuid4(), uuid4()
    insert_route = sa.text(
        "INSERT INTO job_gateway_routes "
        "(job_id,gateway_id,key_alias,model,protocol,secret_ref,funding_route,"
        "credential_id,provider,upstream_model,deployment_alias,"
        "input_cost_per_token,output_cost_per_token,catalog_endpoint,"
        "catalog_observed_at) "
        "VALUES (:j,'litellm-primary','ge-job-' || :j,'ge-ci-x','openai_compatible',"
        "'file:opaque','byo_api_key',:c,CAST(:p AS credential_provider),"
        "'deepseek/deepseek-flash','ge-ci-' || :j,3e-7,1.2e-6,"
        "'https://api.deepseek.com/models',now())"
    )
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"),
                {"u": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO user_credentials "
                    "(credential_id,user_id,provider,kind,label,secret_ref,"
                    "fingerprint,hint) "
                    "VALUES (:c,:u,'deepseek','api_key','ds','opaque','fp','hint')"
                ),
                {"c": credential_id, "u": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions "
                    "(job_id,submitted_by,status,harbor_job_config) "
                    "VALUES (:j,:u,'pending','{}'::jsonb)"
                ),
                {"j": job_id, "u": user_id},
            )
        with (
            pytest.raises(sa.exc.DBAPIError, match="funding_route_coherent"),
            engine.begin() as connection,
        ):
            connection.execute(
                insert_route, {"j": job_id, "c": credential_id, "p": "google"}
            )
        with engine.begin() as connection:
            connection.execute(
                insert_route, {"j": job_id, "c": credential_id, "p": "deepseek"}
            )
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_gateway_routes WHERE job_id=:j"),
                {"j": job_id},
            )
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id=:j"), {"j": job_id}
            )
            connection.execute(
                sa.text("DELETE FROM user_credentials WHERE credential_id=:c"),
                {"c": credential_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:u"), {"u": user_id}
            )
        engine.dispose()


def test_deepseek_enum_downgrade_is_refused_while_credentials_exist(
    downgrade_refusal_database: str,
) -> None:
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"deepseek-migration-{uuid4()}"
    credential_id = uuid4()
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO user_credentials "
                    "(credential_id,user_id,provider,kind,label,secret_ref,"
                    "fingerprint,hint) "
                    "VALUES (:id,:user,'deepseek','api_key','migration guard',"
                    "'opaque','fingerprint','sk-...test')"
                ),
                {"id": credential_id, "user": user_id},
            )

        # 460 review: as 118 does for OpenRouter, a stored DeepSeek credential
        # refuses the downgrade an older binary could not deserialize.
        with pytest.raises(sa.exc.DBAPIError, match="DeepSeek credentials exist"):
            command.downgrade(config, "462a1b2c3d4e")
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM user_credentials WHERE credential_id=:id"),
                {"id": credential_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:user"), {"user": user_id}
            )
        engine.dispose()


def test_meta_enum_downgrade_is_refused_while_credentials_exist(
    downgrade_refusal_database: str,
) -> None:
    """A stored Meta key cannot ride a downgrade an older binary could not load."""
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"meta-migration-{uuid4()}"
    credential_id = uuid4()
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO user_credentials "
                    "(credential_id,user_id,provider,kind,label,secret_ref,"
                    "fingerprint,hint) "
                    "VALUES (:id,:user,'meta','api_key','migration guard',"
                    "'opaque','fingerprint','meta_...test')"
                ),
                {"id": credential_id, "user": user_id},
            )

        with pytest.raises(
            sa.exc.DBAPIError, match="cannot downgrade: Meta credentials exist"
        ):
            command.downgrade(config, "6519f00fbe02")
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM user_credentials WHERE credential_id=:id"),
                {"id": credential_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:user"), {"user": user_id}
            )
        engine.dispose()


def test_login_entry_downgrade_is_refused_while_the_gateway_holds_an_entry(
    downgrade_refusal_database: str,
) -> None:
    """Dropping the table would strand a user's key on the gateway with no record."""
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"login-entry-{uuid4()}"
    credential_id = uuid4()
    alias = f"ge-own-{credential_id.hex}-0123456789ab"
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO user_credentials "
                    "(credential_id,user_id,provider,kind,label,secret_ref,"
                    "fingerprint,hint) "
                    "VALUES (:id,:user,'deepseek','api_key','migration guard',"
                    "'opaque','fingerprint','sk-...test')"
                ),
                {"id": credential_id, "user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO gateway_login_models "
                    "(deployment_alias,gateway_id,credential_id,upstream_model,"
                    "api_base,credential_secret_ref,input_cost_per_token,"
                    "output_cost_per_token,registered_at) "
                    "VALUES (:alias,'https://gateway.test',:id,"
                    "'deepseek/deepseek-flash','https://api.deepseek.com','opaque',"
                    "0.0000003,0.0000012,now())"
                ),
                {"alias": alias, "id": credential_id},
            )

        with pytest.raises(sa.exc.DBAPIError, match="own-key gateway entries exist"):
            command.downgrade(config, "d3f4a7b9c015")

        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "UPDATE gateway_login_models SET removed_at = now() "
                    "WHERE deployment_alias = :alias"
                ),
                {"alias": alias},
            )
        command.downgrade(config, "d3f4a7b9c015")
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM gateway_login_models WHERE credential_id=:id"),
                {"id": credential_id},
            )
            connection.execute(
                sa.text("DELETE FROM user_credentials WHERE credential_id=:id"),
                {"id": credential_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:user"), {"user": user_id}
            )
        engine.dispose()


def test_dev_role_downgrade_is_refused_while_a_dev_exists(
    downgrade_refusal_database: str,
) -> None:
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"dev-role-{uuid4()}"
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES (:user, 'dev')"),
                {"user": user_id},
            )
        with pytest.raises(sa.exc.DBAPIError, match="users hold the dev role"):
            command.downgrade(config, "0a0bcd627c72")
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:user"), {"user": user_id}
            )
        engine.dispose()


def test_live_claude_model_shape_reaches_the_database(migrated_database: str) -> None:
    """A current OAuth alias is accepted without admitting another CLI's model."""
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    accepted, refused = uuid4(), uuid4()
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions (job_id, status, harbor_job_config) "
                    "VALUES (:accepted, 'pending', '{}'::jsonb), "
                    "(:refused, 'pending', '{}'::jsonb)"
                ),
                {"accepted": accepted, "refused": refused},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_env (job_id, name, value) VALUES "
                    "(:job, 'REWARDKIT_JUDGE', 'claude-code'), "
                    "(:job, 'REWARDKIT_MODEL', 'fable[1m]')"
                ),
                {"job": accepted},
            )
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_env (job_id, name, value) VALUES "
                    "(:job, 'REWARDKIT_JUDGE', 'claude-code'), "
                    "(:job, 'REWARDKIT_MODEL', 'gpt-5.6-sol')"
                ),
                {"job": refused},
            )
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id IN (:a, :r)"),
                {"a": accepted, "r": refused},
            )
        engine.dispose()


def test_live_claude_model_downgrade_refuses_and_preserves_rules(
    downgrade_refusal_database: str,
) -> None:
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    job_id = uuid4()
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions (job_id, status, harbor_job_config) "
                    "VALUES (:job, 'pending', '{}'::jsonb)"
                ),
                {"job": job_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_env (job_id, name, value) VALUES "
                    "(:job, 'REWARDKIT_JUDGE', 'claude-code'), "
                    "(:job, 'REWARDKIT_MODEL', 'fable[1m]')"
                ),
                {"job": job_id},
            )

        # Later migrations sit above 232; step down to it first so the guard
        # under test is the one that refuses. The preserved-rules baseline is
        # taken HERE, at 232 -- not at head, which later migrations may still
        # extend with unrelated selector rows (425).
        command.downgrade(config, "232a1b2c3d4e")
        with engine.connect() as connection:
            rules_before = (
                connection.execute(
                    sa.text(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conname = 'ck_job_env_exact_selector' "
                        "UNION ALL "
                        "SELECT pg_get_functiondef(oid) FROM pg_proc "
                        "WHERE proname = 'enforce_job_env_complete_mapping' "
                        "ORDER BY 1"
                    )
                )
                .scalars()
                .all()
            )
        with pytest.raises(
            sa.exc.DBAPIError,
            match="cannot downgrade: live Claude OAuth model values exist",
        ):
            command.downgrade(config, "-1")

        with engine.connect() as connection:
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
                == "232a1b2c3d4e"
            )
            rules_after = (
                connection.execute(
                    sa.text(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conname = 'ck_job_env_exact_selector' "
                        "UNION ALL "
                        "SELECT pg_get_functiondef(oid) FROM pg_proc "
                        "WHERE proname = 'enforce_job_env_complete_mapping' "
                        "ORDER BY 1"
                    )
                )
                .scalars()
                .all()
            )
            assert rules_after == rules_before
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = :job"),
                {"job": job_id},
            )
        engine.dispose()


def test_draft_gate_migration_binds_legacy_history_and_restores_append_only(
    migrated_database: str,
) -> None:
    """A nullable legacy subject is attributed without weakening immutability."""
    config = _alembic_config(migrated_database)
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    user_id = f"legacy-draft-gate-{uuid4()}"
    task_id, job_id, history_id, history_rung_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    digest = "sha256:" + "d" * 64

    try:
        command.downgrade(config, "108b1c2d3e4f")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) "
                    "VALUES (:user, 'contributor'::role)"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO tasks (task_id, org, name, version, digest, "
                    "archive_digest, state, contributor_id, title, domain) VALUES "
                    "(:task, 'legacy', 'draft-gate', 1, :digest, :digest, "
                    "'draft'::review_state, :user, 'legacy draft gate', 'test')"
                ),
                {"task": task_id, "digest": digest, "user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions "
                    "(job_id, submitted_by, status, harbor_job_config) VALUES "
                    "(:job, :user, 'succeeded'::run_status, '{}'::jsonb)"
                ),
                {"job": job_id, "user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO validity_gate_runs (job_id, task_id, digest, rung) "
                    "VALUES (:job, :task, :digest, 'nop'::gate_rung)"
                ),
                {"job": job_id, "task": task_id, "digest": digest},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO gate_history "
                    "(history_id, digest, task_id, checked_at, outcome, "
                    "canary_present, schema_valid, quality_check_passed, n_rungs) "
                    "VALUES (:history, :digest, NULL, now(), "
                    "'oracle_below_one'::gate_outcome, true, true, true, 1)"
                ),
                {"history": history_id, "digest": digest},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO gate_history_rungs "
                    "(history_rung_id, history_id, rung, job_id, reward, "
                    "exceptions, n_trials) VALUES "
                    "(:history_rung, :history, 'nop'::gate_rung, :job, 0.0, 0, 0)"
                ),
                {
                    "history_rung": history_rung_id,
                    "history": history_id,
                    "job": job_id,
                },
            )

        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text(
                        "SELECT task_id FROM gate_history WHERE history_id = :history"
                    ),
                    {"history": history_id},
                )
                == task_id
            )

        with (
            pytest.raises(sa.exc.DBAPIError) as caught,
            engine.begin() as connection,
        ):
            connection.execute(
                sa.text(
                    "UPDATE gate_history SET checked_at = now() "
                    "WHERE history_id = :history"
                ),
                {"history": history_id},
            )
        assert caught.value.orig.sqlstate == "23000"
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "ALTER TABLE gate_history_rungs DISABLE TRIGGER "
                    "trg_gate_history_rungs_append_only"
                )
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE gate_history DISABLE TRIGGER "
                    "trg_gate_history_append_only"
                )
            )
            connection.execute(
                sa.text(
                    "DELETE FROM gate_history_rungs "
                    "WHERE history_rung_id = :history_rung"
                ),
                {"history_rung": history_rung_id},
            )
            connection.execute(
                sa.text("DELETE FROM gate_history WHERE history_id = :history"),
                {"history": history_id},
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE gate_history ENABLE TRIGGER "
                    "trg_gate_history_append_only"
                )
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE gate_history_rungs ENABLE TRIGGER "
                    "trg_gate_history_rungs_append_only"
                )
            )
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = :job"),
                {"job": job_id},
            )
            connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = :task"),
                {"task": task_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user"),
                {"user": user_id},
            )
        engine.dispose()


def test_draft_gate_migration_refuses_lossy_downgrade(
    downgrade_refusal_database: str,
) -> None:
    """The task-only parent schema must never erase immutable draft evidence."""
    config = _alembic_config(downgrade_refusal_database)
    sync_url = downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    user_id = f"draft-gate-downgrade-{uuid4()}"
    draft_id, revision_id = uuid4(), uuid4()
    digest = "sha256:" + "e" * 64

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) "
                    "VALUES (:user, 'contributor'::role)"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO task_drafts "
                    "(draft_id, contributor_id, org, name, current_revision_id) "
                    "VALUES (:draft, :user, 'migration', 'downgrade', :revision)"
                ),
                {"draft": draft_id, "user": user_id, "revision": revision_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO draft_revisions "
                    "(revision_id, draft_id, sequence, manifest_digest, "
                    "harbor_digest, created_by) VALUES "
                    "(:revision, :draft, 1, :digest, :digest, :user)"
                ),
                {
                    "revision": revision_id,
                    "draft": draft_id,
                    "digest": digest,
                    "user": user_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO draft_revision_gate_results (revision_id, digest) "
                    "VALUES (:revision, :digest)"
                ),
                {"revision": revision_id, "digest": digest},
            )

        with pytest.raises(sa.exc.DBAPIError, match="immutable draft gate evidence"):
            command.downgrade(config, "108b1c2d3e4f")
    finally:
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text("SELECT to_regclass('ix_trials_evaluation_config_task')")
                )
                == "ix_trials_evaluation_config_task"
            )
            assert (
                connection.scalar(
                    sa.text("SELECT to_regclass('ix_job_submissions_task_recent_runs')")
                )
                == "ix_job_submissions_task_recent_runs"
            )
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "DELETE FROM draft_revision_gate_results "
                    "WHERE revision_id = :revision"
                ),
                {"revision": revision_id},
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE task_drafts DROP CONSTRAINT "
                    "fk_task_drafts_current_revision_same_draft"
                )
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE draft_revisions DISABLE TRIGGER "
                    "trg_draft_revisions_append_only"
                )
            )
            connection.execute(
                sa.text("DELETE FROM draft_revisions WHERE revision_id = :revision"),
                {"revision": revision_id},
            )
            connection.execute(
                sa.text("DELETE FROM task_drafts WHERE draft_id = :draft"),
                {"draft": draft_id},
            )
            # The draft keys check at commit; run those checks before the ALTER.
            connection.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
            connection.execute(
                sa.text(
                    "ALTER TABLE draft_revisions ENABLE TRIGGER "
                    "trg_draft_revisions_append_only"
                )
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE task_drafts ADD CONSTRAINT "
                    "fk_task_drafts_current_revision_same_draft "
                    "FOREIGN KEY (draft_id, current_revision_id) "
                    "REFERENCES draft_revisions(draft_id, revision_id) "
                    "ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED"
                )
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user"),
                {"user": user_id},
            )
        engine.dispose()


def test_draft_approval_downgrade_refuses_and_preserves_review_evidence(
    downgrade_refusal_database: str,
) -> None:
    """PR36 must refuse, not erase, every newly durable approval subject."""
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"draft-approval-downgrade-{uuid4()}"
    draft_id, revision_id, task_id, submission_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    digest = "sha256:" + uuid4().hex * 2
    manifest_digest = "sha256:" + uuid4().hex * 2
    name = f"approval-{task_id.hex}"

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO task_drafts "
                    "(draft_id, contributor_id, org, name, current_revision_id) "
                    "VALUES (:draft, :user, 'migration', :name, :revision)"
                ),
                {
                    "draft": draft_id,
                    "user": user_id,
                    "name": name,
                    "revision": revision_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO draft_revisions "
                    "(revision_id, draft_id, sequence, manifest_digest, harbor_digest, "
                    "created_by) "
                    "VALUES (:revision, :draft, 1, :manifest, :digest, :user)"
                ),
                {
                    "revision": revision_id,
                    "draft": draft_id,
                    "manifest": manifest_digest,
                    "digest": digest,
                    "user": user_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO tasks "
                    "(task_id, org, name, version, digest, archive_digest, "
                    "source_draft_revision_id, state, contributor_id, title, domain) "
                    "VALUES (:task, 'migration', :name, 1, :digest, :manifest, "
                    ":revision, 'draft', :user, 'approval', 'test')"
                ),
                {
                    "task": task_id,
                    "digest": digest,
                    "manifest": manifest_digest,
                    "name": name,
                    "revision": revision_id,
                    "user": user_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO submissions "
                    "(submission_id, draft_revision_id, contributor_id, target, state) "
                    "VALUES (:submission, :revision, :user, 'review_only', 'submitted')"
                ),
                {
                    "submission": submission_id,
                    "revision": revision_id,
                    "user": user_id,
                },
            )

        with pytest.raises(sa.exc.DBAPIError, match="promoted draft review data"):
            command.downgrade(config, "108d1e2f3a4b")

        with engine.connect() as connection:
            counts = connection.execute(
                sa.text(
                    "SELECT "
                    "(SELECT count(*) FROM submissions "
                    "WHERE submission_id = :submission), "
                    "(SELECT count(*) FROM tasks WHERE task_id = :task "
                    " AND source_draft_revision_id = :revision)"
                ),
                {
                    "submission": submission_id,
                    "task": task_id,
                    "revision": revision_id,
                },
            ).one()
        assert counts == (1, 1)
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM submissions WHERE submission_id = :submission"),
                {"submission": submission_id},
            )
            connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = :task"), {"task": task_id}
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE task_drafts DROP CONSTRAINT "
                    "fk_task_drafts_current_revision_same_draft"
                )
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE draft_revisions DISABLE TRIGGER "
                    "trg_draft_revisions_append_only"
                )
            )
            connection.execute(
                sa.text("DELETE FROM draft_revisions WHERE revision_id = :revision"),
                {"revision": revision_id},
            )
            connection.execute(
                sa.text("DELETE FROM task_drafts WHERE draft_id = :draft"),
                {"draft": draft_id},
            )
            # The draft keys check at commit; run those checks before the ALTER.
            connection.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
            connection.execute(
                sa.text(
                    "ALTER TABLE draft_revisions ENABLE TRIGGER "
                    "trg_draft_revisions_append_only"
                )
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE task_drafts ADD CONSTRAINT "
                    "fk_task_drafts_current_revision_same_draft "
                    "FOREIGN KEY (draft_id, current_revision_id) "
                    "REFERENCES draft_revisions(draft_id, revision_id) "
                    "ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED"
                )
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user"), {"user": user_id}
            )
        engine.dispose()


def test_draft_quality_migration_refuses_to_drop_paid_evidence(
    downgrade_refusal_database: str,
) -> None:
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"draft-quality-downgrade-{uuid4()}"
    draft_id, revision_id, oracle_id, quality_id = (uuid4() for _ in range(4))
    digest = "sha256:" + "d" * 64
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) "
                    "VALUES (:user, 'contributor'::role)"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO task_drafts "
                    "(draft_id, contributor_id, org, name, current_revision_id) "
                    "VALUES (:draft, :user, 'migration', 'quality', :revision)"
                ),
                {"draft": draft_id, "user": user_id, "revision": revision_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO draft_revisions "
                    "(revision_id, draft_id, sequence, manifest_digest, "
                    "harbor_digest, created_by) VALUES "
                    "(:revision, :draft, 1, :digest, :digest, :user)"
                ),
                {
                    "revision": revision_id,
                    "draft": draft_id,
                    "digest": digest,
                    "user": user_id,
                },
            )
            for job_id in (oracle_id, quality_id):
                connection.execute(
                    sa.text(
                        "INSERT INTO job_submissions "
                        "(job_id, kind, submitted_by, status, harbor_job_config) "
                        "VALUES (:job, 'validity_gate', :user, 'pending', '{}')"
                    ),
                    {"job": job_id, "user": user_id},
                )
            connection.execute(
                sa.text(
                    "INSERT INTO validity_gate_runs "
                    "(job_id, draft_revision_id, digest, rung, oracle_authorized) "
                    "VALUES (:job, :revision, :digest, 'oracle', true)"
                ),
                {"job": oracle_id, "revision": revision_id, "digest": digest},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO draft_quality_check_runs "
                    "(job_id, revision_id, digest, predecessor_oracle_job_id, "
                    "harbor_version, agent, model, rubric_digest, prompt_digest, "
                    "output_digest) VALUES (:quality, :revision, :digest, :oracle, "
                    "'0.21.0', 'claude-code', 'claude-sonnet-4-6', :digest, "
                    ":digest, :digest)"
                ),
                {
                    "quality": quality_id,
                    "revision": revision_id,
                    "digest": digest,
                    "oracle": oracle_id,
                },
            )

        with pytest.raises(sa.exc.DBAPIError, match="durable draft quality evidence"):
            command.downgrade(config, "108c1d2e3f4a")
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM draft_quality_check_runs WHERE job_id = :job"),
                {"job": quality_id},
            )
            connection.execute(
                sa.text("DELETE FROM validity_gate_runs WHERE job_id = :job"),
                {"job": oracle_id},
            )
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id IN (:a, :b)"),
                {"a": oracle_id, "b": quality_id},
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE task_drafts DROP CONSTRAINT "
                    "fk_task_drafts_current_revision_same_draft"
                )
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE draft_revisions DISABLE TRIGGER "
                    "trg_draft_revisions_append_only"
                )
            )
            connection.execute(
                sa.text("DELETE FROM draft_revisions WHERE revision_id = :revision"),
                {"revision": revision_id},
            )
            connection.execute(
                sa.text("DELETE FROM task_drafts WHERE draft_id = :draft"),
                {"draft": draft_id},
            )
            # The draft keys check at commit; run those checks before the ALTER.
            connection.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
            connection.execute(
                sa.text(
                    "ALTER TABLE draft_revisions ENABLE TRIGGER "
                    "trg_draft_revisions_append_only"
                )
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE task_drafts ADD CONSTRAINT "
                    "fk_task_drafts_current_revision_same_draft "
                    "FOREIGN KEY (draft_id, current_revision_id) "
                    "REFERENCES draft_revisions(draft_id, revision_id) "
                    "ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED"
                )
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user"), {"user": user_id}
            )
        engine.dispose()


def test_trial_provenance_and_submission_target_backfill(
    migrated_database: str,
) -> None:
    """The 103 migration preserves known spend and existing RFQ intent."""
    config = _alembic_config(migrated_database)
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    contributor = f"legacy-contributor-{uuid4()}"
    lab = f"legacy-lab-{uuid4()}"
    org = f"legacy-{uuid4()}"
    task_review, task_rfq = uuid4(), uuid4()
    trial_known, trial_unknown = uuid4(), uuid4()
    job_id, rfq_id = uuid4(), uuid4()
    digests = (
        "sha256:" + task_review.hex * 2,
        "sha256:" + task_rfq.hex * 2,
    )

    try:
        command.downgrade(config, "104c1d2e3f4a")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES "
                    "(:contributor, 'contributor'::role), (:lab, 'lab'::role)"
                ),
                {"contributor": contributor, "lab": lab},
            )
            for (task_id, name), digest in zip(
                ((task_review, "review"), (task_rfq, "rfq")), digests, strict=True
            ):
                connection.execute(
                    sa.text(
                        "INSERT INTO tasks (task_id, org, name, version, digest, "
                        "archive_digest, state, contributor_id, title, domain) "
                        "VALUES (:task, :org, :name, 1, :digest, :digest, "
                        "'draft'::review_state, :contributor, :name, 'test')"
                    ),
                    {
                        "task": task_id,
                        "name": name,
                        "digest": digest,
                        "org": org,
                        "contributor": contributor,
                    },
                )
            connection.execute(
                sa.text(
                    "INSERT INTO rfqs (rfq_id, lab_id, title, spec_markdown, state, "
                    "target_volume, price_band_min_usd_cents, "
                    "price_band_max_usd_cents) VALUES "
                    "(:rfq, :lab, 'legacy rfq', 'spec', 'open'::rfq_state, 1, 1, 2)"
                ),
                {"rfq": rfq_id, "lab": lab},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO submissions "
                    "(task_id, contributor_id, rfq_id, state) VALUES "
                    "(:review, :contributor, NULL, 'submitted'::review_state), "
                    "(:rfq_task, :contributor, :rfq, 'submitted'::review_state)"
                ),
                {
                    "review": task_review,
                    "rfq_task": task_rfq,
                    "contributor": contributor,
                    "rfq": rfq_id,
                },
            )
            for trial_id in (trial_known, trial_unknown):
                connection.execute(
                    sa.text(
                        "INSERT INTO trials "
                        "(trial_id, trial_name, task_name, agent_name, harbor_payload) "
                        "VALUES (:trial, :name, 'legacy-task', 'nop', '{}'::jsonb)"
                    ),
                    {"trial": trial_id, "name": str(trial_id)},
                )
            connection.execute(
                sa.text(
                    "INSERT INTO cost_attribution (trial_id, credential_source) "
                    "VALUES (:trial, 'byo_api_key'::credential_source)"
                ),
                {"trial": trial_known},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions "
                    "(job_id, status, harbor_job_config) "
                    "VALUES (:job, 'pending'::run_status, '{}'::jsonb)"
                ),
                {"job": job_id},
            )

        command.upgrade(config, "head")

        with engine.connect() as connection:
            assert dict(
                connection.execute(
                    sa.text(
                        "SELECT trial_id, credential_source::text FROM trials "
                        "WHERE trial_id IN (:known, :unknown)"
                    ),
                    {"known": trial_known, "unknown": trial_unknown},
                ).all()
            ) == {trial_known: "byo_api_key", trial_unknown: "unknown"}
            assert dict(
                connection.execute(
                    sa.text(
                        "SELECT task_id, target::text FROM submissions "
                        "WHERE task_id IN (:review, :rfq_task)"
                    ),
                    {"review": task_review, "rfq_task": task_rfq},
                ).all()
            ) == {task_review: "review_only", task_rfq: "rfq"}
            assert (
                connection.scalar(
                    sa.text(
                        "SELECT credential_source FROM job_submissions "
                        "WHERE job_id = :job"
                    ),
                    {"job": job_id},
                )
                is None
            )
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM submissions WHERE task_id IN (:a, :b)"),
                {"a": task_review, "b": task_rfq},
            )
            connection.execute(
                sa.text("DELETE FROM rfqs WHERE rfq_id = :rfq"), {"rfq": rfq_id}
            )
            connection.execute(
                sa.text("DELETE FROM trials WHERE trial_id IN (:a, :b)"),
                {"a": trial_known, "b": trial_unknown},
            )
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = :job"),
                {"job": job_id},
            )
            connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id IN (:a, :b)"),
                {"a": task_review, "b": task_rfq},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id IN (:a, :b)"),
                {"a": contributor, "b": lab},
            )
        engine.dispose()


def test_gate_oracle_authorization_preserves_only_active_legacy_ladders(
    migrated_database: str,
) -> None:
    config = _alembic_config(migrated_database)
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    user_id = f"legacy-gate-{uuid4()}"
    task_id, active_job_id, finished_job_id = uuid4(), uuid4(), uuid4()
    digest = "sha256:" + "a" * 64
    try:
        command.downgrade(config, "016a1b2c3d4e")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) "
                    "VALUES (:user, 'contributor'::role)"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO tasks (task_id, org, name, version, digest, "
                    "archive_digest, "
                    "state, contributor_id, title, domain) VALUES "
                    "(:task, 'legacy', 'gate', 1, :digest, :digest, "
                    "'draft'::review_state, "
                    ":user, 'legacy gate', 'test')"
                ),
                {"task": task_id, "digest": digest, "user": user_id},
            )
            for job_id, status in (
                (active_job_id, "pending"),
                (finished_job_id, "succeeded"),
            ):
                connection.execute(
                    sa.text(
                        "INSERT INTO job_submissions "
                        "(job_id, status, harbor_job_config, estimated_usd) "
                        "VALUES (:job, CAST(:status AS run_status), '{}'::jsonb, 0.25)"
                    ),
                    {"job": job_id, "status": status},
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO validity_gate_runs "
                        "(job_id, task_id, digest, rung) "
                        "VALUES (:job, :task, :digest, 'nop'::gate_rung)"
                    ),
                    {"job": job_id, "task": task_id, "digest": digest},
                )

        command.upgrade(config, "head")
        with engine.connect() as connection:
            rows = connection.execute(
                sa.text(
                    "SELECT job_id, oracle_authorized FROM validity_gate_runs "
                    "WHERE job_id IN (:active, :finished)"
                ),
                {"active": active_job_id, "finished": finished_job_id},
            ).all()
            assert dict(rows) == {active_job_id: True, finished_job_id: False}
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id IN (:a, :f)"),
                {"a": active_job_id, "f": finished_job_id},
            )
            connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = :task"), {"task": task_id}
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user"), {"user": user_id}
            )
        engine.dispose()


def test_job_env_security_sweep_and_database_policy(migrated_database: str) -> None:
    """Historical plaintext is removed and cannot be reintroduced by raw SQL.

    This deliberately seeds the schema *before* the remediation migration.  The
    old name-only CHECK admitted arbitrary values under innocent names and also
    admitted incomplete RewardKit selector combinations.  The migration must
    preserve every complete reviewed mapping, delete every unsafe mapping as a
    unit, and fail queued work without ever copying a value into diagnostics.
    """
    config = _alembic_config(migrated_database)
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    parent_revision = "101b2c3d4e5f"
    engine = sa.create_engine(sync_url)

    valid = {
        "empty": {},
        "claude": {"REWARDKIT_JUDGE": "claude-code"},
        "codex": {"REWARDKIT_JUDGE": "codex"},
        "codex_model": {
            "REWARDKIT_JUDGE": "codex",
            "REWARDKIT_MODEL": "gpt-5.2",
        },
    }
    unsafe = {
        "opaque": {"LEGACY_SELECTOR": "plaintext-must-disappear"},
        "bad_value": {"REWARDKIT_JUDGE": "plaintext-under-approved-name"},
        "model_only": {"REWARDKIT_MODEL": "gpt-5.2"},
        "wrong_pair": {
            "REWARDKIT_JUDGE": "claude-code",
            "REWARDKIT_MODEL": "gpt-5.2",
        },
        # The whole mapping must go.  Keeping the reviewed row would silently
        # turn a refused historical request into a different valid request.
        "mixed": {
            "REWARDKIT_JUDGE": "codex",
            "MY_TOKEN": "another-plaintext-value",
        },
    }
    ids = {name: uuid4() for name in (*valid, *unsafe, "running_unsafe")}

    try:
        command.downgrade(config, parent_revision)
        with engine.begin() as connection:
            for name, job_id in ids.items():
                status = "running" if name == "running_unsafe" else "pending"
                connection.execute(
                    sa.text(
                        "INSERT INTO job_submissions "
                        "(job_id, status, harbor_job_config, last_error) "
                        "VALUES (:job_id, CAST(:status AS run_status), '{}'::jsonb, "
                        ":last_error)"
                    ),
                    {
                        "job_id": job_id,
                        "status": status,
                        "last_error": "existing-running-diagnostic"
                        if status == "running"
                        else None,
                    },
                )
            mappings = {
                **valid,
                **unsafe,
                "running_unsafe": {"ORPHANED_ENV": "running-plaintext-value"},
            }
            for name, mapping in mappings.items():
                for selector_name, value in mapping.items():
                    connection.execute(
                        sa.text(
                            "INSERT INTO job_env (job_id, name, value) "
                            "VALUES (:job_id, :name, :value)"
                        ),
                        {"job_id": ids[name], "name": selector_name, "value": value},
                    )

        command.upgrade(config, "head")

        with engine.connect() as connection:
            for name, mapping in valid.items():
                rows = connection.execute(
                    sa.text(
                        "SELECT name, value FROM job_env WHERE job_id = :job_id "
                        "ORDER BY name"
                    ),
                    {"job_id": ids[name]},
                ).all()
                assert rows == sorted(mapping.items())
                job = connection.execute(
                    sa.text(
                        "SELECT status::text, last_error, finished_at FROM "
                        "job_submissions WHERE job_id = :job_id"
                    ),
                    {"job_id": ids[name]},
                ).one()
                assert job == ("pending", None, None)

            for name, mapping in unsafe.items():
                assert (
                    connection.scalar(
                        sa.text("SELECT count(*) FROM job_env WHERE job_id = :job_id"),
                        {"job_id": ids[name]},
                    )
                    == 0
                )
                status, diagnostic, finished_at = connection.execute(
                    sa.text(
                        "SELECT status::text, last_error, finished_at FROM "
                        "job_submissions WHERE job_id = :job_id"
                    ),
                    {"job_id": ids[name]},
                ).one()
                assert status == "failed"
                assert finished_at is not None
                assert diagnostic == (
                    "unsupported historical job environment removed; "
                    f"selector row count: {len(mapping)}; selector name(s): "
                    + ", ".join(sorted(mapping))
                )
                for value in mapping.values():
                    assert value not in diagnostic

            assert (
                connection.scalar(
                    sa.text("SELECT count(*) FROM job_env WHERE job_id = :job_id"),
                    {"job_id": ids["running_unsafe"]},
                )
                == 0
            )
            running = connection.execute(
                sa.text(
                    "SELECT status::text, last_error, finished_at FROM "
                    "job_submissions WHERE job_id = :job_id"
                ),
                {"job_id": ids["running_unsafe"]},
            ).one()
            assert running == ("running", "existing-running-diagnostic", None)

        # The exact row policy rejects both unknown names and opaque values
        # smuggled under a reviewed name.
        for selector_name, value in (
            ("MY_TOKEN", "opaque"),
            ("REWARDKIT_JUDGE", "not-a-reviewed-judge"),
            ("REWARDKIT_MODEL", "not-a-reviewed-model"),
        ):
            with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "INSERT INTO job_env (job_id, name, value) "
                        "VALUES (:job_id, :name, :value)"
                    ),
                    {
                        "job_id": ids["empty"],
                        "name": selector_name,
                        "value": value,
                    },
                )

        # Row-level validation is insufficient: the model selector is reviewed
        # only with the Codex judge.  The deferred database constraint validates
        # the complete mapping at commit while allowing either insertion order.
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_env (job_id, name, value) "
                    "VALUES (:job_id, 'REWARDKIT_MODEL', 'gpt-5.2')"
                ),
                {"job_id": ids["empty"]},
            )

        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_env (job_id, name, value) "
                    "VALUES (:job_id, 'REWARDKIT_MODEL', 'gpt-5.2')"
                ),
                {"job_id": ids["claude"]},
            )

        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_env (job_id, name, value) VALUES "
                    "(:job_id, 'REWARDKIT_MODEL', 'gpt-5.2'), "
                    "(:job_id, 'REWARDKIT_JUDGE', 'codex')"
                ),
                {"job_id": ids["empty"]},
            )
    finally:
        # A failed assertion must not strand the session database behind head.
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = :job_id"),
                [{"job_id": job_id} for job_id in ids.values()],
            )
        engine.dispose()


def test_job_env_mapping_policy_serializes_concurrent_changes(
    migrated_database: str,
) -> None:
    """Concurrent valid-looking row changes cannot write-skew the mapping."""
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    job_id = uuid4()
    blocker = engine.connect()
    blocker_transaction = None

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions "
                    "(job_id, status, harbor_job_config) "
                    "VALUES (:job_id, 'pending'::run_status, '{}'::jsonb)"
                ),
                {"job_id": job_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_env (job_id, name, value) "
                    "VALUES (:job_id, 'REWARDKIT_JUDGE', 'codex')"
                ),
                {"job_id": job_id},
            )

        blocker_transaction = blocker.begin()
        blocker.execute(
            sa.text(
                "INSERT INTO job_env (job_id, name, value) "
                "VALUES (:job_id, 'REWARDKIT_MODEL', 'gpt-5.2')"
            ),
            {"job_id": job_id},
        )

        competing_pid: Queue[int] = Queue()

        def delete_judge() -> None:
            with engine.connect() as connection:
                transaction = connection.begin()
                connection.execute(sa.text("SET LOCAL statement_timeout = '10s'"))
                competing_pid.put(connection.scalar(sa.text("SELECT pg_backend_pid()")))
                try:
                    connection.execute(
                        sa.text(
                            "DELETE FROM job_env "
                            "WHERE job_id = :job_id "
                            "AND name = 'REWARDKIT_JUDGE'"
                        ),
                        {"job_id": job_id},
                    )
                    transaction.commit()
                except BaseException:
                    transaction.rollback()
                    raise

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(delete_judge)
            try:
                pid = competing_pid.get(timeout=2)
                deadline = time.monotonic() + 2
                wait_event_type = None
                while time.monotonic() < deadline:
                    with engine.connect() as observer:
                        wait_event_type = observer.scalar(
                            sa.text(
                                "SELECT wait_event_type FROM pg_stat_activity "
                                "WHERE pid = :pid"
                            ),
                            {"pid": pid},
                        )
                    if wait_event_type == "Lock":
                        break
                    time.sleep(0.01)
                assert wait_event_type == "Lock"

                blocker_transaction.commit()
                blocker_transaction = None
                with pytest.raises(sa.exc.IntegrityError):
                    future.result(timeout=2)
            finally:
                # Release the SQL blocker before the executor joins its thread.
                if blocker_transaction is not None:
                    blocker_transaction.rollback()
                    blocker_transaction = None

        with engine.connect() as connection:
            assert connection.execute(
                sa.text(
                    "SELECT name, value FROM job_env WHERE job_id = :job_id "
                    "ORDER BY name"
                ),
                {"job_id": job_id},
            ).all() == [
                ("REWARDKIT_JUDGE", "codex"),
                ("REWARDKIT_MODEL", "gpt-5.2"),
            ]
    finally:
        if blocker_transaction is not None:
            blocker_transaction.rollback()
        blocker.close()
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = :job_id"),
                {"job_id": job_id},
            )
        engine.dispose()


def test_diagnostic_model_identity_serializes_with_member_insertion(
    migrated_database: str,
) -> None:
    """A model cannot change identity while a model set starts referencing it."""
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    model_id = uuid4()
    model_set_id = uuid4()
    member_id = uuid4()
    blocker = engine.connect()
    blocker_transaction = None

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO models (model_id, name, provider) "
                    "VALUES (:model_id, 'race-model', 'before')"
                ),
                {"model_id": model_id},
            )

        blocker_transaction = blocker.begin()
        blocker.execute(
            sa.text(
                "INSERT INTO diagnostic_model_sets "
                "(model_set_id, name, version, n_members) "
                "VALUES (:model_set_id, :name, 1, 1)"
            ),
            {"model_set_id": model_set_id, "name": f"race-{model_set_id}"},
        )
        blocker.execute(
            sa.text(
                "INSERT INTO diagnostic_model_set_members "
                "(member_id, model_set_id, model_id, ordinal) "
                "VALUES (:member_id, :model_set_id, :model_id, 0)"
            ),
            {
                "member_id": member_id,
                "model_set_id": model_set_id,
                "model_id": model_id,
            },
        )

        competing_pid: Queue[int] = Queue()

        def rename_model() -> None:
            with engine.connect() as connection:
                transaction = connection.begin()
                connection.execute(sa.text("SET LOCAL statement_timeout = '10s'"))
                competing_pid.put(connection.scalar(sa.text("SELECT pg_backend_pid()")))
                try:
                    connection.execute(
                        sa.text(
                            "UPDATE models SET provider = 'after' "
                            "WHERE model_id = :model_id"
                        ),
                        {"model_id": model_id},
                    )
                    transaction.commit()
                except BaseException:
                    transaction.rollback()
                    raise

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(rename_model)
            try:
                pid = competing_pid.get(timeout=2)
                deadline = time.monotonic() + 2
                wait_event_type = None
                while time.monotonic() < deadline:
                    with engine.connect() as observer:
                        wait_event_type = observer.scalar(
                            sa.text(
                                "SELECT wait_event_type FROM pg_stat_activity "
                                "WHERE pid = :pid"
                            ),
                            {"pid": pid},
                        )
                    if wait_event_type == "Lock":
                        break
                    time.sleep(0.01)
                assert wait_event_type == "Lock"

                blocker_transaction.commit()
                blocker_transaction = None
                with pytest.raises(sa.exc.IntegrityError, match="model identity"):
                    future.result(timeout=2)
            finally:
                # Release the SQL blocker before the executor joins its thread.
                if blocker_transaction is not None:
                    blocker_transaction.rollback()
                    blocker_transaction = None

        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text("SELECT provider FROM models WHERE model_id = :model_id"),
                    {"model_id": model_id},
                )
                == "before"
            )
    finally:
        if blocker_transaction is not None:
            blocker_transaction.rollback()
        blocker.close()
        with engine.begin() as connection:
            # These rows are append-only in production. This test owns its
            # synthetic UUIDs and temporarily disables only those two table
            # triggers so the shared test database is left hermetic.
            connection.execute(
                sa.text(
                    "ALTER TABLE diagnostic_model_set_members DISABLE TRIGGER "
                    "trg_diagnostic_model_set_members_append_only"
                )
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE diagnostic_model_sets DISABLE TRIGGER "
                    "trg_diagnostic_model_sets_append_only"
                )
            )
            connection.execute(
                sa.text(
                    "DELETE FROM diagnostic_model_set_members "
                    "WHERE member_id = :member_id"
                ),
                {"member_id": member_id},
            )
            connection.execute(
                sa.text(
                    "DELETE FROM diagnostic_model_sets "
                    "WHERE model_set_id = :model_set_id"
                ),
                {"model_set_id": model_set_id},
            )
            connection.execute(
                sa.text("DELETE FROM models WHERE model_id = :model_id"),
                {"model_id": model_id},
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE diagnostic_model_set_members ENABLE TRIGGER "
                    "trg_diagnostic_model_set_members_append_only"
                )
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE diagnostic_model_sets ENABLE TRIGGER "
                    "trg_diagnostic_model_sets_append_only"
                )
            )
        engine.dispose()


def test_plain_harbor_updates_survive_diagnostic_table_removal(
    migrated_database: str,
) -> None:
    """Domain triggers must not make Harbor depend on optional diagnostics."""
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    user_id = f"diagnostic-removal-{uuid4()}"
    task_id, model_id, trial_id, grade_id = uuid4(), uuid4(), uuid4(), uuid4()
    digest = "sha256:" + "e" * 64

    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) "
                    "VALUES (:user_id, 'contributor'::role)"
                ),
                {"user_id": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO tasks "
                    "(task_id, org, name, version, digest, state, contributor_id, "
                    "title, domain) VALUES "
                    "(:task_id, 'plain-harbor', :name, 1, :digest, "
                    "'draft'::review_state, :user_id, 'plain Harbor', 'test')"
                ),
                {
                    "task_id": task_id,
                    "name": str(task_id),
                    "digest": digest,
                    "user_id": user_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO models (model_id, name, provider) "
                    "VALUES (:model_id, 'plain-model', 'before')"
                ),
                {"model_id": model_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO trials "
                    "(trial_id, trial_name, task_id, task_name, task_digest, "
                    "agent_name, model_id, credential_source, harbor_payload) VALUES "
                    "(:trial_id, 'plain-trial', :task_id, 'plain-harbor/task', "
                    ":digest, 'nop', :model_id, "
                    "'unknown'::credential_source, '{}'::jsonb)"
                ),
                {
                    "trial_id": trial_id,
                    "task_id": task_id,
                    "digest": digest,
                    "model_id": model_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO gt_grades "
                    "(grade_id, trial_id, criterion_id, score, is_binary, grader_id) "
                    "VALUES (:grade_id, :trial_id, 'plain', 1.0, true, :user_id)"
                ),
                {"grade_id": grade_id, "trial_id": trial_id, "user_id": user_id},
            )

            for table in (
                "diagnostic_model_set_members",
                "hint_curve_point_evidence",
                "failure_attributions",
                "discrimination_evidence",
                "gate_history_trials",
                "calibration_points",
            ):
                connection.execute(sa.text(f'DROP TABLE "{table}" CASCADE'))

            connection.execute(
                sa.text(
                    "UPDATE models SET provider = 'after' WHERE model_id = :model_id"
                ),
                {"model_id": model_id},
            )
            connection.execute(
                sa.text(
                    "UPDATE trials SET agent_name = 'oracle' WHERE trial_id = :trial_id"
                ),
                {"trial_id": trial_id},
            )
            connection.execute(
                sa.text("UPDATE gt_grades SET score = 0.0 WHERE grade_id = :grade_id"),
                {"grade_id": grade_id},
            )
            connection.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
        finally:
            transaction.rollback()
    engine.dispose()


async def test_expected_tables_exist(session) -> None:
    """Every table SPEC 7.1 names, present and categorized.

    Listed explicitly rather than counted: a count passes when someone deletes
    `calibration_points` and adds `notes`.
    """
    category_a = {"trials", "trial_rewards", "jobs", "datasets", "agents", "models"}
    category_b = {
        "users",
        "identities",
        "user_capabilities",
        "contributors",
        "contributor_domains",
        "gt_grades",
        "calibration_points",
        "calibration_summaries",
        "listings",
        "listing_sample_tasks",
        "listing_domain_tags",
        "access_grants",
        "rfqs",
        "rfq_domain_tags",
        "rfq_required_criterion_kinds",
        "rfq_required_apps",
        "rfq_submissions",
        "submissions",
        "reviews",
        "review_comments",
        "registry_components",
        "catalog_apps",
        "catalog_app_domains",
        "catalog_app_tools",
        "catalog_app_credentials",
        "mcp_intake",
        "ledger_entries",
        "cost_attribution",
        "job_serving_providers",
        "job_submissions",
        "run_group_attempt_executions",
        "run_group_attempt_current_executions",
        "run_group_attempt_retry_requests",
        "run_group_operator_retry_requests",
        "run_group_operator_retry_reasons",
        "validity_gate_results",
        "task_shares",
        "diagnostic_model_sets",
        "diagnostic_model_set_members",
        "hint_curve_runs",
        "hint_curve_points",
        "hint_curve_point_evidence",
        "hint_curve_summaries",
        "failure_attribution_runs",
        "failure_attributions",
        "discrimination_runs",
        "discrimination_results",
        "discrimination_evidence",
        "gate_history",
        "gate_history_rungs",
        "gate_history_trials",
    }
    category_c = {"tasks"}

    present = set(
        await session.scalars(
            sa.text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        )
    )
    missing = (category_a | category_b | category_c) - present
    assert not missing, f"missing tables: {sorted(missing)}"


async def test_category_a_tables_carry_a_payload(session) -> None:
    """Harbor-authored records keep the whole validated document.

    This is the storage rule for category A, asserted rather than assumed:
    losing `harbor_payload` on any of these tables would mean losing every
    field we did not think to promote.
    """
    for table in ("trials", "jobs", "datasets"):
        column_type = await session.scalar(
            sa.text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name = :t AND column_name = 'harbor_payload'"
            ).bindparams(t=table)
        )
        assert column_type == "jsonb", f"{table}.harbor_payload is {column_type}"


async def test_trial_provenance_and_submission_target_schema_contract(session) -> None:
    """Ticket 103 provenance and delivery intent are database facts.

    Trials must always retain the credential source used for their run, while a
    queued job may not have selected its launch credentials yet. Submission
    target is explicit and exactly coherent with the optional RFQ relationship;
    deleting an RFQ must not silently rewrite that durable intent.
    """
    result = await session.execute(
        sa.text(
            "SELECT table_name, column_name, is_nullable, column_default, udt_name "
            "FROM information_schema.columns "
            "WHERE table_schema = 'public' AND ("
            "(table_name = 'trials' AND column_name = 'credential_source') OR "
            "(table_name = 'job_submissions' "
            "AND column_name = 'credential_source') OR "
            "(table_name = 'gate_history_rungs' AND column_name IN "
            "('job_credential_source', 'trial_credential_source')) OR "
            "(table_name = 'validity_gate_runs' "
            "AND column_name = 'result_recorded_at') OR "
            "(table_name = 'validity_gate_results' "
            "AND column_name = 'evidence_history_id') OR "
            "(table_name = 'submissions' "
            "AND column_name IN ('target', 'evidence_history_id')))"
        )
    )
    columns = {
        (table_name, column_name): (is_nullable, column_default, udt_name)
        for table_name, column_name, is_nullable, column_default, udt_name in result
    }
    assert columns == {
        ("trials", "credential_source"): ("NO", None, "credential_source"),
        ("job_submissions", "credential_source"): (
            "YES",
            None,
            "credential_source",
        ),
        ("gate_history_rungs", "job_credential_source"): (
            "YES",
            None,
            "credential_source",
        ),
        ("gate_history_rungs", "trial_credential_source"): (
            "YES",
            None,
            "credential_source",
        ),
        ("validity_gate_runs", "result_recorded_at"): (
            "YES",
            None,
            "timestamptz",
        ),
        ("validity_gate_results", "evidence_history_id"): (
            "YES",
            None,
            "uuid",
        ),
        ("submissions", "target"): ("NO", None, "submission_target"),
        ("submissions", "evidence_history_id"): ("YES", None, "uuid"),
    }

    constraint = await session.scalar(
        sa.text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'submissions'::regclass "
            "AND conname = 'ck_submissions_target_matches_rfq'"
        )
    )
    assert constraint is not None
    assert "target = 'rfq'::submission_target" in constraint
    assert "rfq_id IS NOT NULL" in constraint
    assert "'review_only'::submission_target" in constraint
    assert "'catalog'::submission_target" in constraint
    assert "rfq_id IS NULL" in constraint

    delete_action = await session.scalar(
        sa.text(
            "SELECT confdeltype::text FROM pg_constraint "
            "WHERE conrelid = 'submissions'::regclass "
            "AND confrelid = 'rfqs'::regclass "
            "AND contype = 'f' AND conkey = ARRAY[("
            "SELECT attnum FROM pg_attribute "
            "WHERE attrelid = 'submissions'::regclass "
            "AND attname = 'rfq_id')]::smallint[]"
        )
    )
    assert delete_action == "r"

    evidence_fk = await session.scalar(
        sa.text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'submissions'::regclass "
            "AND conname = 'fk_submissions_evidence_history_task'"
        )
    )
    assert evidence_fk is not None
    assert "(evidence_history_id, task_id)" in evidence_fk
    assert "gate_history(history_id, task_id)" in evidence_fk
    assert "ON DELETE RESTRICT" in evidence_fk

    current_evidence_fk = await session.scalar(
        sa.text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'validity_gate_results'::regclass "
            "AND conname = 'fk_validity_gate_results_evidence_history_task'"
        )
    )
    assert current_evidence_fk is not None
    assert "(evidence_history_id, task_id)" in current_evidence_fk
    assert "gate_history(history_id, task_id)" in current_evidence_fk
    assert "ON DELETE RESTRICT" in current_evidence_fk

    history_uniques = set(
        await session.scalars(
            sa.text(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid IN "
                "('gate_history'::regclass, 'gate_history_rungs'::regclass) "
                "AND contype = 'u'"
            )
        )
    )
    # A Harbor checks job seals nop and oracle under one job id, each rung once.
    assert "uq_gate_history_rungs_job_id_rung" in history_uniques
    assert "uq_gate_history_rungs_job_id" not in history_uniques
    assert "uq_gate_history_digest_checked_at" not in history_uniques


def test_exactly_one_alembic_head() -> None:
    """Only one Alembic head may exist."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1, (
        f"expected exactly one alembic head, found {len(heads)}: {heads}. "
        "Rebase the newer migration's down_revision onto the current head -- "
        "see the reserved-revision convention in .notes/tickets/README.md."
    )


def test_runtime_schema_revision_is_the_single_alembic_head() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))

    assert ScriptDirectory.from_config(config).get_heads() == [alembic_head()]


def test_no_downgrade_commits_part_way() -> None:
    """A downgrade stays in one transaction, so a later refusal rolls it all back."""
    import ast

    committing = []
    for path in sorted((API_ROOT / "migrations" / "versions").glob("*.py")):
        functions = {
            node.name: node
            for node in ast.parse(path.read_text()).body
            if isinstance(node, ast.FunctionDef)
        }
        reached: set[str] = set()
        pending = ["downgrade"]
        while pending:
            name = pending.pop()
            if name in reached or name not in functions:
                continue
            reached.add(name)
            for node in ast.walk(functions[name]):
                if isinstance(node, ast.Name):
                    pending.append(node.id)
                elif (
                    isinstance(node, ast.Attribute) and node.attr == "autocommit_block"
                ):
                    committing.append(path.name)
    assert not committing, (
        f"{sorted(set(committing))} commit inside downgrade(): a refusal further "
        "down the chain then leaves the schema below head with no way back up."
    )


def test_automatic_retry_authority_migration_is_fail_closed(
    migrated_database: str,
) -> None:
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    with engine.connect() as connection:
        group_columns = {
            row.column_name: (row.column_default, row.is_nullable)
            for row in connection.execute(
                sa.text(
                    "SELECT column_name, column_default, is_nullable "
                    "FROM information_schema.columns WHERE table_name='run_groups' "
                    "AND column_name IN "
                    "('retry_max_retries', 'retry_spend_ceiling_usd')"
                )
            )
        }
        execution_columns = set(
            connection.scalars(
                sa.text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name='run_group_attempt_executions' "
                    "AND column_name IN "
                    "('automatic_retry_decision', "
                    "'automatic_retry_evaluated_at', "
                    "'automatic_retry_error')"
                )
            )
        )
        constraints = set(
            connection.scalars(
                sa.text(
                    "SELECT conname FROM pg_constraint WHERE conrelid IN "
                    "('run_groups'::regclass, "
                    "'run_group_attempt_executions'::regclass)"
                )
            )
        )
    engine.dispose()

    assert group_columns == {
        "retry_max_retries": (None, "NO"),
        "retry_spend_ceiling_usd": (None, "NO"),
    }
    assert execution_columns == {
        "automatic_retry_decision",
        "automatic_retry_evaluated_at",
        "automatic_retry_error",
    }
    assert {
        "ck_run_groups_retry_max_retries_nonnegative",
        "ck_run_groups_retry_spend_ceiling_nonnegative",
        "ck_run_group_attempt_executions_auto_retry_complete",
        "ck_run_group_attempt_executions_auto_retry_supported",
        "ck_run_group_attempt_executions_auto_retry_error_exact",
    }.issubset(constraints)


def test_legacy_group_total_remains_unknown_after_migration(
    migrated_database: str,
) -> None:
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    user_id = f"group-backfill-{uuid4()}"
    dataset_id = uuid4()
    group_id = uuid4()
    digest = "sha256:" + "a" * 64
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO datasets "
                    "(dataset_id, name, org, version, content_hash, "
                    "task_count, harbor_payload) "
                    "VALUES (:dataset, :name, 'ticket-154', '1', :digest, 0, '{}')"
                ),
                {
                    "dataset": dataset_id,
                    "name": f"ticket-154/{dataset_id}",
                    "digest": digest,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO canonical_dataset_publications "
                    "(dataset_id, name, version, source_revision_kind, "
                    "source_revision_value, manifest_digest, manifest_format, "
                    "converter_name, converter_version, converter_mapping_digest, "
                    "harbor_version, source_upstream, license_expression, "
                    "license_source, notices, created_by) VALUES "
                    "(:dataset, :name, '1', 'git_commit', :revision, :digest, "
                    "'ge.harbor-dataset-manifest/v1', 'test', '1', :digest, "
                    "'0.21.0', 'https://example.invalid/source', 'Apache-2.0', "
                    "'https://example.invalid/license', '{}', :user)"
                ),
                {
                    "dataset": dataset_id,
                    "name": f"ticket-154/{dataset_id}",
                    "revision": "b" * 40,
                    "digest": digest,
                    "user": user_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO run_groups "
                    "(group_id, dataset_id, dataset_manifest_digest, submitted_by, "
                    "idempotency_key, request_digest, task_set_digest, n_attempts, "
                    "selected_task_count, total_task_count, target_count, "
                    "planned_trial_count, retry_max_retries, "
                    "retry_spend_ceiling_usd, environment) VALUES "
                    "(:group, :dataset, :digest, :user, 'backfill', :digest, "
                    ":digest, 1, 3, 3, 1, 3, 0, 0, 'docker')"
                ),
                {
                    "group": group_id,
                    "dataset": dataset_id,
                    "digest": digest,
                    "user": user_id,
                },
            )

        command.downgrade(config, "160a1b2c3d4e")
        command.upgrade(config, "head")

        with engine.connect() as connection:
            retained_total = connection.scalar(
                sa.text(
                    "SELECT total_task_count FROM run_groups WHERE group_id=:group"
                ),
                {"group": group_id},
            )
            ambiguous_slot_count = connection.scalar(
                sa.text(
                    "SELECT count(*) FROM run_group_attempt_slots WHERE group_id=:group"
                ),
                {"group": group_id},
            )
        assert retained_total is None
        assert ambiguous_slot_count == 0
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM run_groups WHERE group_id=:group"),
                {"group": group_id},
            )
            connection.execute(
                sa.text(
                    "DELETE FROM canonical_dataset_publications "
                    "WHERE dataset_id=:dataset"
                ),
                {"dataset": dataset_id},
            )
            connection.execute(
                sa.text("DELETE FROM datasets WHERE dataset_id=:dataset"),
                {"dataset": dataset_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:user"), {"user": user_id}
            )
        engine.dispose()


def test_complete_legacy_group_backfills_slots_and_initial_jobs(
    downgrade_refusal_database: str,
) -> None:
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"group-slot-backfill-{uuid4()}"
    dataset_id, group_id = uuid4(), uuid4()
    task_ids = [uuid4(), uuid4()]
    job_ids = [uuid4(), uuid4()]
    replacement_job_id = uuid4()
    digest = "sha256:" + "c" * 64
    task_digests = ["sha256:" + character * 64 for character in ("d", "e")]
    try:
        command.downgrade(config, "154d1b2c3d4e")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO datasets "
                    "(dataset_id, name, org, version, content_hash, "
                    "task_count, harbor_payload) VALUES "
                    "(:dataset, :name, 'ticket-154', '1', :digest, 2, '{}')"
                ),
                {
                    "dataset": dataset_id,
                    "name": f"ticket-154/{dataset_id}",
                    "digest": digest,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO canonical_dataset_publications "
                    "(dataset_id, name, version, source_revision_kind, "
                    "source_revision_value, manifest_digest, manifest_format, "
                    "converter_name, converter_version, converter_mapping_digest, "
                    "harbor_version, source_upstream, license_expression, "
                    "license_source, notices, created_by) VALUES "
                    "(:dataset, :name, '1', 'git_commit', :revision, :digest, "
                    "'ge.harbor-dataset-manifest/v1', 'test', '1', :digest, "
                    "'0.21.0', 'https://example.invalid/source', 'Apache-2.0', "
                    "'https://example.invalid/license', '{}', :user)"
                ),
                {
                    "dataset": dataset_id,
                    "name": f"ticket-154/{dataset_id}",
                    "revision": "f" * 40,
                    "digest": digest,
                    "user": user_id,
                },
            )
            for ordinal, (task_id, task_digest, job_id) in enumerate(
                zip(task_ids, task_digests, job_ids, strict=True)
            ):
                connection.execute(
                    sa.text(
                        "INSERT INTO tasks "
                        "(task_id, org, name, version, digest, archive_digest, "
                        "state, contributor_id, title, domain) VALUES "
                        "(:task, 'ticket-154', :name, 1, :digest, :digest, "
                        "'draft'::review_state, :user, :name, 'test')"
                    ),
                    {
                        "task": task_id,
                        "name": f"slot-backfill-{ordinal}",
                        "digest": task_digest,
                        "user": user_id,
                    },
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO job_submissions "
                        "(job_id, submitted_by, task_id, status, harbor_job_config) "
                        "VALUES (:job, :user, :task, 'pending', '{}')"
                    ),
                    {"job": job_id, "user": user_id, "task": task_id},
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO canonical_dataset_tasks "
                        "(dataset_id, ordinal, source_task_id, harbor_name, "
                        "bundle_path, task_id, task_digest, bundle_manifest_digest, "
                        "step_count, verifier_environment_mode, environment_type, "
                        "criterion_count, dimensions, app_identities) VALUES "
                        "(:dataset, :ordinal, :name, :name, :path, :task, :digest, "
                        ":digest, 1, 'separate', 'docker', 0, '{}', '{}')"
                    ),
                    {
                        "dataset": dataset_id,
                        "ordinal": ordinal,
                        "name": f"source-{ordinal}",
                        "path": f"tasks/{ordinal}",
                        "task": task_id,
                        "digest": task_digest,
                    },
                )
            connection.execute(
                sa.text(
                    "INSERT INTO run_groups "
                    "(group_id, dataset_id, dataset_manifest_digest, submitted_by, "
                    "idempotency_key, request_digest, task_set_digest, n_attempts, "
                    "selected_task_count, total_task_count, target_count, "
                    "planned_trial_count, environment) VALUES "
                    "(:group, :dataset, :digest, :user, 'complete-backfill', "
                    ":digest, :digest, 3, 2, 2, 2, 12, 'docker')"
                ),
                {
                    "group": group_id,
                    "dataset": dataset_id,
                    "digest": digest,
                    "user": user_id,
                },
            )
            for ordinal, (task_id, task_digest, job_id) in enumerate(
                zip(task_ids, task_digests, job_ids, strict=True)
            ):
                connection.execute(
                    sa.text(
                        "INSERT INTO run_group_tasks "
                        "(group_id, ordinal, task_id, task_digest, archive_digest) "
                        "VALUES (:group, :ordinal, :task, :digest, :digest)"
                    ),
                    {
                        "group": group_id,
                        "ordinal": ordinal,
                        "task": task_id,
                        "digest": task_digest,
                    },
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO run_group_jobs (job_id, group_id, task_id) "
                        "VALUES (:job, :group, :task)"
                    ),
                    {"job": job_id, "group": group_id, "task": task_id},
                )
            for ordinal, harness in enumerate(("nop", "oracle")):
                connection.execute(
                    sa.text(
                        "INSERT INTO run_group_targets "
                        "(group_id, ordinal, harness, model_name) "
                        "VALUES (:group, :ordinal, :harness, NULL)"
                    ),
                    {"group": group_id, "ordinal": ordinal, "harness": harness},
                )

        command.upgrade(config, "head")
        with engine.connect() as connection:
            sample_domain = connection.execute(
                sa.text(
                    "SELECT sample_ordinal, n_attempts "
                    "FROM run_group_sample_ordinals WHERE group_id=:group "
                    "ORDER BY sample_ordinal"
                ),
                {"group": group_id},
            ).all()
            slot_coordinates = connection.execute(
                sa.text(
                    "SELECT task_id, target_ordinal, sample_ordinal "
                    "FROM run_group_attempt_slots WHERE group_id=:group"
                ),
                {"group": group_id},
            ).all()
            initial_counts = connection.execute(
                sa.text(
                    "SELECT initial_jobs.task_id, initial_jobs.job_id, count(*) "
                    "FROM run_group_attempt_initial_jobs AS initial_jobs "
                    "WHERE initial_jobs.group_id=:group "
                    "GROUP BY initial_jobs.task_id, initial_jobs.job_id "
                    "ORDER BY initial_jobs.task_id"
                ),
                {"group": group_id},
            ).all()
            execution_counts = connection.execute(
                sa.text(
                    "SELECT executions.task_id, executions.job_id, "
                    "count(*), min(executions.attempt_number), "
                    "count(current.slot_id) "
                    "FROM run_group_attempt_executions AS executions "
                    "JOIN run_group_attempt_current_executions AS current "
                    "ON current.slot_id=executions.slot_id "
                    "AND current.attempt_number=executions.attempt_number "
                    "AND current.job_id=executions.job_id "
                    "WHERE executions.group_id=:group "
                    "GROUP BY executions.task_id, executions.job_id "
                    "ORDER BY executions.task_id"
                ),
                {"group": group_id},
            ).all()
        assert sample_domain == [(0, 3), (1, 3), (2, 3)]
        assert sorted(slot_coordinates) == sorted(
            (task_id, target_ordinal, sample_ordinal)
            for task_id in task_ids
            for target_ordinal in range(2)
            for sample_ordinal in range(3)
        )
        assert sorted(
            (task_id, job_id, count) for task_id, job_id, count in initial_counts
        ) == sorted(
            (task_id, job_id, 6)
            for task_id, job_id in zip(task_ids, job_ids, strict=True)
        )
        assert sorted(execution_counts) == sorted(
            (task_id, job_id, 6, 0, 6)
            for task_id, job_id in zip(task_ids, job_ids, strict=True)
        )
        with engine.begin() as connection:
            slot_id = connection.execute(
                sa.text(
                    "SELECT slot_id FROM run_group_attempt_executions "
                    "WHERE group_id=:group AND task_id=:task "
                    "ORDER BY slot_id LIMIT 1"
                ),
                {"group": group_id, "task": task_ids[0]},
            ).scalar_one()
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions "
                    "(job_id, submitted_by, task_id, status, harbor_job_config, "
                    "retry_of_job_id) VALUES "
                    "(:replacement, :user, :task, 'pending', '{}'::jsonb, :job)"
                ),
                {
                    "replacement": replacement_job_id,
                    "user": user_id,
                    "task": task_ids[0],
                    "job": job_ids[0],
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO run_group_attempt_executions "
                    "(slot_id, attempt_number, group_id, task_id, job_id, "
                    "predecessor_attempt_number, predecessor_job_id, reason_code, "
                    "next_attempt_at) VALUES "
                    "(:slot, 1, :group, :task, :replacement, 0, :job, "
                    "'worker_lease_loss', now())"
                ),
                {
                    "slot": slot_id,
                    "group": group_id,
                    "task": task_ids[0],
                    "replacement": replacement_job_id,
                    "job": job_ids[0],
                },
            )
            connection.execute(
                sa.text(
                    "UPDATE run_group_attempt_current_executions "
                    "SET attempt_number=1, job_id=:replacement WHERE slot_id=:slot"
                ),
                {"replacement": replacement_job_id, "slot": slot_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO run_group_attempt_retry_requests "
                    "(request_id, slot_id, group_id, task_id, submitted_by, "
                    "idempotency_key, request_digest, source_attempt_number, "
                    "source_job_id, reason_code, next_attempt_at, max_retries, "
                    "spend_ceiling_usd, replacement_attempt_number, "
                    "replacement_job_id) VALUES "
                    # No ceiling, as an operator's request stores it at head.
                    "(:request, :slot, :group, :task, :user, 'lossy-guard', "
                    ":digest, 0, :job, 'worker_lease_loss', now(), 2, NULL, "
                    "1, :replacement)"
                ),
                {
                    "request": uuid4(),
                    "slot": slot_id,
                    "group": group_id,
                    "task": task_ids[0],
                    "user": user_id,
                    "digest": digest,
                    "job": job_ids[0],
                    "replacement": replacement_job_id,
                },
            )
        with pytest.raises(sa.exc.DBAPIError, match="retry evidence"):
            command.downgrade(config, "154d2a3b4c5e")
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM run_groups WHERE group_id=:group"),
                {"group": group_id},
            )
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = ANY(:jobs)"),
                {"jobs": [*job_ids, replacement_job_id]},
            )
            connection.execute(
                sa.text("UPDATE datasets SET task_count=0 WHERE dataset_id=:dataset"),
                {"dataset": dataset_id},
            )
            connection.execute(
                sa.text(
                    "DELETE FROM canonical_dataset_publications "
                    "WHERE dataset_id=:dataset"
                ),
                {"dataset": dataset_id},
            )
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = ANY(:tasks)"),
                {"tasks": task_ids},
            )
            connection.execute(
                sa.text("DELETE FROM datasets WHERE dataset_id=:dataset"),
                {"dataset": dataset_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:user"), {"user": user_id}
            )
        engine.dispose()


def test_attempt_execution_upgrade_refuses_mismatched_initial_job_task(
    migrated_database: str,
) -> None:
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    user_id = f"group-lineage-guard-{uuid4()}"
    dataset_id, group_id, task_id, job_id, slot_id = (uuid4() for _ in range(5))
    digest = "sha256:" + uuid4().hex * 2
    try:
        command.downgrade(config, "154d2a3b4c5e")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO datasets (dataset_id, name, org, version, "
                    "content_hash, task_count, harbor_payload) VALUES "
                    "(:dataset, :name, 'ticket-154', '1', :digest, 1, '{}')"
                ),
                {
                    "dataset": dataset_id,
                    "name": f"ticket-154/{dataset_id}",
                    "digest": digest,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO canonical_dataset_publications "
                    "(dataset_id, name, version, source_revision_kind, "
                    "source_revision_value, manifest_digest, manifest_format, "
                    "converter_name, converter_version, converter_mapping_digest, "
                    "harbor_version, source_upstream, license_expression, "
                    "license_source, notices, created_by) VALUES "
                    "(:dataset, :name, '1', 'git_commit', :revision, :digest, "
                    "'ge.harbor-dataset-manifest/v1', 'test', '1', :digest, "
                    "'0.21.0', 'https://example.invalid/source', 'Apache-2.0', "
                    "'https://example.invalid/license', '{}', :user)"
                ),
                {
                    "dataset": dataset_id,
                    "name": f"ticket-154/{dataset_id}",
                    "revision": "f" * 40,
                    "digest": digest,
                    "user": user_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO tasks (task_id, org, name, version, digest, "
                    "archive_digest, state, contributor_id, title, domain) VALUES "
                    "(:task, 'ticket-154', :name, 1, :digest, :digest, "
                    "'draft'::review_state, :user, :name, 'test')"
                ),
                {
                    "task": task_id,
                    "name": f"lineage-guard-{task_id}",
                    "digest": digest,
                    "user": user_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO canonical_dataset_tasks "
                    "(dataset_id, ordinal, source_task_id, harbor_name, "
                    "bundle_path, task_id, task_digest, bundle_manifest_digest, "
                    "step_count, verifier_environment_mode, environment_type, "
                    "criterion_count, dimensions, app_identities) VALUES "
                    "(:dataset, 0, :name, :name, 'tasks/0', :task, :digest, "
                    ":digest, 1, 'separate', 'docker', 0, '{}', '{}')"
                ),
                {
                    "dataset": dataset_id,
                    "name": f"lineage-guard-{task_id}",
                    "task": task_id,
                    "digest": digest,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions "
                    "(job_id, submitted_by, task_id, status, harbor_job_config) "
                    "VALUES (:job, :user, NULL, 'failed', '{}')"
                ),
                {"job": job_id, "user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO run_groups "
                    "(group_id, dataset_id, dataset_manifest_digest, submitted_by, "
                    "idempotency_key, request_digest, task_set_digest, n_attempts, "
                    "selected_task_count, total_task_count, target_count, "
                    "planned_trial_count, environment) VALUES "
                    "(:group, :dataset, :digest, :user, 'lineage-guard', :digest, "
                    ":digest, 1, 1, 1, 1, 1, 'docker')"
                ),
                {
                    "group": group_id,
                    "dataset": dataset_id,
                    "digest": digest,
                    "user": user_id,
                },
            )
            for statement in (
                "INSERT INTO run_group_tasks "
                "(group_id, ordinal, task_id, task_digest, archive_digest) "
                "VALUES (:group, 0, :task, :digest, :digest)",
                "INSERT INTO run_group_targets (group_id, ordinal, harness) "
                "VALUES (:group, 0, 'nop')",
                "INSERT INTO run_group_sample_ordinals "
                "(group_id, sample_ordinal, n_attempts) VALUES (:group, 0, 1)",
                "INSERT INTO run_group_jobs (job_id, group_id, task_id) "
                "VALUES (:job, :group, :task)",
                "INSERT INTO run_group_attempt_slots "
                "(slot_id, group_id, task_id, target_ordinal, sample_ordinal) "
                "VALUES (:slot, :group, :task, 0, 0)",
                "INSERT INTO run_group_attempt_initial_jobs "
                "(slot_id, group_id, task_id, job_id) "
                "VALUES (:slot, :group, :task, :job)",
            ):
                connection.execute(
                    sa.text(statement),
                    {
                        "slot": slot_id,
                        "job": job_id,
                        "group": group_id,
                        "task": task_id,
                        "digest": digest,
                    },
                )

        with pytest.raises(
            sa.exc.DBAPIError, match="lineage mismatch prevents upgrade"
        ):
            command.upgrade(config, "head")
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE job_submissions SET task_id=:task WHERE job_id=:job"),
                {"task": task_id, "job": job_id},
            )
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM run_groups WHERE group_id=:group"),
                {"group": group_id},
            )
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id=:job"),
                {"job": job_id},
            )
            connection.execute(
                sa.text(
                    "DELETE FROM canonical_dataset_tasks WHERE dataset_id=:dataset"
                ),
                {"dataset": dataset_id},
            )
            connection.execute(
                sa.text("UPDATE datasets SET task_count=0 WHERE dataset_id=:dataset"),
                {"dataset": dataset_id},
            )
            connection.execute(
                sa.text(
                    "DELETE FROM canonical_dataset_publications "
                    "WHERE dataset_id=:dataset"
                ),
                {"dataset": dataset_id},
            )
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id=:task"), {"task": task_id}
            )
            connection.execute(
                sa.text("DELETE FROM datasets WHERE dataset_id=:dataset"),
                {"dataset": dataset_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:user"), {"user": user_id}
            )
        engine.dispose()


def test_canonical_dataset_migration_descends_from_ratified_head() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    script = ScriptDirectory.from_config(config)
    revision = script.get_revision("116a1b2c3d4e")

    assert revision is not None
    assert revision.down_revision == "118b1c2d3e4f"
    # No head assertion here any more: M3's `116b1c2d3e4f` now descends from
    # this revision, so "M2 is the head" was true for exactly one milestone.
    # The head is asserted once, against the newest migration below.


def test_private_app_migration_descends_from_the_merged_m2_head() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    revision = scripts.get_revision("116b1c2d3e4f")

    assert revision is not None
    assert revision.down_revision == "116a1b2c3d4e"
    # This revision's *parent* is what the test is about. Asserting it is also
    # the head made the assertion expire the moment anything landed after it,
    # and the single-head invariant already has its own enforcement in
    # `test_exactly_one_alembic_head` -- restating it here only produced a
    # second place to update.
    assert len(scripts.get_heads()) == 1


def test_dataset_pipeline_migration_descends_from_private_dataset_apps() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    revision = scripts.get_revision("117a1b2c3d4e")

    assert revision is not None
    assert revision.down_revision == "125b1c2d3e4f"
    # 117's durable claim is its parentage above. Which revision is THE head
    # changes with every landed migration and is owned by
    # test_exactly_one_alembic_head; pinning the then-head here made this
    # test fail for every later migration (it broke on 126).
    assert len(scripts.get_heads()) == 1


def test_authoring_migration_header_matches_the_executable_graph() -> None:
    """108's human-readable ``Revises`` line must name Alembic's real parent."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    revision = ScriptDirectory.from_config(config).get_revision("108a1b2c3d4e")
    assert revision is not None
    match = re.search(r"^Revises:\s*(.*)$", revision.module.__doc__ or "", re.MULTILINE)
    assert match is not None, "migration 108a1b2c3d4e has no Revises header"
    documented_parent = match.group(1).strip() or None
    assert documented_parent == revision.down_revision, (
        f"migration {revision.revision} documents parent {documented_parent!r} "
        f"but down_revision is {revision.down_revision!r}"
    )


async def test_new_task_draft_identity_index_is_unique_and_partial(session) -> None:
    definition = await session.scalar(
        sa.text(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' "
            "AND tablename = 'task_drafts' "
            "AND indexname = 'uq_task_drafts_new_identity'"
        )
    )

    assert definition is not None
    assert "CREATE UNIQUE INDEX" in definition
    assert "(contributor_id, org, name)" in definition
    assert "WHERE (base_task_id IS NULL)" in definition


def test_openrouter_enum_migration_round_trip_and_lossy_downgrade_guard(
    downgrade_refusal_database: str,
) -> None:
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"openrouter-migration-{uuid4()}"
    credential_id = uuid4()
    try:
        with engine.begin() as connection:
            labels = (
                connection.execute(
                    sa.text(
                        "SELECT enumlabel FROM pg_enum JOIN pg_type "
                        "ON pg_type.oid=pg_enum.enumtypid "
                        "WHERE typname='credential_provider' ORDER BY enumsortorder"
                    )
                )
                .scalars()
                .all()
            )
            # The first four labels in order, not the whole list: this test is
            # about `openrouter` being appended after `google`, and a later
            # additive label (`antigravity`) is not a regression in it.
            assert labels[:4] == ["anthropic", "openai", "google", "openrouter"]
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO user_credentials "
                    "(credential_id,user_id,provider,kind,label,secret_ref,"
                    "fingerprint,hint) "
                    "VALUES (:id,:user,'openrouter','api_key','migration guard',"
                    "'opaque','fingerprint','sk-or...test')"
                ),
                {"id": credential_id, "user": user_id},
            )

        with pytest.raises(sa.exc.DBAPIError, match="OpenRouter credentials exist"):
            command.downgrade(config, "109a1b2c3d4e")
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM user_credentials WHERE credential_id=:id"),
                {"id": credential_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:user"), {"user": user_id}
            )
        engine.dispose()


def test_model_route_schema_precision_secrecy_and_immutability(
    downgrade_refusal_database: str,
) -> None:
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"model-route-migration-{uuid4()}"
    credential_id, job_id, route_id = uuid4(), uuid4(), uuid4()
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"),
                {"u": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO user_credentials "
                    "(credential_id,user_id,provider,kind,label,secret_ref,"
                    "fingerprint,hint) "
                    "VALUES (:c,:u,'openrouter','api_key','route','opaque','fp','hint')"
                ),
                {"c": credential_id, "u": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions "
                    "(job_id,submitted_by,status,harbor_job_config) "
                    "VALUES (:j,:u,'pending','{}'::jsonb)"
                ),
                {"j": job_id, "u": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_credentials (job_id,role,credential_id) "
                    "VALUES (:j,'agent',:c)"
                ),
                {"j": job_id, "c": credential_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_model_routes "
                    "(route_id,job_id,gateway_kind,provider,credential_id,"
                    "credential_source,endpoint,api_key_env,base_url_env,"
                    "catalog_observed_at,fresh_until,total_estimated_usd) VALUES "
                    "(:r,:j,'direct_openrouter','openrouter',:c,'byo_api_key',"
                    "'https://openrouter.example/api/v1','OPENROUTER_API_KEY',"
                    "'OPENROUTER_BASE_URL',now(),now()+interval '5 minutes',0.3)"
                ),
                {"r": route_id, "j": job_id, "c": credential_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_model_targets "
                    "(route_id,ordinal,harness_name,provider_model_id,harbor_model_name,"
                    "input_usd_per_token,output_usd_per_token,price_observed_at) "
                    "SELECT :r,0,'aider','openai/gpt-4.1',"
                    "'openrouter/openai/gpt-4.1',0.000001,0.000002,catalog_observed_at "
                    "FROM job_model_routes WHERE route_id=:r"
                ),
                {"r": route_id},
            )
            assert connection.execute(
                sa.text(
                    "SELECT numeric_precision,numeric_scale "
                    "FROM information_schema.columns "
                    "WHERE table_name='job_model_targets' "
                    "AND column_name='input_usd_per_token'"
                )
            ).one() == (30, 18)
            columns = set(
                connection.scalars(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name IN ('job_model_routes','job_model_targets')"
                    )
                )
            )
            assert not {"secret", "secret_ref", "env", "payload"} & columns

        with (
            pytest.raises(sa.exc.DBAPIError, match="immutable"),
            engine.begin() as connection,
        ):
            connection.execute(
                sa.text(
                    "UPDATE job_model_targets SET harness_name='goose' "
                    "WHERE route_id=:r"
                ),
                {"r": route_id},
            )
        with pytest.raises(sa.exc.DBAPIError, match="admitted model routes exist"):
            command.downgrade(
                _alembic_config(downgrade_refusal_database), "118a1b2c3d4e"
            )
    finally:
        command.upgrade(_alembic_config(downgrade_refusal_database), "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id=:j"), {"j": job_id}
            )
            connection.execute(
                sa.text("DELETE FROM user_credentials WHERE credential_id=:c"),
                {"c": credential_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:u"), {"u": user_id}
            )
        engine.dispose()


def test_gateway_route_schema_retains_only_opaque_lifecycle_identity(
    migrated_database: str,
) -> None:
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    user_id = f"gateway-route-migration-{uuid4()}"
    job_id = uuid4()
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"),
                {"u": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions "
                    "(job_id,submitted_by,status,harbor_job_config) "
                    "VALUES (:j,:u,'pending','{}'::jsonb)"
                ),
                {"j": job_id, "u": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_gateway_routes "
                    "(job_id,gateway_id,key_alias,model,protocol,secret_ref) "
                    "VALUES (:j,'litellm-primary','ge-job-' || :j,"
                    "'openrouter/openai/gpt-4.1','openai_compatible','file:opaque')"
                ),
                {"j": job_id},
            )
            columns = set(
                connection.scalars(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name='job_gateway_routes'"
                    )
                )
            )
            assert {
                "gateway_id",
                "key_alias",
                "protocol",
                "token_id",
                "secret_ref",
                "released_at",
            } <= columns
            assert not {"secret", "key", "runtime_env", "payload"} & columns
            assert "max_budget_usd" not in columns

        with (
            pytest.raises(sa.exc.DBAPIError, match="secret_ref_bounded"),
            engine.begin() as connection,
        ):
            connection.execute(
                sa.text("UPDATE job_gateway_routes SET secret_ref='' WHERE job_id=:j"),
                {"j": job_id},
            )

        with (
            pytest.raises(sa.exc.DBAPIError, match="protocol_supported"),
            engine.begin() as connection,
        ):
            connection.execute(
                sa.text(
                    "UPDATE job_gateway_routes SET protocol='unproven' WHERE job_id=:j"
                ),
                {"j": job_id},
            )

        with (
            pytest.raises(sa.exc.DBAPIError),
            engine.begin() as connection,
        ):
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id=:j"), {"j": job_id}
            )
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_gateway_routes WHERE job_id=:j"), {"j": job_id}
            )
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id=:j"), {"j": job_id}
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:u"), {"u": user_id}
            )
        engine.dispose()


_SPEND_LIMIT_COLUMNS = {
    ("users", "max_spend_per_run_usd"),
    ("run_groups", "max_spend_per_run_usd"),
    ("job_gateway_routes", "max_budget_usd"),
}


def _spend_limit_columns(connection: sa.Connection) -> set[tuple[str, str, str]]:
    """Each spend-limit column still present, with its nullability."""
    rows = connection.execute(
        sa.text(
            "SELECT table_name, column_name, is_nullable "
            "FROM information_schema.columns WHERE table_schema = current_schema() "
            "AND column_name IN ('max_spend_per_run_usd', 'max_budget_usd')"
        )
    )
    return {
        (table, column, nullable)
        for table, column, nullable in rows
        if (table, column) in _SPEND_LIMIT_COLUMNS
    }


def test_spend_limit_columns_are_dropped_and_a_downgrade_restores_them_empty(
    downgrade_refusal_database: str,
) -> None:
    """At head the three spend-limit columns are gone. A downgrade re-adds them
    nullable and empty, with their finite-positive checks."""
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    try:
        with engine.connect() as connection:
            assert _spend_limit_columns(connection) == set()

        command.downgrade(config, "c3a71f9d2e58")

        with engine.connect() as connection:
            assert _spend_limit_columns(connection) == {
                (table, column, "YES") for table, column in _SPEND_LIMIT_COLUMNS
            }
            checks = set(
                connection.scalars(
                    sa.text(
                        "SELECT conname FROM pg_constraint WHERE conname IN "
                        "('ck_run_groups_max_spend_per_run_finite_positive', "
                        "'ck_job_gateway_routes_max_budget_finite_positive')"
                    )
                )
            )
            assert len(checks) == 2
    finally:
        command.upgrade(config, "head")
        engine.dispose()


def test_anthropic_gateway_protocol_downgrade_refuses_and_preserves_route(
    downgrade_refusal_database: str,
) -> None:
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"anthropic-route-downgrade-{uuid4()}"
    job_id = uuid4()

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"),
                {"u": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions "
                    "(job_id,submitted_by,status,harbor_job_config) "
                    "VALUES (:j,:u,'pending','{}'::jsonb)"
                ),
                {"j": job_id, "u": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_gateway_routes "
                    "(job_id,gateway_id,key_alias,model,protocol,secret_ref) "
                    "VALUES (:j,'litellm-primary','ge-job-' || :j,"
                    "'anthropic/claude-sonnet-4-6','anthropic_compatible',"
                    "'file:opaque')"
                ),
                {"j": job_id},
            )

        # Below the spend-limit drop the budget column returns empty. 461's downgrade
        # refuses a route with no budget, so set one first.
        command.downgrade(config, "c3a71f9d2e58")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "UPDATE job_gateway_routes SET max_budget_usd=1.0 WHERE job_id=:j"
                ),
                {"j": job_id},
            )
        with pytest.raises(
            sa.exc.DBAPIError,
            match="cannot downgrade: Anthropic-compatible gateway routes exist",
        ):
            command.downgrade(config, "154f2a3b4c5e")

        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text(
                        "SELECT protocol FROM job_gateway_routes WHERE job_id = :job_id"
                    ),
                    {"job_id": job_id},
                )
                == "anthropic_compatible"
            )
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
                == "c3a71f9d2e58"
            )
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_gateway_routes WHERE job_id=:j"), {"j": job_id}
            )
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id=:j"), {"j": job_id}
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:u"), {"u": user_id}
            )
        engine.dispose()


def test_aws_fanout_downgrade_refuses_to_collapse_physical_jobs(
    downgrade_refusal_database: str,
) -> None:
    """Codex PR 248: run_group_jobs with two physical jobs for one task cannot
    satisfy the old (group_id, task_id) unique; the downgrade must say so."""
    config = _alembic_config(downgrade_refusal_database)
    sync_url = downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    seed = uuid4()
    group_id, dataset_id, task_id = uuid4(), uuid4(), uuid4()
    job_ids = [uuid4(), uuid4()]
    user_id = f"fanout-migration-{seed}"
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) "
                    "VALUES (:user_id, 'contributor'::role)"
                ),
                {"user_id": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO datasets "
                    "(dataset_id, name, org, version, content_hash, task_count, "
                    "harbor_payload) VALUES "
                    "(:dataset_id, :name, 'migration', '1', :content_hash, 0, '{}')"
                ),
                {
                    "dataset_id": dataset_id,
                    "name": f"migration/fanout-{seed}",
                    "content_hash": f"migration-{seed}",
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO canonical_dataset_publications "
                    "(dataset_id, name, version, source_revision_kind, "
                    "source_revision_value, manifest_digest, manifest_format, "
                    "converter_name, converter_version, converter_mapping_digest, "
                    "harbor_version, source_upstream, license_expression, notices, "
                    "created_by) VALUES "
                    "(:dataset_id, :name, '1', 'opaque', 'migration', :manifest, "
                    "'ge.harbor-dataset-manifest/v1', 'migration', '1', :mapping, "
                    "'test', :upstream, 'UNKNOWN', '{}', :user_id)"
                ),
                {
                    "dataset_id": dataset_id,
                    "name": f"migration/fanout-{seed}",
                    "manifest": "sha256:" + "a" * 64,
                    "mapping": "sha256:" + "b" * 64,
                    "upstream": f"urn:migration:{seed}",
                    "user_id": user_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO run_groups "
                    "(group_id, dataset_id, dataset_manifest_digest, submitted_by, "
                    "idempotency_key, request_digest, task_set_digest, n_attempts, "
                    "selected_task_count, total_task_count, target_count, "
                    "retry_max_retries, retry_spend_ceiling_usd, "
                    "planned_trial_count, environment) VALUES "
                    "(:group_id, :dataset_id, :manifest, :user_id, :group_key, "
                    ":request_digest, :task_set_digest, 2, 1, 1, 1, 0, 0, 2, "
                    "'awsbatch')"
                ),
                {
                    "group_id": group_id,
                    "dataset_id": dataset_id,
                    "manifest": "sha256:" + "a" * 64,
                    "user_id": user_id,
                    "group_key": f"group-{seed}",
                    "request_digest": "sha256:" + "c" * 64,
                    "task_set_digest": "sha256:" + "d" * 64,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO tasks (task_id, org, name, version, digest, state, "
                    "contributor_id, title) VALUES (:task_id, 'migration', :name, "
                    "1, :digest, 'accepted'::review_state, :user_id, 'fan-out')"
                ),
                {
                    "task_id": task_id,
                    "name": f"fanout-{seed}",
                    "digest": "sha256:" + "e" * 64,
                    "user_id": user_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO run_group_tasks (group_id, ordinal, task_id, "
                    "task_digest, archive_digest) VALUES "
                    "(:group_id, 0, :task_id, :digest, :digest)"
                ),
                {
                    "group_id": group_id,
                    "task_id": task_id,
                    "digest": "sha256:" + "e" * 64,
                },
            )
            for job_id in job_ids:
                connection.execute(
                    sa.text(
                        "INSERT INTO job_submissions (job_id, status, "
                        "harbor_job_config, environment) VALUES "
                        "(:job_id, 'pending'::run_status, '{}', 'docker')"
                    ),
                    {"job_id": job_id},
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO run_group_jobs (job_id, group_id, task_id) "
                        "VALUES (:job_id, :group_id, :task_id)"
                    ),
                    {"job_id": job_id, "group_id": group_id, "task_id": task_id},
                )
        with pytest.raises(Exception, match="physical jobs"):
            command.downgrade(config, "a5b4c3d2e101")
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM run_groups WHERE group_id = :group_id"),
                {"group_id": group_id},
            )
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = ANY(:ids)"),
                {"ids": job_ids},
            )
            connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = :task_id"),
                {"task_id": task_id},
            )
            connection.execute(
                sa.text(
                    "DELETE FROM canonical_dataset_publications "
                    "WHERE dataset_id = :dataset_id"
                ),
                {"dataset_id": dataset_id},
            )
            connection.execute(
                sa.text("DELETE FROM datasets WHERE dataset_id = :dataset_id"),
                {"dataset_id": dataset_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user_id"),
                {"user_id": user_id},
            )


def test_migration_resolves_existing_fallback_duplicates_before_the_new_index(
    migrated_database: str,
) -> None:
    """A database that already exercised the AWS region-fallback retry holds
    two `aws_allocation_slots` rows for one (job_id, phase) pair before this
    migration ships (PR 248 review). The upgrade must backfill which one is
    current rather than fail mid-ALTER on the new partial unique index."""
    config = _alembic_config(migrated_database)
    sync_url = migrated_database.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    job_id, old_allocation, new_allocation = uuid4(), uuid4(), uuid4()

    try:
        command.downgrade(config, "a5b4c3d2e105")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions (job_id, status, harbor_job_config) "
                    "VALUES (:job_id, 'pending', '{}'::jsonb)"
                ),
                {"job_id": job_id},
            )
            for allocation_id, offset_secs in (
                (old_allocation, 0),
                (new_allocation, 60),
            ):
                connection.execute(
                    sa.text(
                        "INSERT INTO aws_allocations (allocation_id, "
                        "standalone_job_id, phase, region, state, deadline, "
                        "vcpus, memory_mib, disk_gib, created_at) VALUES "
                        "(:id, :job_id, 'agent', 'us-east-2', 'partial', "
                        "now(), 4, 8192, 100, now() + make_interval(secs => "
                        ":offset_secs))"
                    ),
                    {"id": allocation_id, "job_id": job_id, "offset_secs": offset_secs},
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO aws_allocation_slots "
                        "(job_id, phase, allocation_id, ordinal) "
                        "VALUES (:job_id, 'agent', :id, 0)"
                    ),
                    {"job_id": job_id, "id": allocation_id},
                )

        # The index revision itself; head drops these tables (AWS Batch retired).
        command.upgrade(config, "a5b4c3d2e106")

        with engine.connect() as connection:
            active = (
                connection.execute(
                    sa.text(
                        "SELECT allocation_id FROM aws_allocation_slots "
                        "WHERE job_id = :job_id AND active"
                    ),
                    {"job_id": job_id},
                )
                .scalars()
                .all()
            )
            all_rows = (
                connection.execute(
                    sa.text(
                        "SELECT allocation_id FROM aws_allocation_slots "
                        "WHERE job_id = :job_id"
                    ),
                    {"job_id": job_id},
                )
                .scalars()
                .all()
            )
        assert active == [new_allocation]
        assert set(all_rows) == {old_allocation, new_allocation}
    finally:
        command.upgrade(config, "a5b4c3d2e106")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM aws_allocation_slots WHERE job_id = :job_id"),
                {"job_id": job_id},
            )
            connection.execute(
                sa.text("DELETE FROM aws_allocations WHERE allocation_id = ANY(:ids)"),
                {"ids": [old_allocation, new_allocation]},
            )
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = :job_id"),
                {"job_id": job_id},
            )
        command.upgrade(config, "head")
        engine.dispose()


def test_harness_version_checks_are_named_and_added_without_a_blocking_scan(
    migrated_database: str,
) -> None:
    """Code review, PR 499: the new checks follow the ck_ naming convention and are
    added NOT VALID then validated, so `trials` is never locked for a full scan."""
    import io

    names = (
        "ck_run_group_targets_harness_version_bounded",
        "ck_trials_reported_agent_version_bounded",
        "ck_trials_agent_version_check",
    )
    buffer = io.StringIO()
    config = _alembic_config(migrated_database)
    config.output_buffer = buffer
    command.upgrade(config, "63a252230ed3:465a1b2c3d4e", sql=True)
    sql = buffer.getvalue()
    lines = sql.splitlines()
    for name in names:
        added = next(i for i, line in enumerate(lines) if f"CONSTRAINT {name} " in line)
        assert "NOT VALID" in lines[added]
        validated_at = next(
            i for i, line in enumerate(lines) if f"VALIDATE CONSTRAINT {name}" in line
        )
        # Code review 08ce6138a: the add's exclusive lock must be committed away first.
        assert any(line.strip() == "COMMIT;" for line in lines[added:validated_at]), (
            name
        )

    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    with engine.connect() as connection:
        validated = dict(
            connection.execute(
                sa.text(
                    "SELECT conname, convalidated FROM pg_constraint "
                    "WHERE conname = ANY(:names)"
                ),
                {"names": list(names)},
            ).all()
        )
    engine.dispose()
    assert validated == dict.fromkeys(names, True)


def test_temporal_job_execution_migration_backfills_from_row_shape(
    migrated_database: str,
) -> None:
    """Row shapes are the writers': `ingest._ensure_submission` (never leased),
    `store.claim` (leased reservation), and `submit_task_job`'s 422/427 holds."""
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    corpus, reserved, held, preflight = (uuid4() for _ in range(4))
    insert = sa.text(
        "INSERT INTO job_submissions (job_id, kind, status, environment, "
        "harbor_job_config, attempts, lease_token, lease_expires_at, "
        "pending_image_publish_workflow_id, pending_image_publish_run_id, "
        "pending_image_publish_dataset, sandbox_preflight_pending_at) VALUES "
        "(:job_id, 'harbor_run', CAST(:status AS run_status), :environment, "
        "'{}', :attempts, :lease, :lease_at, :publish, :publish_run, "
        ":publish_dataset, :preflight_at)"
    )
    now = datetime.now(UTC)
    base = {
        "environment": "docker",
        "attempts": 0,
        "lease": None,
        "lease_at": None,
        "publish": None,
        "publish_run": None,
        "publish_dataset": None,
        "preflight_at": None,
    }
    try:
        command.downgrade(config, "466a1b2c3d4e")
        with engine.begin() as connection:
            connection.execute(insert, {**base, "job_id": corpus, "status": "running"})
            connection.execute(
                insert,
                {
                    **base,
                    "job_id": reserved,
                    "status": "running",
                    "environment": "gcpbatch",
                    "attempts": 1,
                    "lease": uuid4(),
                    "lease_at": now,
                },
            )
            connection.execute(
                insert,
                {
                    **base,
                    "job_id": held,
                    "status": "pending",
                    "publish": "dataset-images/plain/or-clarify",
                    "publish_run": "run-1",
                    "publish_dataset": "plain/or-clarify",
                },
            )
            connection.execute(
                insert,
                {**base, "job_id": preflight, "status": "pending", "preflight_at": now},
            )
        command.upgrade(config, "head")

        with engine.connect() as connection:
            rows = {
                row.job_id: row
                for row in connection.execute(
                    sa.text(
                        "SELECT job_id, orchestration, workflow_run_id, wait_reason "
                        "FROM job_submissions WHERE job_id IN "
                        "(:a, :b, :c, :d)"
                    ),
                    {"a": corpus, "b": reserved, "c": held, "d": preflight},
                )
            }
        assert rows[corpus].orchestration == "external"
        assert rows[reserved].orchestration == "temporal"
        assert all(row.workflow_run_id is None for row in rows.values())
        assert rows[held].wait_reason == "image_publish"
        assert rows[preflight].wait_reason == "sandbox_preflight"

        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(
                sa.text(
                    "UPDATE job_submissions SET wait_reason = 'someday' "
                    "WHERE job_id = :job_id"
                ),
                {"job_id": held},
            )
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id IN (:a, :b, :c, :d)"),
                {"a": corpus, "b": reserved, "c": held, "d": preflight},
            )
        engine.dispose()


def test_temporal_job_execution_downgrade_restores_the_image_publish_hold(
    database_url: str,
) -> None:
    """The old worker gates a held job only on `pending_image_publish_workflow_id`;
    `submit_task_job` wrote `images_workflow_id(org)` of the task or the draft."""
    task_id, held, draft_held = uuid4(), uuid4(), uuid4()
    draft_id, revision_id = uuid4(), uuid4()
    harbor_digest = "sha256:" + "c" * 64
    submitted_at = datetime(2026, 9, 25, 12, 0, tzinfo=UTC)
    job = sa.text(
        "INSERT INTO job_submissions (job_id, kind, status, environment, "
        "harbor_job_config, task_id, submitted_at, wait_reason) VALUES "
        "(:job_id, 'harbor_run', 'pending'::run_status, 'gcpbatch', '{}', "
        ":task_id, :submitted_at, 'image_publish')"
    )
    with temporary_migrated_database(database_url, purpose="hold-downgrade") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) VALUES "
                        "('hold-migration', 'admin'::role)"
                    )
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO tasks "
                        "(task_id, org, name, version, digest, state, provenance, "
                        "contributor_id, title) VALUES "
                        "(:task_id, 'or-clarify', 'held', 1, :digest, "
                        "'draft'::review_state, "
                        "'benchmark_reference'::task_provenance, "
                        "'hold-migration', 'Hold migration')"
                    ),
                    {"task_id": task_id, "digest": "sha256:" + "b" * 64},
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO task_drafts "
                        "(draft_id, contributor_id, org, name, current_revision_id) "
                        "VALUES (:draft_id, 'hold-migration', 'authoring', 'held', "
                        ":rev)"
                    ),
                    {"draft_id": draft_id, "rev": revision_id},
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO draft_revisions (revision_id, draft_id, sequence, "
                        "manifest_digest, harbor_digest, created_by) VALUES "
                        "(:rev, :draft_id, 1, :digest, :digest, 'hold-migration')"
                    ),
                    {"rev": revision_id, "draft_id": draft_id, "digest": harbor_digest},
                )
                for job_id, owner in ((held, task_id), (draft_held, None)):
                    connection.execute(
                        job,
                        {
                            "job_id": job_id,
                            "task_id": owner,
                            "submitted_at": submitted_at,
                        },
                    )
                connection.execute(
                    sa.text(
                        "INSERT INTO draft_revision_runs (job_id, revision_id, digest) "
                        "VALUES (:job_id, :rev, :digest)"
                    ),
                    {"job_id": draft_held, "rev": revision_id, "digest": harbor_digest},
                )
            command.downgrade(config, "466a1b2c3d4e")

            with engine.connect() as connection:
                rows = {
                    row.job_id: row
                    for row in connection.execute(
                        sa.text(
                            "SELECT job_id, "
                            "pending_image_publish_workflow_id AS workflow_id, "
                            "pending_image_publish_run_id AS run_id, "
                            "pending_image_publish_dataset AS dataset, "
                            "pending_image_publish_deadline_at AS deadline_at "
                            "FROM job_submissions WHERE job_id IN (:a, :b)"
                        ),
                        {"a": held, "b": draft_held},
                    )
                }
            for job_id, org in ((held, "or-clarify"), (draft_held, "authoring")):
                assert rows[job_id].workflow_id == f"dataset-images/plain/{org}"
                assert rows[job_id].run_id is None
                assert rows[job_id].dataset == org
                assert rows[job_id].deadline_at == submitted_at + timedelta(minutes=45)
        finally:
            engine.dispose()


def test_temporal_job_execution_downgrade_refuses_a_hold_it_cannot_rebuild(
    downgrade_refusal_database: str,
) -> None:
    """A held row with neither task nor draft run would come back unheld."""
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    orphan = uuid4()
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions (job_id, kind, status, environment, "
                    "harbor_job_config, wait_reason) VALUES (:job_id, 'harbor_run', "
                    "'pending'::run_status, 'gcpbatch', '{}', 'image_publish')"
                ),
                {"job_id": orphan},
            )
        with pytest.raises(RuntimeError, match="image publish"):
            command.downgrade(config, "466a1b2c3d4e")
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = :job_id"),
                {"job_id": orphan},
            )
        engine.dispose()


def test_temporal_job_execution_downgrade_returns_admitted_reservations_to_leases(
    migrated_database: str,
) -> None:
    """Main's worker reclaims a RUNNING row with no handle only through an expired
    lease; an `external` corpus row (never launched) must stay untouched."""
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    admitted, corpus = uuid4(), uuid4()
    insert = sa.text(
        "INSERT INTO job_submissions (job_id, kind, status, environment, "
        "harbor_job_config, attempts, orchestration, workflow_run_id) VALUES "
        "(:job_id, 'harbor_run', 'running'::run_status, 'gcpbatch', '{}', "
        ":attempts, :orchestration, :owner)"
    )
    try:
        with engine.begin() as connection:
            connection.execute(
                insert,
                {
                    "job_id": admitted,
                    "attempts": 1,
                    "orchestration": "temporal",
                    "owner": "run-1",
                },
            )
            connection.execute(
                insert,
                {
                    "job_id": corpus,
                    "attempts": 0,
                    "orchestration": "external",
                    "owner": None,
                },
            )
        command.downgrade(config, "466a1b2c3d4e")

        with engine.connect() as connection:
            leases = {
                row.job_id: row
                for row in connection.execute(
                    sa.text(
                        "SELECT job_id, lease_token, lease_expires_at "
                        "FROM job_submissions WHERE job_id IN (:a, :b)"
                    ),
                    {"a": admitted, "b": corpus},
                )
            }
        assert leases[admitted].lease_token is not None
        assert leases[admitted].lease_expires_at is not None
        assert leases[corpus].lease_token is None
        assert leases[corpus].lease_expires_at is None
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id IN (:a, :b)"),
                {"a": admitted, "b": corpus},
            )
        engine.dispose()


def test_job_deployment_migration_tags_existing_rows_and_downgrades(
    migrated_database: str,
) -> None:
    """Every row before the column came from the laptop stack (`local`), so
    its dispatcher keeps its in-flight jobs until the cutover retags them."""
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    job_id = uuid4()
    try:
        command.downgrade(config, "470a1b2c3d4e")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions (job_id, kind, status, environment, "
                    "harbor_job_config) VALUES (:job_id, 'harbor_run', "
                    "CAST('pending' AS run_status), 'docker', '{}')"
                ),
                {"job_id": job_id},
            )
        command.upgrade(config, "head")
        with engine.connect() as connection:
            deployment = connection.scalar(
                sa.text("SELECT deployment FROM job_submissions WHERE job_id = :j"),
                {"j": job_id},
            )
            index = connection.scalar(
                sa.text(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE indexname = 'ix_job_submissions_needs_workflow'"
                )
            )
        assert deployment == "local"
        assert "(deployment, submitted_at)" in index

        command.downgrade(config, "470a1b2c3d4e")
        with engine.connect() as connection:
            columns = {
                row[0]
                for row in connection.execute(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'job_submissions'"
                    )
                )
            }
        assert "deployment" not in columns
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = :j"),
                {"j": job_id},
            )
        engine.dispose()


def test_benchmark_import_acceptance_migration_round_trip(
    migrated_database: str,
) -> None:
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    marker = uuid4().hex
    user_id = f"acceptance-migration-{marker}"
    rows = {
        "imported": ("benchmark_reference", "draft", None),
        "contributed": ("contributed", "draft", None),
        "fork": ("benchmark_reference", "draft", "sha256:" + "f" * 64),
        "reviewed": ("benchmark_reference", "accepted", None),
    }
    ids = {kind: uuid4() for kind in rows}

    def states() -> dict[str, str]:
        with engine.connect() as connection:
            found = dict(
                connection.execute(
                    sa.text(
                        "SELECT task_id, state::text FROM tasks "
                        "WHERE task_id = ANY(:ids)"
                    ),
                    {"ids": list(ids.values())},
                ).all()
            )
        return {kind: found[task_id] for kind, task_id in ids.items()}

    try:
        command.downgrade(config, "183b1c2d3e4f")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) "
                    "VALUES (:user_id, 'contributor'::role)"
                ),
                {"user_id": user_id},
            )
            for index, (kind, (provenance, state, fork)) in enumerate(rows.items()):
                connection.execute(
                    sa.text(
                        "INSERT INTO tasks (task_id, org, name, version, digest, "
                        "state, provenance, forked_from_digest, contributor_id, "
                        "title) VALUES (:task_id, 'acceptance-migration', :name, 1, "
                        ":digest, CAST(:state AS review_state), "
                        "CAST(:provenance AS task_provenance), :fork, :user_id, "
                        "'Acceptance migration')"
                    ),
                    {
                        "task_id": ids[kind],
                        "name": f"{kind}-{marker}",
                        "digest": f"sha256:{marker}{index:032d}",
                        "state": state,
                        "provenance": provenance,
                        "fork": fork,
                        "user_id": user_id,
                    },
                )
            connection.execute(
                sa.text(
                    "INSERT INTO submissions "
                    "(task_id, contributor_id, target, state) VALUES "
                    "(:task_id, :user_id, 'review_only', 'accepted'::review_state)"
                ),
                {"task_id": ids["reviewed"], "user_id": user_id},
            )

        command.upgrade(config, "head")
        assert states() == {
            "imported": "accepted",
            "contributed": "draft",
            "fork": "draft",
            "reviewed": "accepted",
        }

        command.downgrade(config, "183b1c2d3e4f")
        assert states() == {
            "imported": "draft",
            "contributed": "draft",
            "fork": "draft",
            "reviewed": "accepted",
        }
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM submissions WHERE task_id = :task_id"),
                {"task_id": ids["reviewed"]},
            )
            connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = ANY(:ids)"),
                {"ids": list(ids.values())},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user_id"),
                {"user_id": user_id},
            )
        engine.dispose()


@pytest.fixture
def downgrade_refusal_database(database_url: str) -> Iterator[str]:
    """A refused downgrade can commit earlier DDL, so it owns a disposable schema."""
    with temporary_migrated_database(database_url, purpose="downgrade-refusal") as url:
        yield url


def test_draft_source_downgrade_refuses_once_a_saved_version_was_repointed(
    downgrade_refusal_database: str,
) -> None:
    """A version saved from a draft whose manifest a fork update moved cannot meet the
    restored FK on the manifest, so the downgrade refuses and keeps the row."""
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"draft-source-downgrade-{uuid4()}"
    draft_id, revision_id, task_id = uuid4(), uuid4(), uuid4()
    digest, saved, repointed = ("sha256:" + uuid4().hex * 2 for _ in range(3))
    name = f"repointed-{task_id.hex}"
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO task_drafts "
                    "(draft_id, contributor_id, org, name, current_revision_id) "
                    "VALUES (:draft, :user, 'migration', :name, :revision)"
                ),
                {
                    "draft": draft_id,
                    "user": user_id,
                    "name": name,
                    "revision": revision_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO draft_revisions "
                    "(revision_id, draft_id, sequence, manifest_digest, harbor_digest, "
                    "created_by) "
                    "VALUES (:revision, :draft, 1, :manifest, :digest, :user)"
                ),
                {
                    "revision": revision_id,
                    "draft": draft_id,
                    "manifest": saved,
                    "digest": digest,
                    "user": user_id,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO tasks "
                    "(task_id, org, name, version, digest, archive_digest, "
                    "source_draft_revision_id, state, contributor_id, title, domain) "
                    "VALUES (:task, 'migration', :name, 1, :digest, :manifest, "
                    ":revision, 'accepted', :user, 'repointed', 'test')"
                ),
                {
                    "task": task_id,
                    "digest": digest,
                    "manifest": repointed,
                    "name": name,
                    "revision": revision_id,
                    "user": user_id,
                },
            )

        with pytest.raises(
            sa.exc.DBAPIError, match="a draft-saved version was re-pointed"
        ):
            command.downgrade(config, "c8e4a1d7b2f6")

        with engine.connect() as connection:
            kept = connection.scalar(
                sa.text("SELECT archive_digest FROM tasks WHERE task_id = :task"),
                {"task": task_id},
            )
        assert kept == repointed
    finally:
        command.upgrade(config, "head")


def test_draft_source_fk_swap_resumes_after_a_failed_validate(
    downgrade_refusal_database: str,
) -> None:
    """The upgrade commits its FK swap before VALIDATE, so a rerun after a failed scan
    finds the swap made, skips it and validates."""
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    exact = "fk_tasks_source_draft_revision_exact"
    content = "fk_tasks_source_draft_revision_digest"
    try:
        command.downgrade(config, "c8e4a1d7b2f6")
        # What the autocommitted swap leaves when its VALIDATE then fails.
        with engine.begin() as connection:
            connection.execute(sa.text(f"ALTER TABLE tasks DROP CONSTRAINT {exact}"))
            connection.execute(
                sa.text(
                    f"ALTER TABLE tasks ADD CONSTRAINT {content} FOREIGN KEY "
                    "(source_draft_revision_id, digest) REFERENCES draft_revisions "
                    "(revision_id, harbor_digest) ON DELETE RESTRICT NOT VALID"
                )
            )

        command.upgrade(config, "head")

        with engine.connect() as connection:
            found = {
                row.conname: row.convalidated
                for row in connection.execute(
                    sa.text(
                        "SELECT conname, convalidated FROM pg_constraint "
                        "WHERE conrelid = 'tasks'::regclass AND conname = ANY(:names)"
                    ),
                    {"names": [exact, content]},
                )
            }
        assert found == {content: True}
    finally:
        command.upgrade(config, "head")


def test_custom_benchmark_downgrade_refuses_while_benchmarks_exist(
    downgrade_refusal_database: str,
) -> None:
    """Code review, PR 575: with no run group over one, the downgrade dropped the
    tables and every user's benchmarks with them; it refuses while any exist."""
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"custom-benchmark-migration-{uuid4()}"
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO custom_benchmarks (benchmark_id, owner_id, name, "
                    "domain_keys, capability_keys, taxonomy_version) VALUES "
                    "(:id, :user, 'kept', '{software_computing}', "
                    "'{coding_software_maintenance}', 'v1')"
                ),
                {"id": uuid4(), "user": user_id},
            )

        with pytest.raises(sa.exc.DBAPIError, match="custom benchmarks exist"):
            command.downgrade(config, "20a1b2c3d4e5")
        with engine.begin() as connection:
            kept = connection.scalar(
                sa.text("SELECT count(*) FROM custom_benchmarks WHERE owner_id=:user"),
                {"user": user_id},
            )
        assert kept == 1
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM custom_benchmarks WHERE owner_id=:user"),
                {"user": user_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:user"), {"user": user_id}
            )
        engine.dispose()


def test_custom_benchmark_downgrade_refuses_while_groups_launch_over_one(
    downgrade_refusal_database: str,
) -> None:
    """The downgrade refuses while any run group names a custom benchmark."""
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"custom-benchmark-migration-{uuid4()}"
    benchmark_id = uuid4()
    digest = "sha256:" + "e" * 64
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')"
                ),
                {"user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO custom_benchmarks (benchmark_id, owner_id, name, "
                    "domain_keys, capability_keys, taxonomy_version) VALUES "
                    "(:id, :user, 'mine', '{software_computing}', "
                    "'{coding_software_maintenance}', 'v1')"
                ),
                {"id": benchmark_id, "user": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO run_groups (custom_benchmark_id, "
                    "dataset_manifest_digest, submitted_by, idempotency_key, "
                    "request_digest, task_set_digest, n_attempts, "
                    "selected_task_count, target_count, retry_max_retries, "
                    "retry_spend_ceiling_usd, planned_trial_count, environment) "
                    "VALUES (:id, :d, :user, 'k', :d, :d, 1, 1, 1, 0, 0, 1, 'docker')"
                ),
                {"id": benchmark_id, "d": digest, "user": user_id},
            )

        with pytest.raises(sa.exc.DBAPIError, match="custom benchmarks exist"):
            command.downgrade(config, "20a1b2c3d4e5")
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM run_groups WHERE submitted_by=:user"),
                {"user": user_id},
            )
            connection.execute(
                sa.text("DELETE FROM custom_benchmarks WHERE owner_id=:user"),
                {"user": user_id},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id=:user"), {"user": user_id}
            )
        engine.dispose()


def test_one_task_source_is_added_without_a_blocking_scan(
    migrated_database: str,
) -> None:
    """Code review, PR 575: `run_groups` already holds rows, so the one-source
    check is added NOT VALID, committed, then validated."""
    import io

    name = "ck_run_groups_one_task_source"
    buffer = io.StringIO()
    config = _alembic_config(migrated_database)
    config.output_buffer = buffer
    command.upgrade(config, "30b1c2d3e4f5:1d9e2f3a4b5c", sql=True)
    lines = buffer.getvalue().splitlines()
    added = next(i for i, line in enumerate(lines) if f"CONSTRAINT {name} " in line)
    assert "NOT VALID" in lines[added]
    validated_at = next(
        i for i, line in enumerate(lines) if f"VALIDATE CONSTRAINT {name}" in line
    )
    assert any(line.strip() == "COMMIT;" for line in lines[added:validated_at])

    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    with engine.connect() as connection:
        validated = connection.scalar(
            sa.text("SELECT convalidated FROM pg_constraint WHERE conname = :name"),
            {"name": name},
        )
    engine.dispose()
    assert validated is True


def test_retire_aws_batch_drops_its_objects_and_downgrade_restores_them(
    migrated_database: str,
) -> None:
    """The AWS lane's journal tables, admission deadline, `parallelism` and resource
    check are gone at head; one downgrade step puts each back with its constraints."""
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    tables = ("aws_allocations", "aws_allocation_slots", "aws_allocation_instances")

    def shape() -> tuple[set[str], set[str], set[str]]:
        inspector = sa.inspect(engine)
        present = set(inspector.get_table_names()) & set(tables)
        columns = {column["name"] for column in inspector.get_columns("run_groups")} & {
            "parallelism",
            "aws_admission_deadline",
        }
        checks = {
            check["name"]
            for check in inspector.get_check_constraints("job_submissions")
            if check["name"]
        } | {
            check["name"]
            for check in inspector.get_check_constraints("run_groups")
            if check["name"]
        }
        return (
            present,
            columns,
            {name for name in checks if "aws" in name or "parallelism" in name},
        )

    try:
        assert shape() == (set(), set(), set())
        command.downgrade(config, "2a7c4e1f9b3d")
        present, columns, checks = shape()
        assert present == set(tables)
        assert columns == {"parallelism", "aws_admission_deadline"}
        assert checks == {
            "ck_job_submissions_aws_resources_complete",
            "ck_run_groups_parallelism_positive",
        }
    finally:
        command.upgrade(config, "head")
        engine.dispose()
    assert shape() == (set(), set(), set())


@pytest.mark.parametrize("live", ["job", "allocation"])
def test_retire_aws_batch_refuses_while_an_awsbatch_job_or_host_is_live(
    migrated_database: str, live: str
) -> None:
    """Review finding: an unfinished awsbatch job or unreleased host would strand
    once the lane's tables go, so the upgrade names it and stops instead."""
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    job_id, allocation_id = uuid4(), uuid4()
    environment, state = (
        ("awsbatch", "released") if live == "job" else ("gcpbatch", "acquired")
    )
    try:
        command.downgrade(config, "2a7c4e1f9b3d")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions "
                    "(job_id, status, harbor_job_config, environment, "
                    "sandbox_vcpus, sandbox_memory_mib, sandbox_disk_gib) "
                    "VALUES (:job_id, 'running', '{}'::jsonb, :environment, "
                    "4, 8192, 100)"
                ),
                {"job_id": job_id, "environment": environment},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO aws_allocations (allocation_id, standalone_job_id, "
                    "phase, region, state, deadline, vcpus, memory_mib, disk_gib) "
                    "VALUES (:id, :job_id, 'agent', 'us-east-2', :state, now(), "
                    "4, 8192, 100)"
                ),
                {"id": allocation_id, "job_id": job_id, "state": state},
            )

        with pytest.raises(RuntimeError, match="awsbatch"):
            command.upgrade(config, "head")
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM aws_allocations WHERE allocation_id = :id"),
                {"id": allocation_id},
            )
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = :job_id"),
                {"job_id": job_id},
            )
        command.upgrade(config, "head")
        engine.dispose()


def test_runner_preparation_checks_validate_after_releasing_exclusive_lock(
    database_url: str,
) -> None:
    """The upgrade validates after writers can resume; the downgrade stays atomic."""
    name = "ck_job_submissions_wait_reason_known"
    with temporary_migrated_database(
        database_url, purpose="runner-preparation-lock"
    ) as url:
        config = _alembic_config(url)
        command.downgrade(config, "3b8d5f2a0c6e")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        job_id = uuid4()
        added: list[str] = []
        validated: list[bool] = []

        def observe_validation(
            connection, cursor, statement, parameters, context, many
        ):
            """Inspect the migration's locks and attempt a concurrent job write."""
            if f"ADD CONSTRAINT {name} CHECK" in statement:
                added.append(statement)
            if f"VALIDATE CONSTRAINT {name}" not in statement:
                return
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = pg_backend_pid() "
                "AND relation = 'job_submissions'::regclass "
                "AND mode = 'AccessExclusiveLock' AND granted)"
            )
            assert cursor.fetchone() == (False,)
            with engine.begin() as writer:
                writer.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
                writer.execute(
                    sa.text(
                        "UPDATE job_submissions SET status = 'pending' "
                        "WHERE job_id = :id"
                    ),
                    {"id": job_id},
                )
            validated.append(True)

        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "INSERT INTO job_submissions "
                        "(job_id, kind, status, environment, harbor_job_config) "
                        "VALUES (:id, 'harbor_run', 'pending', "
                        "'gcpbatch', '{}')"
                    ),
                    {"id": job_id},
                )
            sa.event.listen(
                sa.engine.Engine, "before_cursor_execute", observe_validation
            )
            for operation, revision in (
                (command.upgrade, "c81a9e20f601"),
                (command.downgrade, "3b8d5f2a0c6e"),
            ):
                operation(config, revision)
                with engine.connect() as connection:
                    assert (
                        connection.scalar(
                            sa.text(
                                "SELECT convalidated FROM pg_constraint "
                                "WHERE conname = :name"
                            ),
                            {"name": name},
                        )
                        is True
                    )
                with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
                    connection.execute(
                        sa.text(
                            "UPDATE job_submissions SET wait_reason = 'unknown' "
                            "WHERE job_id = :id"
                        ),
                        {"id": job_id},
                    )
                runner_hold = sa.text(
                    "UPDATE job_submissions SET wait_reason = 'runner_image' "
                    "WHERE job_id = :id"
                )
                if operation is command.upgrade:
                    with engine.begin() as connection:
                        connection.execute(runner_hold, {"id": job_id})
                        connection.execute(
                            sa.text(
                                "UPDATE job_submissions SET wait_reason = NULL "
                                "WHERE job_id = :id"
                            ),
                            {"id": job_id},
                        )
                else:
                    with (
                        pytest.raises(sa.exc.IntegrityError),
                        engine.begin() as connection,
                    ):
                        connection.execute(runner_hold, {"id": job_id})
            upgraded, downgraded = added
            assert "NOT VALID" in upgraded
            # A downgrade may not commit part-way, so it validates under its own lock.
            assert "NOT VALID" not in downgraded
            assert validated == [True]
        finally:
            sa.event.remove(
                sa.engine.Engine, "before_cursor_execute", observe_validation
            )
            engine.dispose()


def test_unrecorded_reason_check_validates_after_releasing_exclusive_lock(
    database_url: str,
) -> None:
    """The trials check scans for validity only once writers can resume (#1777)."""
    name = "ck_trials_evaluation_config_or_unrecorded"
    with temporary_migrated_database(
        database_url, purpose="unrecorded-reason-lock"
    ) as url:
        config = _alembic_config(url)
        command.downgrade(config, "3b8f6d2a9e71")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        held: list[tuple[bool]] = []

        def observe_validation(
            connection, cursor, statement, parameters, context, many
        ):
            """Record whether the migration holds the trials exclusive lock."""
            if f"VALIDATE CONSTRAINT {name}" not in statement:
                return
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = pg_backend_pid() "
                "AND relation = 'trials'::regclass "
                "AND mode = 'AccessExclusiveLock' AND granted)"
            )
            held.append(cursor.fetchone())

        sa.event.listen(sa.engine.Engine, "before_cursor_execute", observe_validation)
        try:
            command.upgrade(config, "7c4e1a9d2f60")
            with engine.connect() as connection:
                validated = connection.scalar(
                    sa.text(
                        "SELECT convalidated FROM pg_constraint WHERE conname = :n"
                    ),
                    {"n": name},
                )
        finally:
            sa.event.remove(
                sa.engine.Engine, "before_cursor_execute", observe_validation
            )
            engine.dispose()
        assert held == [(False,)]
        assert validated is True


def test_runner_preparation_downgrade_drains_only_live_holds(database_url):
    """Finished held jobs can roll back; pending preparation must be drained first."""
    with temporary_migrated_database(
        database_url, purpose="runner-preparation-down"
    ) as url:
        config = _alembic_config(url)
        command.downgrade(config, "c81a9e20f601")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        live, ended = uuid4(), uuid4()
        insert = sa.text(
            "INSERT INTO job_submissions (job_id, kind, status, environment, "
            "harbor_job_config, wait_reason) VALUES (:id, 'harbor_run', :status, "
            "'gcpbatch', '{}', 'runner_image')"
        )
        try:
            with engine.begin() as connection:
                connection.execute(insert, {"id": live, "status": "pending"})
                connection.execute(insert, {"id": ended, "status": "failed"})
            with pytest.raises(RuntimeError, match="drain runner image"):
                command.downgrade(config, "3b8d5f2a0c6e")
            with engine.begin() as connection:
                assert (
                    connection.scalar(
                        sa.text(
                            "SELECT wait_reason FROM job_submissions WHERE job_id = :id"
                        ),
                        {"id": ended},
                    )
                    == "runner_image"
                )
                connection.execute(
                    sa.text("DELETE FROM job_submissions WHERE job_id = :id"),
                    {"id": live},
                )
            command.downgrade(config, "3b8d5f2a0c6e")
            with engine.connect() as connection:
                assert (
                    connection.scalar(
                        sa.text(
                            "SELECT wait_reason FROM job_submissions WHERE job_id = :id"
                        ),
                        {"id": ended},
                    )
                    is None
                )
                columns = sa.inspect(connection).get_columns("job_submissions")
                assert not any(c["name"].startswith("runner_image_") for c in columns)
            command.upgrade(config, "head")
        finally:
            engine.dispose()


def test_operator_retry_ceiling_is_dropped_and_the_downgrade_restores_it(database_url):
    """An operator request stores no ceiling and a per-slot one may hold none; the
    downgrade puts both columns back as they were."""
    with temporary_migrated_database(
        database_url, purpose="operator-retry-ceiling"
    ) as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))

        def nullable(table: str) -> bool | None:
            """Whether the table's ceiling column is nullable; None when it has none."""
            with engine.connect() as connection:
                columns = sa.inspect(connection).get_columns(table)
            found = [c["nullable"] for c in columns if c["name"] == "spend_ceiling_usd"]
            return found[0] if found else None

        try:
            assert nullable("run_group_operator_retry_requests") is None
            assert nullable("run_group_attempt_retry_requests") is True
            command.downgrade(config, "f3b8a6d1c047")
            assert nullable("run_group_operator_retry_requests") is False
            assert nullable("run_group_attempt_retry_requests") is False
            command.upgrade(config, "head")
            assert nullable("run_group_operator_retry_requests") is None
        finally:
            engine.dispose()


def test_profile_migration_keeps_fixture_labels_and_clears_signed_in_ones(
    downgrade_refusal_database: str,
) -> None:
    """A label survives on an account with no identity and is cleared on one with."""
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    fixture, signed_in = f"fixture-{uuid4()}", f"signed-in-{uuid4()}"
    try:
        command.downgrade(config, "f8b52d0a3c69")
        with engine.begin() as connection:
            for user_id in (fixture, signed_in):
                connection.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role, display_name) "
                        "VALUES (:user, 'admin', 'Dev Admin')"
                    ),
                    {"user": user_id},
                )
            connection.execute(
                sa.text(
                    "INSERT INTO identities (provider, subject, user_id) "
                    "VALUES ('oidc:test', :subject, :user)"
                ),
                {"subject": f"user_{uuid4().hex}", "user": signed_in},
            )
        command.upgrade(config, "head")
        with engine.connect() as connection:
            rows = {
                user_id: label
                for user_id, label in connection.execute(
                    sa.text(
                        "SELECT user_id, display_name FROM users "
                        "WHERE user_id IN (:fixture, :signed_in) "
                        "AND first_name IS NULL AND last_name IS NULL "
                        "AND github_username IS NULL AND linkedin_url IS NULL "
                        "AND website_url IS NULL"
                    ),
                    {"fixture": fixture, "signed_in": signed_in},
                )
            }
        assert rows == {fixture: "Dev Admin", signed_in: None}
    finally:
        engine.dispose()


def test_profile_migration_lets_two_accounts_hold_one_email_and_reverses(
    downgrade_refusal_database: str,
) -> None:
    """Head has no email uniqueness; the downgrade clears shared emails first."""
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    shared, alone = f"shared-{uuid4()}@example.com", f"alone-{uuid4()}@example.com"
    users = {f"first-{uuid4()}": shared, f"second-{uuid4()}": shared}
    users[f"third-{uuid4()}"] = alone
    try:
        with engine.begin() as connection:
            for user_id, email in users.items():
                connection.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role, email) "
                        "VALUES (:user, 'contributor', :email)"
                    ),
                    {"user": user_id, "email": email},
                )
        command.downgrade(config, "f8b52d0a3c69")
        with engine.connect() as connection:
            emails = sorted(
                str(email)
                for (email,) in connection.execute(
                    sa.text("SELECT email FROM users WHERE user_id = ANY(:users)"),
                    {"users": list(users)},
                )
                if email is not None
            )
            constraints = sa.inspect(connection).get_unique_constraints("users")
        assert emails == [alone]
        assert ["email"] in [item["column_names"] for item in constraints]
        command.upgrade(config, "head")
    finally:
        engine.dispose()


async def test_judge_context_snapshot_column_is_nullable(session) -> None:
    """Legacy routes retain an unknown judge window after the Studio migration."""
    column = (
        await session.execute(
            sa.text(
                "SELECT data_type, is_nullable FROM information_schema.columns "
                "WHERE table_name = 'job_gateway_routes' "
                "AND column_name = 'judge_model_context_length'"
            )
        )
    ).one_or_none()
    assert column == ("integer", "YES")


def test_additional_grading_downgrade_refuses_while_one_exists(
    downgrade_refusal_database: str,
) -> None:
    """d8e2a61f4c97: the code before it would count another judge's grading as a
    replacing regrade, so the downgrade is refused and the row and column stay."""
    config = _alembic_config(downgrade_refusal_database)
    engine = sa.create_engine(
        downgrade_refusal_database.replace("+asyncpg", "+psycopg")
    )
    user_id = f"additional-grading-downgrade-{uuid4()}"
    trial_id, job_id = uuid4(), uuid4()
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"),
                {"u": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO trials (trial_id, trial_name, task_name, agent_name, "
                    "credential_source, harbor_payload) VALUES (:t, 'graded', "
                    "'acme/widget', 'nop', 'unknown'::credential_source, '{}'::jsonb)"
                ),
                {"t": trial_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions (job_id, submitted_by, status, "
                    "harbor_job_config, retry_of_trial_id, grading_purpose) "
                    "VALUES (:j, :u, 'pending', '{}'::jsonb, :t, 'additional')"
                ),
                {"j": job_id, "u": user_id, "t": trial_id},
            )

        with pytest.raises(
            sa.exc.DBAPIError, match="additional gradings exist; cannot downgrade"
        ):
            command.downgrade(config, "b9d4f27a6c31")

        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text(
                        "SELECT grading_purpose FROM job_submissions WHERE job_id = :j"
                    ),
                    {"j": job_id},
                )
                == "additional"
            )
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
                == alembic_head()
            )
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = :j"), {"j": job_id}
            )
            connection.execute(
                sa.text("DELETE FROM trials WHERE trial_id = :t"), {"t": trial_id}
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :u"), {"u": user_id}
            )
        engine.dispose()


def test_grader_transport_jobs_take_the_exception_harbor_recorded(
    migrated_database: str,
) -> None:
    """57 jobs read "its connection failed" (2026-10-27); each row is the shape the
    worker wrote: grader stage, no error, Harbor's exception on the trial."""
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    refused, unscored, crashed, silent, kept = (uuid4() for _ in range(5))
    refusal = (
        "Task 'apex-agents-v1.1/shiva-task-01-world-129-fc919d98' cannot regrade "
        "source trial 'sha256-0d6d455f5810f368fde929282__F2jzT7J': "
        "/logs/agent/trajectory.json: collection failed in the source trial; "
        "the record does not contain it"
    )
    compose = (
        "Docker compose command failed for environment world-134-rg-05. Command: "
        + "docker compose --project-name x " * 40
        + "\nStderr: no space left on device"
    )
    job = sa.text(
        "INSERT INTO job_submissions (job_id, kind, status, environment, "
        "harbor_job_config, attempts, failure_stage, failure_reason, last_error) "
        "VALUES (:job_id, 'harbor_run', 'failed'::run_status, 'gcpbatch', '{}', 1, "
        "'grader', 'grader_transport', :last_error)"
    )
    harbor_job = sa.text(
        "INSERT INTO jobs (job_id, harbor_payload, n_total_trials, n_completed_trials, "
        "n_errored_trials, n_running_trials, n_pending_trials, n_cancelled_trials, "
        "n_retries) VALUES (:job_id, '{}'::jsonb, 1, 0, 1, 0, 0, 0, 0)"
    )
    trial = sa.text(
        "INSERT INTO trials (trial_id, job_id, trial_name, task_name, agent_name, "
        "credential_source, exception_type, harbor_payload) VALUES (:trial, :job_id, "
        "'t', 'acme/widget', 'antigravity-cli', 'unknown'::credential_source, :kind, "
        "CAST(:payload AS jsonb))"
    )
    rows = [
        (refused, "RegradeError", refusal, None),
        (unscored, "RewardFileNotFoundError", "No reward file found", None),
        (crashed, "RuntimeError", compose, None),
        (silent, None, None, None),
        (kept, "RuntimeError", "boom", "ingest failed: earlier text"),
    ]
    try:
        command.downgrade(config, "3c9e1a7d5b20")
        with engine.begin() as connection:
            for job_id, kind, message, last_error in rows:
                connection.execute(job, {"job_id": job_id, "last_error": last_error})
                connection.execute(harbor_job, {"job_id": job_id})
                info = {"exception_type": kind, "exception_message": message}
                connection.execute(
                    trial,
                    {
                        "trial": uuid4(),
                        "job_id": job_id,
                        "kind": kind,
                        "payload": json.dumps(
                            {"exception_info": info if kind else None}
                        ),
                    },
                )
        command.upgrade(config, "head")

        with engine.connect() as connection:
            stored = {
                row.job_id: (row.failure_reason, row.last_error)
                for row in connection.execute(
                    sa.text(
                        "SELECT job_id, failure_reason, last_error "
                        "FROM job_submissions "
                        "WHERE job_id = ANY(:ids)"
                    ),
                    {"ids": [r[0] for r in rows]},
                )
            }
        assert stored[refused] == (
            "source_evidence_invalid",
            f"RegradeError: {refusal}",
        )
        assert stored[unscored] == (
            "verifier_not_scored",
            "RewardFileNotFoundError: No reward file found",
        )
        reason, text = stored[crashed]
        assert reason == "grader_exception" and len(text) == 500
        assert text.startswith("RuntimeError: Docker compose command failed")
        assert text.endswith("Stderr: no space left on device")
        assert stored[silent] == ("grader_transport", None)
        assert stored[kept] == ("grader_exception", "ingest failed: earlier text")
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            ids = {"ids": [r[0] for r in rows]}
            connection.execute(
                sa.text("DELETE FROM trials WHERE job_id = ANY(:ids)"), ids
            )
            connection.execute(
                sa.text("DELETE FROM jobs WHERE job_id = ANY(:ids)"), ids
            )
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = ANY(:ids)"), ids
            )


def _review_rekey_rows() -> tuple[dict[str, object], tuple[str, ...]]:
    """One review-declared group with a collection and, last, a saved presentation,
    in the schema before the rekey."""
    digest = "sha256:" + "a" * 64
    ids = {
        "task": uuid4(),
        "benchmark": uuid4(),
        "group": uuid4(),
        "collection": uuid4(),
        "presentation": uuid4(),
        "user": "review-rekey",
        "digest": digest,
    }
    statements = (
        "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')",
        "INSERT INTO tasks (task_id, org, name, version, digest, state, "
        "provenance, contributor_id, title) VALUES (:task, 'migration', "
        "'review', 1, :digest, 'draft'::review_state, "
        "'benchmark_reference'::task_provenance, :user, 'Review')",
        "INSERT INTO custom_benchmarks (benchmark_id, owner_id, name, "
        "domain_keys, capability_keys, taxonomy_version) VALUES (:benchmark, "
        ":user, 'review', '{software_computing}', "
        "'{coding_software_maintenance}', 'v1')",
        "INSERT INTO run_groups (group_id, custom_benchmark_id, "
        "dataset_manifest_digest, submitted_by, idempotency_key, request_digest, "
        "task_set_digest, n_attempts, selected_task_count, target_count, "
        "planned_trial_count, retry_max_retries, retry_spend_ceiling_usd, "
        "environment) VALUES (:group, :benchmark, :digest, :user, 'review', "
        ":digest, :digest, 1, 1, 2, 2, 0, 0, 'docker')",
        "INSERT INTO run_group_tasks (group_id, ordinal, task_id, task_digest, "
        "archive_digest, review_snapshot, review_last_attempted_at) VALUES "
        "(:group, 0, :task, :digest, :digest, '{}', now())",
        "INSERT INTO human_review_collections (collection_id, group_id, task_id, "
        "task_digest, contract_digest, renderer_policy_version, "
        "contract_snapshot, membership_digest, state, intended_count, coverage) "
        "VALUES (:collection, :group, :task, :digest, :digest, 'v1', '{}', "
        ":digest, 'collecting_runs', 2, '[]')",
        "INSERT INTO human_review_presentations (presentation_id, collection_id, "
        "reviewer_id, policy_version, revision) VALUES (:presentation, "
        ":collection, :user, 'v1', 0)",
    )
    return ids, statements


def test_review_rekey_refuses_saved_reviews_and_rebuilds_the_rest(
    database_url: str,
) -> None:
    """Derived comparisons are truncated and rebuilt; a saved review stops the
    migration instead of being deleted with them."""
    with temporary_migrated_database(database_url, purpose="review-rekey") as url:
        config = _alembic_config(url)
        command.downgrade(config, "e4c7a2f19b63")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        ids, statements = _review_rekey_rows()
        with engine.begin() as connection:
            for statement in statements:
                connection.execute(sa.text(statement), ids)

        with pytest.raises(Exception, match="saved human reviews exist"):
            command.upgrade(config, "head")

        with engine.begin() as connection:
            # Append-only triggers refuse a DELETE; only an operator clears this.
            connection.execute(sa.text("TRUNCATE human_review_presentations CASCADE"))
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text("SELECT count(*) FROM human_review_collections")
                )
                == 0
            )
            assert (
                connection.scalar(
                    sa.text(
                        "SELECT review_prepared_at FROM run_group_tasks "
                        "WHERE group_id = :group"
                    ),
                    ids,
                )
                is None
            )
        engine.dispose()


def test_review_rekey_sees_a_presentation_saved_while_it_waits(
    database_url: str,
) -> None:
    """A presentation the old API commits while the rekey waits for its lock stops the
    migration, instead of being truncated after the check missed it."""
    with temporary_migrated_database(database_url, purpose="review-rekey-race") as url:
        config = _alembic_config(url)
        command.downgrade(config, "e4c7a2f19b63")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        ids, statements = _review_rekey_rows()
        with engine.begin() as connection:
            for statement in statements[:-1]:
                connection.execute(sa.text(statement), ids)
        writer = engine.connect()
        saving = writer.begin()
        writer.execute(sa.text(statements[-1]), ids)
        with ThreadPoolExecutor(max_workers=1) as pool:
            migrating = pool.submit(command.upgrade, config, "head")
            with engine.connect() as watcher:
                for _ in range(200):
                    # Only this test database's waits: other workers share the server.
                    waiting = watcher.scalar(
                        sa.text(
                            "SELECT count(*) FROM pg_locks WHERE NOT granted AND "
                            "database = (SELECT oid FROM pg_database "
                            "WHERE datname = current_database())"
                        )
                    )
                    if waiting:
                        break
                    time.sleep(0.05)
            assert waiting, "the migration never waited on the open save"
            saving.commit()
            writer.close()
            with pytest.raises(Exception, match="saved human reviews exist"):
                migrating.result(timeout=60)
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text("SELECT count(*) FROM human_review_presentations")
                )
                == 1
            )
        engine.dispose()


def test_review_version_rekey_keeps_saved_rounds_numbered_per_task(
    database_url: str,
) -> None:
    """Rounds of versions 1 and 2 become one task's rounds 1 and 2 in creation order,
    keeping a saved decision, and every declared launch is due for a new round."""
    with temporary_migrated_database(database_url, purpose="review-versions") as url:
        config = _alembic_config(url)
        command.downgrade(config, "a7d3e19c5b42")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        ids = {
            "first": uuid4(),
            "second": uuid4(),
            "benchmark": uuid4(),
            "group": uuid4(),
            "older": uuid4(),
            "newer": uuid4(),
            "presentation": uuid4(),
            "user": "review-versions",
            "digest": "sha256:" + "a" * 64,
            "other": "sha256:" + "b" * 64,
            "scope": "benchmark:review-versions:deployment:prod",
        }
        task = (
            "INSERT INTO tasks (task_id, org, name, version, digest, state, "
            "provenance, contributor_id, title) VALUES (:{id}, 'migration', "
            "'review', {version}, :{digest}, 'draft'::review_state, "
            "'benchmark_reference'::task_provenance, :user, 'Review')"
        )
        launch = (
            "INSERT INTO run_group_tasks (group_id, ordinal, task_id, task_digest, "
            "archive_digest, review_snapshot, review_prepared_at) VALUES "
            "(:group, {ordinal}, :{id}, :{digest}, :digest, '{{}}', now())"
        )
        round_ = (
            "INSERT INTO human_review_collections (collection_id, "
            "custom_benchmark_id, scope_key, task_id, round_number, "
            "inventory_digest, task_digest, contract_digest, "
            "renderer_policy_version, contract_snapshot, membership_digest, state, "
            "intended_count, coverage, created_at) VALUES (:{id}, :benchmark, "
            ":scope, :{task}, 1, :digest, :digest, :digest, 'v1', '{{}}', :digest, "
            "'ready', 2, '[]', now() - interval '{age} minutes')"
        )
        statements = (
            "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')",
            task.format(id="first", version=1, digest="digest"),
            task.format(id="second", version=2, digest="other"),
            "INSERT INTO custom_benchmarks (benchmark_id, owner_id, name, "
            "domain_keys, capability_keys, taxonomy_version) VALUES (:benchmark, "
            ":user, 'review', '{software_computing}', "
            "'{coding_software_maintenance}', 'v1')",
            "INSERT INTO run_groups (group_id, custom_benchmark_id, "
            "dataset_manifest_digest, submitted_by, idempotency_key, "
            "request_digest, task_set_digest, n_attempts, selected_task_count, "
            "target_count, planned_trial_count, retry_max_retries, "
            "retry_spend_ceiling_usd, environment) VALUES (:group, :benchmark, "
            ":digest, :user, 'review', :digest, :digest, 1, 2, 2, 4, 0, 0, 'docker')",
            launch.format(ordinal=0, id="first", digest="digest"),
            launch.format(ordinal=1, id="second", digest="other"),
            round_.format(id="older", task="second", age=60),
            round_.format(id="newer", task="first", age=1),
            "INSERT INTO human_review_presentations (presentation_id, "
            "collection_id, reviewer_id, policy_version, revision) VALUES "
            "(:presentation, :newer, :user, 'v1', 1)",
            "INSERT INTO human_review_decisions (presentation_id, revision, "
            "outcome, selected_candidate_ids, notes, idempotency_key, "
            "request_digest) VALUES (:presentation, 1, 'skip', '{}', '', 'kept', "
            ":digest)",
        )
        with engine.begin() as connection:
            for statement in statements:
                connection.execute(sa.text(statement), ids)

        command.upgrade(config, "head")

        with engine.connect() as connection:
            rounds = {
                row.collection_id: (row.task_org, row.task_name, row.round_number)
                for row in connection.execute(
                    sa.text(
                        "SELECT collection_id, task_org, task_name, round_number "
                        "FROM human_review_collections"
                    )
                )
            }
            assert rounds == {
                ids["older"]: ("migration", "review", 1),
                ids["newer"]: ("migration", "review", 2),
            }
            assert connection.execute(
                sa.text("SELECT shown_task_ids FROM human_review_decisions")
            ).all() == [([],)]
            assert connection.execute(
                sa.text("SELECT review_prepared_at FROM run_group_tasks")
            ).all() == [(None,), (None,)]

        command.downgrade(config, "a7d3e19c5b42")

        with engine.connect() as connection:
            assert sorted(
                connection.execute(
                    sa.text(
                        "SELECT task_id, round_number FROM human_review_collections"
                    )
                ).all()
            ) == sorted([(ids["second"], 1), (ids["first"], 2)])
        engine.dispose()


def test_standard_boards_comparing_an_incomplete_run_group_are_marked(
    database_url: str,
) -> None:
    """A Standard board whose compared set holds an incomplete run group gets a data
    mark, as `RECORDED` changes its fields; one comparing complete ones does not."""
    with temporary_migrated_database(database_url, purpose="recorded-marks") as url:
        config = _alembic_config(url)
        command.downgrade(config, "b8c2d4e6f1a3")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        benchmark, boards = uuid4(), {}
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES ('o', 'contributor')")
            )
            connection.execute(
                sa.text(
                    "INSERT INTO custom_benchmarks (benchmark_id, owner_id, name, "
                    "domain_keys, capability_keys, taxonomy_version) VALUES (:b, "
                    "'o', 'bench', '{software_computing}', "
                    "'{coding_software_maintenance}', 'v1')"
                ),
                {"b": benchmark},
            )
            for name, partial in (("sampled", True), ("complete", False)):
                boards[name] = connection.execute(
                    sa.text(
                        "INSERT INTO analyze_group_stats (benchmark_id, group_id, "
                        "partition_id, trial_ids, run_group_ids) VALUES (:b, :g, '', "
                        "'{}', '{}') RETURNING board_id"
                    ),
                    {"b": benchmark, "g": uuid4()},
                ).scalar()
                document = {
                    "configurations": [
                        {"key": key, "complete": not (partial and key == "a")}
                        for key in ("a", "b", "c")
                    ],
                    "compared": {"configs": ["a", "b", "c"], "tasks": 3},
                }
                connection.execute(
                    sa.text(
                        "INSERT INTO analyze_board_parts (board_id, part, digest, "
                        "value) VALUES (:board, '[\"board\"]', 'd', "
                        "CAST(:doc AS jsonb))"
                    ),
                    {"board": boards[name], "doc": json.dumps(document)},
                )
        engine.dispose()
        command.upgrade(config, "head")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        with engine.connect() as connection:
            marks = dict(
                connection.execute(
                    sa.text(
                        "SELECT board_id, value ->> 'why' FROM analyze_board_parts "
                        "WHERE part = '[\"stale\"]'"
                    )
                ).all()
            )
        engine.dispose()
        assert marks == {boards["sampled"]: "data"}


def test_model_setup_boards_stored_before_the_compared_cohort_are_marked(
    database_url: str,
) -> None:
    """A built model setup stored before boards compared every group with attempts is
    dirtied and its board marked, so it rebuilds; a definition mark stays one."""
    with temporary_migrated_database(database_url, purpose="model-cohort") as url:
        config = _alembic_config(url)
        command.downgrade(config, "b8c2d4e6f1a3")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        boards = {}
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES ('o', 'contributor')")
            )
            for name in ("plain", "redefined"):
                benchmark = uuid4()
                connection.execute(
                    sa.text(
                        "INSERT INTO custom_benchmarks (benchmark_id, owner_id, name, "
                        "domain_keys, capability_keys, taxonomy_version) VALUES (:b, "
                        "'o', :name, '{software_computing}', "
                        "'{coding_software_maintenance}', 'v1')"
                    ),
                    {"b": benchmark, "name": name},
                )
                settings = connection.execute(
                    sa.text(
                        "INSERT INTO leaderboard_model_settings (custom_benchmark_id, "
                        "kind, definition, dirty) VALUES (:b, 'benchmark', '{}', "
                        "false) RETURNING id"
                    ),
                    {"b": benchmark},
                ).scalar()
                boards[name] = connection.execute(
                    sa.text(
                        "INSERT INTO analyze_model_stats (settings_id, benchmark_id, "
                        "trial_ids, run_group_ids) VALUES (:s, :b, '{}', '{}') "
                        "RETURNING board_id"
                    ),
                    {"s": settings, "b": benchmark},
                ).scalar()
            connection.execute(
                sa.text(
                    "INSERT INTO analyze_board_parts (board_id, part, digest, value) "
                    "VALUES (:board, '[\"stale\"]', 'then', "
                    '\'{"why": "definition"}\')'
                ),
                {"board": boards["redefined"]},
            )
        engine.dispose()
        command.upgrade(config, "head")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        with engine.connect() as connection:
            marks = dict(
                connection.execute(
                    sa.text(
                        "SELECT board_id, value ->> 'why' FROM analyze_board_parts "
                        "WHERE part = '[\"stale\"]'"
                    )
                ).all()
            )
            # The owner rebuild stores only dirty setups, as `mark_setups` leaves them.
            dirty = connection.execute(
                sa.text("SELECT bool_and(dirty) FROM leaderboard_model_settings")
            ).scalar()
        engine.dispose()
        assert marks == {boards["plain"]: "data", boards["redefined"]: "definition"}
        assert dirty is True


def test_the_facet_migration_waits_for_its_trigger_locks_holding_no_reader_lock(
    database_url: str,
) -> None:
    """A writer on `tasks` stalls the facet migration at its trigger, and it holds no
    lock on `site_counts` until then, so a reader of the counts never waits on it."""
    from alembic.script import ScriptDirectory

    revision = "b5e81d0c4a37"
    with temporary_migrated_database(database_url, purpose="facet-lock-order") as url:
        config = _alembic_config(url)
        step = ScriptDirectory.from_config(config).get_revision(revision)
        assert step is not None and isinstance(step.down_revision, str)
        command.downgrade(config, step.down_revision)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        at_triggers = threading.Event()

        def note_triggers(_conn, _cursor, statement, *_args) -> None:
            """Signal that the migration is about to run its trigger statements."""
            if "CREATE TRIGGER benchmark_facets_task_labels" in statement:
                at_triggers.set()

        writer = engine.connect()
        writing = writer.begin()
        writer.execute(sa.text("UPDATE tasks SET title = title WHERE false"))
        sa.event.listen(sa.engine.Engine, "before_cursor_execute", note_triggers)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                migrating = pool.submit(command.upgrade, config, revision)
                assert at_triggers.wait(60), "the migration never reached its triggers"
                try:
                    with engine.connect() as reader:
                        reader.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
                        reader.execute(sa.text("SELECT count(*) FROM site_counts"))
                    assert not migrating.done()
                finally:
                    writing.commit()
                    writer.close()
                migrating.result(timeout=60)
        finally:
            sa.event.remove(sa.engine.Engine, "before_cursor_execute", note_triggers)
            engine.dispose()


def test_fork_catchups_is_keyed_by_the_line_lookup_and_downgrades_cleanly(
    database_url: str,
) -> None:
    """The primary key is the line lookup's columns in order, a version below 1 or a
    malformed digest is refused, and dropping the table leaves every task row alone."""
    with temporary_migrated_database(database_url, purpose="fork-catchups") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            key = sa.inspect(engine).get_pk_constraint("fork_catchups")
            assert key["constrained_columns"] == [
                "org",
                "name",
                "forked_from_digest",
                "from_version",
            ]
            digest = "sha256:" + "0" * 64
            for check, row in (
                ("from_version_positive", (digest, 0, digest)),
                ("forked_from_digest_format", ("sha256:bad", 1, digest)),
                ("origin_digest_format", (digest, 1, "sha256:bad")),
            ):
                with (
                    pytest.raises(
                        sa.exc.IntegrityError, match=f"ck_fork_catchups_{check}"
                    ),
                    engine.begin() as connection,
                ):
                    connection.execute(
                        sa.text(
                            "INSERT INTO fork_catchups (org, name, forked_from_digest, "
                            "from_version, origin_digest) VALUES ('o', 'n', :f, :v, :o)"
                        ),
                        dict(zip(("f", "v", "o"), row, strict=True)),
                    )
            command.downgrade(config, "3f1d6b9a2c47")
            assert not sa.inspect(engine).has_table("fork_catchups")
            command.upgrade(config, "head")
            assert sa.inspect(engine).has_table("fork_catchups")
        finally:
            engine.dispose()


def test_stored_benchmark_rounds_round_trip(database_url: str) -> None:
    """The stored-rounds tables come back with the same primary keys after a
    downgrade to the parent revision and an upgrade to head."""
    with temporary_migrated_database(database_url, purpose="stored-rounds") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            header = sa.inspect(engine).get_pk_constraint("stored_benchmark_rounds")
            rows = sa.inspect(engine).get_pk_constraint("stored_benchmark_round_rows")
            assert header["constrained_columns"] == ["benchmark_id"]
            assert rows["constrained_columns"] == [
                "benchmark_id",
                "config_digest",
                "round_pool",
                "round_number",
            ]
            command.downgrade(config, "9b4d2f7a1c36")
            inspector = sa.inspect(engine)
            assert not inspector.has_table("stored_benchmark_rounds")
            assert not inspector.has_table("stored_benchmark_round_rows")
            command.upgrade(config, "head")
            inspector = sa.inspect(engine)
            assert inspector.has_table("stored_benchmark_rounds")
            assert inspector.has_table("stored_benchmark_round_rows")
            header = inspector.get_pk_constraint("stored_benchmark_rounds")
            rows = inspector.get_pk_constraint("stored_benchmark_round_rows")
            assert header["constrained_columns"] == ["benchmark_id"]
            assert rows["constrained_columns"] == [
                "benchmark_id",
                "config_digest",
                "round_pool",
                "round_number",
            ]
        finally:
            engine.dispose()


def test_stored_dataset_rounds_round_trip(database_url: str) -> None:
    """The dataset rounds tables keep their keys and the header its delete trigger
    after a downgrade to the parent revision and an upgrade to head."""
    trigger = sa.text(
        "SELECT count(*) FROM pg_trigger WHERE tgname = 'analyze_board_parts_drop' "
        "AND tgrelid = 'stored_dataset_rounds'::regclass"
    )
    with temporary_migrated_database(database_url, purpose="dataset-rounds") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))

        def assert_built() -> None:
            """Both tables carry their keys and the header its trigger."""
            inspector = sa.inspect(engine)
            header = inspector.get_pk_constraint("stored_dataset_rounds")
            rows = inspector.get_pk_constraint("stored_dataset_round_rows")
            assert header["constrained_columns"] == ["dataset_id"]
            assert rows["constrained_columns"] == [
                "dataset_id",
                "config_digest",
                "round_pool",
                "round_number",
            ]
            with engine.connect() as connection:
                assert connection.execute(trigger).scalar_one() == 1

        try:
            assert_built()
            command.downgrade(config, "d1a7c3e59b24")
            inspector = sa.inspect(engine)
            assert not inspector.has_table("stored_dataset_rounds")
            assert not inspector.has_table("stored_dataset_round_rows")
            command.upgrade(config, "head")
            assert_built()
        finally:
            engine.dispose()


def test_harbor_check_run_active_backfill_deduplicates_unrecorded_live_rows(
    database_url: str,
) -> None:
    """Two live runs for one subject mark only the newest active on upgrade."""
    from uuid import uuid4

    with temporary_migrated_database(database_url, purpose="harbor-dedup") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            command.downgrade(config, "b4e2c8a91d07")
            task_id = uuid4()
            older_job = uuid4()
            newer_job = uuid4()
            draft_id = uuid4()
            rev_a, rev_b = uuid4(), uuid4()
            draft_a_old, draft_a_new, draft_b = uuid4(), uuid4(), uuid4()
            task_rec_1, task_rec_2 = uuid4(), uuid4()
            draft_term_1, draft_term_2 = uuid4(), uuid4()
            user_id = f"mig-user-{uuid4().hex[:8]}"
            digest = "sha256:" + "a" * 64
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"
                    ),
                    {"u": user_id},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO tasks (task_id, org, name, version, state, "
                        "digest, archive_digest, contributor_id, title, domain, "
                        "provenance) VALUES (:t, 'mig', :n, 1, 'draft', :d, :d, "
                        ":u, 'T', 'd', 'contributed')"
                    ),
                    {
                        "t": task_id,
                        "n": f"t-{uuid4().hex[:6]}",
                        "d": digest,
                        "u": user_id,
                    },
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO task_drafts (draft_id, contributor_id, org, "
                        "name, current_revision_id) VALUES (:dr, :u, 'mig', :n, :r)"
                    ),
                    {
                        "dr": draft_id,
                        "u": user_id,
                        "n": f"d-{uuid4().hex[:6]}",
                        "r": rev_a,
                    },
                )
                for seq, rev_id, parent_id in (
                    (1, rev_a, None),
                    (2, rev_b, rev_a),
                ):
                    conn.execute(
                        sa.text(
                            "INSERT INTO draft_revisions (revision_id, draft_id, "
                            "parent_revision_id, sequence, manifest_digest, "
                            "harbor_digest, created_by) VALUES "
                            "(:r, :dr, :parent, :seq, :d, :d, :u)"
                        ),
                        {
                            "r": rev_id,
                            "dr": draft_id,
                            "parent": parent_id,
                            "seq": seq,
                            "d": digest,
                            "u": user_id,
                        },
                    )
                for job_id, subj_col, subj_id, status_val, ts, rec_at in (
                    (
                        older_job,
                        "task_id",
                        task_id,
                        "pending",
                        "2026-11-26T00:00:00Z",
                        None,
                    ),
                    (
                        newer_job,
                        "task_id",
                        task_id,
                        "pending",
                        "2026-11-26T01:00:00Z",
                        None,
                    ),
                    (
                        task_rec_1,
                        "task_id",
                        task_id,
                        "succeeded",
                        "2026-11-26T00:10:00Z",
                        "2026-11-26T00:11:00Z",
                    ),
                    (
                        task_rec_2,
                        "task_id",
                        task_id,
                        "failed",
                        "2026-11-26T00:20:00Z",
                        "2026-11-26T00:21:00Z",
                    ),
                    (
                        draft_a_old,
                        "draft_revision_id",
                        rev_a,
                        "pending",
                        "2026-11-26T00:00:00Z",
                        None,
                    ),
                    (
                        draft_a_new,
                        "draft_revision_id",
                        rev_a,
                        "pending",
                        "2026-11-26T01:00:00Z",
                        None,
                    ),
                    (
                        draft_b,
                        "draft_revision_id",
                        rev_b,
                        "pending",
                        "2026-11-26T00:30:00Z",
                        None,
                    ),
                    (
                        draft_term_1,
                        "draft_revision_id",
                        rev_a,
                        "succeeded",
                        "2026-11-26T00:15:00Z",
                        None,
                    ),
                    (
                        draft_term_2,
                        "draft_revision_id",
                        rev_a,
                        "failed",
                        "2026-11-26T00:25:00Z",
                        None,
                    ),
                ):
                    conn.execute(
                        sa.text(
                            "INSERT INTO job_submissions (job_id, kind, submitted_by, "
                            "status, environment, harbor_job_config) VALUES "
                            "(:j, 'validity_gate', :u, :st, 'docker', '{}')"
                        ),
                        {"j": job_id, "u": user_id, "st": status_val},
                    )
                    conn.execute(
                        sa.text(
                            f"INSERT INTO validity_gate_runs (job_id, {subj_col}, "
                            "digest) VALUES (:j, :s, :d)"
                        ),
                        {"j": job_id, "s": subj_id, "d": digest},
                    )
                    conn.execute(
                        sa.text(
                            "INSERT INTO harbor_check_runs "
                            "(job_id, agent, model, harbor_version, created_at, "
                            "recorded_at) VALUES "
                            "(:j, 'claude-code', 'm', 'v', :ts, :rec)"
                        ),
                        {"j": job_id, "ts": ts, "rec": rec_at},
                    )
            command.upgrade(config, "head")
            with engine.connect() as conn:
                rows = dict(
                    conn.execute(
                        sa.text(
                            "SELECT job_id, active FROM harbor_check_runs "
                            "WHERE job_id IN (:older, :newer)"
                        ),
                        {"older": older_job, "newer": newer_job},
                    ).all()
                )
                assert rows == {older_job: False, newer_job: True}
                draft_rows = {
                    row[0]: (row[1], row[2], row[3])
                    for row in conn.execute(
                        sa.text(
                            "SELECT job_id, task_id, draft_revision_id, active "
                            "FROM harbor_check_runs WHERE job_id IN (:a1, :a2, :b1)"
                        ),
                        {"a1": draft_a_old, "a2": draft_a_new, "b1": draft_b},
                    ).all()
                }
                assert draft_rows == {
                    draft_a_old: (None, rev_a, False),
                    draft_a_new: (None, rev_a, True),
                    draft_b: (None, rev_b, True),
                }
                older_state = conn.execute(
                    sa.text(
                        "SELECT status, cancel_requested_at FROM job_submissions "
                        "WHERE job_id = :older"
                    ),
                    {"older": older_job},
                ).one()
                assert older_state[0] == "pending"
                assert older_state[1] is not None
                draft_states = {
                    row[0]: (row[1], row[2] is not None)
                    for row in conn.execute(
                        sa.text(
                            "SELECT job_id, status, cancel_requested_at "
                            "FROM job_submissions WHERE job_id IN (:a1, :a2, :b1)"
                        ),
                        {"a1": draft_a_old, "a2": draft_a_new, "b1": draft_b},
                    ).all()
                }
                assert draft_states == {
                    draft_a_old: ("pending", True),
                    draft_a_new: ("pending", False),
                    draft_b: ("pending", False),
                }
                hist = conn.execute(
                    sa.text(
                        "SELECT h.job_id, h.active, j.cancel_requested_at "
                        "FROM harbor_check_runs h "
                        "JOIN job_submissions j ON j.job_id = h.job_id "
                        "WHERE h.job_id IN (:tr1, :tr2, :dt1, :dt2)"
                    ),
                    {
                        "tr1": task_rec_1,
                        "tr2": task_rec_2,
                        "dt1": draft_term_1,
                        "dt2": draft_term_2,
                    },
                ).all()
                assert len(hist) == 4
                assert all(not r[1] and r[2] is None for r in hist)
        finally:
            engine.dispose()


def test_harbor_check_run_active_backfill_requests_cancel_on_older_running_job(
    database_url: str,
) -> None:
    """Superseded running checks get cancel_requested_at during backfill."""
    from uuid import uuid4

    with temporary_migrated_database(database_url, purpose="harbor-older-run") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            command.downgrade(config, "b4e2c8a91d07")
            task_id = uuid4()
            older_running = uuid4()
            newer_pending = uuid4()
            user_id = f"mig-run-{uuid4().hex[:8]}"
            digest = "sha256:" + "d" * 64
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"
                    ),
                    {"u": user_id},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO tasks (task_id, org, name, version, state, "
                        "digest, archive_digest, contributor_id, title, domain, "
                        "provenance) VALUES (:t, 'mig', :n, 1, 'draft', :d, :d, "
                        ":u, 'T', 'd', 'contributed')"
                    ),
                    {
                        "t": task_id,
                        "n": f"t-{uuid4().hex[:6]}",
                        "d": digest,
                        "u": user_id,
                    },
                )
                for job_id, st in (
                    (older_running, "running"),
                    (newer_pending, "pending"),
                ):
                    conn.execute(
                        sa.text(
                            "INSERT INTO job_submissions (job_id, kind, submitted_by, "
                            "status, environment, harbor_job_config) VALUES "
                            "(:j, 'validity_gate', :u, :st, 'docker', '{}')"
                        ),
                        {"j": job_id, "u": user_id, "st": st},
                    )
                    conn.execute(
                        sa.text(
                            "INSERT INTO validity_gate_runs (job_id, task_id, digest) "
                            "VALUES (:j, :t, :d)"
                        ),
                        {"j": job_id, "t": task_id, "d": digest},
                    )
                conn.execute(
                    sa.text(
                        "INSERT INTO harbor_check_runs "
                        "(job_id, agent, model, harbor_version, created_at) "
                        "VALUES (:j, 'claude-code', 'm', 'v', '2026-11-26T00:00:00Z')"
                    ),
                    {"j": older_running},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO harbor_check_runs "
                        "(job_id, agent, model, harbor_version, created_at) "
                        "VALUES (:j, 'claude-code', 'm', 'v', '2026-11-26T01:00:00Z')"
                    ),
                    {"j": newer_pending},
                )
            command.upgrade(config, "head")
            with engine.connect() as conn:
                older_row = conn.execute(
                    sa.text(
                        "SELECT j.status, j.cancel_requested_at, h.active "
                        "FROM job_submissions j JOIN harbor_check_runs h "
                        "ON h.job_id = j.job_id WHERE j.job_id = :j"
                    ),
                    {"j": older_running},
                ).one()
                assert older_row[0] == "running"
                assert older_row[1] is not None
                assert older_row[2] is False
        finally:
            engine.dispose()


def test_harbor_check_run_active_trigger_releases_on_terminal_unrecorded_job(
    database_url: str,
) -> None:
    """Terminalizing an unrecorded JobSubmission clears HarborCheckRun.active."""
    from uuid import uuid4

    with temporary_migrated_database(database_url, purpose="harbor-release") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            task_id = uuid4()
            first_job = uuid4()
            retry_job = uuid4()
            user_id = f"trig-user-{uuid4().hex[:8]}"
            digest = "sha256:" + "b" * 64
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"
                    ),
                    {"u": user_id},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO tasks (task_id, org, name, version, state, "
                        "digest, archive_digest, contributor_id, title, domain, "
                        "provenance) VALUES (:t, 'trig', :n, 1, 'draft', :d, :d, "
                        ":u, 'T', 'd', 'contributed')"
                    ),
                    {
                        "t": task_id,
                        "n": f"t-{uuid4().hex[:6]}",
                        "d": digest,
                        "u": user_id,
                    },
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO job_submissions (job_id, kind, submitted_by, "
                        "status, environment, harbor_job_config) VALUES "
                        "(:j, 'validity_gate', :u, 'pending', 'docker', '{}')"
                    ),
                    {"j": first_job, "u": user_id},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO validity_gate_runs (job_id, task_id, digest) "
                        "VALUES (:j, :t, :d)"
                    ),
                    {"j": first_job, "t": task_id, "d": digest},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO harbor_check_runs "
                        "(job_id, agent, model, harbor_version) "
                        "VALUES (:j, 'claude-code', 'm', 'v')"
                    ),
                    {"j": first_job},
                )
                conn.execute(
                    sa.text(
                        "UPDATE job_submissions SET status = 'failed' WHERE job_id = :j"
                    ),
                    {"j": first_job},
                )
                active_after = conn.execute(
                    sa.text("SELECT active FROM harbor_check_runs WHERE job_id = :j"),
                    {"j": first_job},
                ).scalar_one()
                assert active_after is False

                conn.execute(
                    sa.text(
                        "INSERT INTO job_submissions (job_id, kind, submitted_by, "
                        "status, environment, harbor_job_config) VALUES "
                        "(:j, 'validity_gate', :u, 'pending', 'docker', '{}')"
                    ),
                    {"j": retry_job, "u": user_id},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO validity_gate_runs (job_id, task_id, digest) "
                        "VALUES (:j, :t, :d)"
                    ),
                    {"j": retry_job, "t": task_id, "d": digest},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO harbor_check_runs "
                        "(job_id, agent, model, harbor_version) "
                        "VALUES (:j, 'claude-code', 'm', 'v')"
                    ),
                    {"j": retry_job},
                )
        finally:
            engine.dispose()


def test_harbor_check_run_active_trigger_clears_on_recorded_at(
    database_url: str,
) -> None:
    """Setting HarborCheckRun.recorded_at on insert or update clears active."""
    from uuid import uuid4

    with temporary_migrated_database(database_url, purpose="harbor-recorded") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            task_id = uuid4()
            inserted_job = uuid4()
            updated_job = uuid4()
            user_id = f"rec-user-{uuid4().hex[:8]}"
            digest = "sha256:" + "c" * 64
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"
                    ),
                    {"u": user_id},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO tasks (task_id, org, name, version, state, "
                        "digest, archive_digest, contributor_id, title, domain, "
                        "provenance) VALUES (:t, 'rec', :n, 1, 'draft', :d, :d, "
                        ":u, 'T', 'd', 'contributed')"
                    ),
                    {
                        "t": task_id,
                        "n": f"t-{uuid4().hex[:6]}",
                        "d": digest,
                        "u": user_id,
                    },
                )
                for jid in (inserted_job, updated_job):
                    conn.execute(
                        sa.text(
                            "INSERT INTO job_submissions (job_id, kind, submitted_by, "
                            "status, environment, harbor_job_config) VALUES "
                            "(:j, 'validity_gate', :u, 'pending', 'docker', '{}')"
                        ),
                        {"j": jid, "u": user_id},
                    )
                    conn.execute(
                        sa.text(
                            "INSERT INTO validity_gate_runs (job_id, task_id, digest) "
                            "VALUES (:j, :t, :d)"
                        ),
                        {"j": jid, "t": task_id, "d": digest},
                    )

                conn.execute(
                    sa.text(
                        "INSERT INTO harbor_check_runs "
                        "(job_id, task_id, agent, model, harbor_version, "
                        "recorded_at, active) "
                        "VALUES (:j, :t, 'claude-code', 'm', 'v', NOW(), TRUE)"
                    ),
                    {"j": inserted_job, "t": task_id},
                )
                inserted_active = conn.execute(
                    sa.text("SELECT active FROM harbor_check_runs WHERE job_id = :j"),
                    {"j": inserted_job},
                ).scalar_one()
                assert inserted_active is False

                conn.execute(
                    sa.text(
                        "INSERT INTO harbor_check_runs "
                        "(job_id, task_id, agent, model, harbor_version, active) "
                        "VALUES (:j, :t, 'claude-code', 'm', 'v', TRUE)"
                    ),
                    {"j": updated_job, "t": task_id},
                )
                conn.execute(
                    sa.text(
                        "UPDATE harbor_check_runs SET recorded_at = NOW() "
                        "WHERE job_id = :j"
                    ),
                    {"j": updated_job},
                )
                updated_active = conn.execute(
                    sa.text("SELECT active FROM harbor_check_runs WHERE job_id = :j"),
                    {"j": updated_job},
                ).scalar_one()
                assert updated_active is False
        finally:
            engine.dispose()


def test_harbor_check_run_populate_subject_trigger_fills_null_subject_for_old_pods(
    database_url: str,
) -> None:
    """Old-API inserts omitting task_id still populate subject IDs and uniqueness."""
    from uuid import uuid4

    with temporary_migrated_database(database_url, purpose="harbor-oldpod") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            task_id = uuid4()
            first_job = uuid4()
            second_job = uuid4()
            user_id = f"oldpod-user-{uuid4().hex[:8]}"
            digest = "sha256:" + "d" * 64
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"
                    ),
                    {"u": user_id},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO tasks (task_id, org, name, version, state, "
                        "digest, archive_digest, contributor_id, title, domain, "
                        "provenance) VALUES (:t, 'oldpod', :n, 1, 'draft', :d, :d, "
                        ":u, 'T', 'd', 'contributed')"
                    ),
                    {
                        "t": task_id,
                        "n": f"t-{uuid4().hex[:6]}",
                        "d": digest,
                        "u": user_id,
                    },
                )
                for jid in (first_job, second_job):
                    conn.execute(
                        sa.text(
                            "INSERT INTO job_submissions (job_id, kind, submitted_by, "
                            "status, environment, harbor_job_config) VALUES "
                            "(:j, 'validity_gate', :u, 'pending', 'docker', '{}')"
                        ),
                        {"j": jid, "u": user_id},
                    )
                    conn.execute(
                        sa.text(
                            "INSERT INTO validity_gate_runs (job_id, task_id, digest) "
                            "VALUES (:j, :t, :d)"
                        ),
                        {"j": jid, "t": task_id, "d": digest},
                    )
                conn.execute(
                    sa.text(
                        "INSERT INTO harbor_check_runs "
                        "(job_id, agent, model, harbor_version, active) "
                        "VALUES (:j, 'claude-code', 'm', 'v', TRUE)"
                    ),
                    {"j": first_job},
                )
                filled_task_id = conn.execute(
                    sa.text("SELECT task_id FROM harbor_check_runs WHERE job_id = :j"),
                    {"j": first_job},
                ).scalar_one()
                assert filled_task_id == task_id

                with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
                    conn.execute(
                        sa.text(
                            "INSERT INTO harbor_check_runs "
                            "(job_id, agent, model, harbor_version, active) "
                            "VALUES (:j, 'claude-code', 'm', 'v', TRUE)"
                        ),
                        {"j": second_job},
                    )

                draft_id, rev_id = uuid4(), uuid4()
                d_first, d_second = uuid4(), uuid4()
                conn.execute(
                    sa.text(
                        "INSERT INTO task_drafts (draft_id, contributor_id, org, "
                        "name, current_revision_id) VALUES (:dr, :u, 'oldpod', :n, :r)"
                    ),
                    {
                        "dr": draft_id,
                        "u": user_id,
                        "n": f"d-{uuid4().hex[:6]}",
                        "r": rev_id,
                    },
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO draft_revisions (revision_id, draft_id, "
                        "sequence, manifest_digest, harbor_digest, created_by) "
                        "VALUES (:r, :dr, 1, :d, :d, :u)"
                    ),
                    {"r": rev_id, "dr": draft_id, "d": digest, "u": user_id},
                )
                for jid in (d_first, d_second):
                    conn.execute(
                        sa.text(
                            "INSERT INTO job_submissions (job_id, kind, submitted_by, "
                            "status, environment, harbor_job_config) VALUES "
                            "(:j, 'validity_gate', :u, 'pending', 'docker', '{}')"
                        ),
                        {"j": jid, "u": user_id},
                    )
                    conn.execute(
                        sa.text(
                            "INSERT INTO validity_gate_runs "
                            "(job_id, draft_revision_id, digest) VALUES (:j, :r, :d)"
                        ),
                        {"j": jid, "r": rev_id, "d": digest},
                    )
                conn.execute(
                    sa.text(
                        "INSERT INTO harbor_check_runs "
                        "(job_id, agent, model, harbor_version, active) "
                        "VALUES (:j, 'claude-code', 'm', 'v', TRUE)"
                    ),
                    {"j": d_first},
                )
                filled = conn.execute(
                    sa.text(
                        "SELECT task_id, draft_revision_id "
                        "FROM harbor_check_runs WHERE job_id = :j"
                    ),
                    {"j": d_first},
                ).one()
                assert (filled[0], filled[1]) == (None, rev_id)

                with pytest.raises(sa.exc.IntegrityError):
                    conn.execute(
                        sa.text(
                            "INSERT INTO harbor_check_runs "
                            "(job_id, agent, model, harbor_version, active) "
                            "VALUES (:j, 'claude-code', 'm', 'v', TRUE)"
                        ),
                        {"j": d_second},
                    )
        finally:
            engine.dispose()


def test_harbor_sweep_cancelled_lookup_uses_partial_index(database_url: str) -> None:
    """Trigger lookup on cancelled sweeps uses the partial current-job index."""
    from uuid import uuid4

    with temporary_migrated_database(database_url, purpose="harbor-cancel-ix") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                idx = conn.execute(
                    sa.text(
                        "SELECT indexname FROM pg_indexes "
                        "WHERE tablename = 'harbor_check_sweeps' "
                        "AND indexname = 'ix_harbor_check_sweeps_cancelled_current_job'"
                    )
                ).scalar_one_or_none()
                assert idx == "ix_harbor_check_sweeps_cancelled_current_job"
                conn.execute(sa.text("SET LOCAL enable_seqscan = off"))
                plan = "\n".join(
                    conn.execute(
                        sa.text(
                            "EXPLAIN SELECT source_id FROM harbor_check_sweeps "
                            "WHERE status = 'cancelled' AND current_job_id = :j"
                        ),
                        {"j": uuid4()},
                    ).scalars()
                )
                assert "ix_harbor_check_sweeps_cancelled_current_job" in plan
        finally:
            engine.dispose()


def test_harbor_check_runs_task_latest_index_upgrade_and_downgrade(
    database_url: str,
) -> None:
    """Concurrent latest-run index builds validly and downgrades cleanly."""
    with temporary_migrated_database(database_url, purpose="harbor-latest-ix") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        idx_sql = sa.text(
            "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"
        )
        idx_name = {"name": "ix_harbor_check_runs_task_latest"}
        try:
            with engine.connect() as conn:
                assert conn.execute(idx_sql, idx_name).scalar_one_or_none() is True
            command.downgrade(config, "d4b7e2a19c03")
            with engine.connect() as conn:
                after_down = conn.execute(
                    sa.text("SELECT to_regclass(:name)"), idx_name
                ).scalar_one()
                assert after_down is None
            command.upgrade(config, "head")
            with engine.connect() as conn:
                assert conn.execute(idx_sql, idx_name).scalar_one() is True
        finally:
            engine.dispose()
