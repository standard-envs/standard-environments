"""The ship ask revision `fcc1fa9bc54b`, run against a real migrated database: its
backfill asks and its downgrade."""

from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

_SWAP = "DROP TRIGGER run_group_ask_update ON job_submissions"


def test_the_ship_ask_swap_sets_a_three_second_lock_wait_before_its_drop(
    migrated_database: str,
) -> None:
    """The `job_submissions` trigger swap's last `SET LOCAL lock_timeout` before its
    drop is 3 s, so a blocked swap gives up and the migration retry starts it again."""
    config = _alembic_config(migrated_database)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        """Keep every statement this process sends."""
        statements.append(statement)

    command.downgrade(config, "f0d2dd002eee")
    sa.event.listen(sa.engine.Engine, "before_cursor_execute", record)
    try:
        command.upgrade(config, "head")
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", record)
        command.upgrade(config, "head")

    swap = statements.index(_SWAP)
    bounds = [s for s in statements[:swap] if s.startswith("SET LOCAL lock_timeout")]
    assert bounds[-1] == "SET LOCAL lock_timeout = '3s'"


def test_the_ship_ask_revision_asks_for_groups_a_ship_left_stale(
    migrated_database: str,
) -> None:
    """A run tree shipped before `fcc1fa9bc54b` asked nothing, so its group's row may
    predate it; the upgrade asks for that group, a retry's included, and no other."""
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    user_id = f"late-ship-{uuid4()}"
    dataset_id, task_id, shipped, plain = uuid4(), uuid4(), uuid4(), uuid4()
    replaced, slot, replacement = uuid4(), uuid4(), uuid4()
    jobs = {shipped: uuid4(), plain: uuid4(), replaced: uuid4()}
    digest = "sha256:" + "c" * 64
    groups = {"s": shipped, "p": plain, "r": replaced}
    asked = sa.text(
        "SELECT group_id FROM run_group_summary_asks WHERE group_id IN (:s, :p, :r)"
    )
    seed = (
        "INSERT INTO users (user_id, role) VALUES (:user, 'contributor')",
        "INSERT INTO datasets (dataset_id, name, org, version, content_hash, "
        "task_count, harbor_payload) "
        "VALUES (:dataset, :name, 'late-ship', '1', :digest, 0, '{}')",
        "INSERT INTO canonical_dataset_publications "
        "(dataset_id, name, version, source_revision_kind, "
        "source_revision_value, manifest_digest, manifest_format, "
        "converter_name, converter_version, converter_mapping_digest, "
        "harbor_version, source_upstream, license_expression, "
        "license_source, notices, created_by) VALUES "
        "(:dataset, :name, '1', 'git_commit', :revision, :digest, "
        "'ge.harbor-dataset-manifest/v1', 'test', '1', :digest, "
        "'0.21.0', 'https://example.invalid/source', 'Apache-2.0', "
        "'https://example.invalid/license', '{}', :user)",
        "INSERT INTO tasks (task_id, org, name, version, digest, archive_digest, "
        "state, contributor_id, title, domain) VALUES (:task, 'late-ship', :name, "
        "1, :digest, :digest, 'draft'::review_state, :user, :name, 'test')",
    )
    group_seed = (
        "INSERT INTO run_groups (group_id, dataset_id, dataset_manifest_digest, "
        "submitted_by, idempotency_key, request_digest, task_set_digest, "
        "n_attempts, selected_task_count, total_task_count, target_count, "
        "planned_trial_count, retry_max_retries, retry_spend_ceiling_usd, "
        "environment) VALUES (:group, :dataset, :digest, :user, :key, :digest, "
        ":digest, 1, 1, 1, 1, 1, 0, 0, 'docker')",
        "INSERT INTO run_group_tasks "
        "(group_id, ordinal, task_id, task_digest, archive_digest) "
        "VALUES (:group, 0, :task, :digest, :digest)",
        "INSERT INTO job_submissions "
        "(job_id, submitted_by, task_id, status, environment, harbor_job_config) "
        "VALUES (:job, :user, :task, 'failed', 'docker', '{}')",
        "INSERT INTO run_group_jobs (job_id, group_id, task_id) "
        "VALUES (:job, :group, :task)",
    )
    # As the retry service replaces a slot: its job is in no `run_group_jobs` row.
    retry_seed = (
        "INSERT INTO run_group_targets (group_id, ordinal, harness) "
        "VALUES (:group, 0, 'codex')",
        "INSERT INTO run_group_sample_ordinals (group_id, sample_ordinal, n_attempts) "
        "VALUES (:group, 0, 1)",
        "INSERT INTO run_group_attempt_slots "
        "(slot_id, group_id, task_id, target_ordinal, sample_ordinal) "
        "VALUES (:slot, :group, :task, 0, 0)",
        "INSERT INTO run_group_attempt_executions "
        "(slot_id, attempt_number, group_id, task_id, job_id) "
        "VALUES (:slot, 0, :group, :task, :job)",
        "INSERT INTO job_submissions "
        "(job_id, submitted_by, task_id, status, environment, harbor_job_config) "
        "VALUES (:replacement, :user, :task, 'failed', 'docker', '{}')",
        "INSERT INTO run_group_attempt_executions "
        "(slot_id, attempt_number, group_id, task_id, job_id, "
        "predecessor_attempt_number, predecessor_job_id) "
        "VALUES (:slot, 1, :group, :task, :replacement, 0, :job)",
    )
    # As `record_shipped` writes a late ship; the other job's lane reported a phase
    # the regrade check does not read.
    ship = (
        "INSERT INTO job_provider_phases "
        "(job_id, phase, provider, external_job_name, output_digest) "
        "VALUES (:job, :phase, 'docker', :name, :digest)"
    )
    values = {
        "user": user_id,
        "dataset": dataset_id,
        "task": task_id,
        "name": f"late-ship/{dataset_id}",
        "digest": digest,
        "revision": "c" * 40,
    }
    try:
        command.downgrade(config, "f0d2dd002eee")
        with engine.begin() as connection:
            for statement in seed:
                connection.execute(sa.text(statement), values)
            for group, job in jobs.items():
                for statement in group_seed:
                    connection.execute(
                        sa.text(statement),
                        {**values, "group": group, "job": job, "key": str(group)},
                    )
            for statement in retry_seed:
                connection.execute(
                    sa.text(statement),
                    {
                        **values,
                        "group": replaced,
                        "job": jobs[replaced],
                        "slot": slot,
                        "replacement": replacement,
                    },
                )
            # The consumer has answered every ask the launch raised.
            connection.execute(
                sa.text(
                    "DELETE FROM run_group_summary_asks WHERE group_id IN (:s, :p, :r)"
                ),
                groups,
            )
            for job, phase, group in (
                (jobs[shipped], "grader", shipped),
                (jobs[plain], "agent", plain),
                (replacement, "grader", replaced),
            ):
                connection.execute(
                    sa.text(ship),
                    {**values, "job": job, "phase": phase, "name": str(group)},
                )
            assert connection.execute(asked, groups).all() == []
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert set(connection.scalars(asked, groups)) == {shipped, replaced}
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            for statement in (
                "DELETE FROM run_groups WHERE group_id IN (:s, :p, :r)",
                "DELETE FROM job_submissions WHERE job_id IN (:js, :jp, :jr, :rj)",
                "DELETE FROM run_group_summary_asks WHERE group_id IN (:s, :p, :r)",
                "DELETE FROM tasks WHERE task_id = :task",
                "DELETE FROM canonical_dataset_publications "
                "WHERE dataset_id = :dataset",
                "DELETE FROM datasets WHERE dataset_id = :dataset",
                "DELETE FROM users WHERE user_id = :user",
            ):
                connection.execute(
                    sa.text(statement),
                    {
                        **groups,
                        **values,
                        "js": jobs[shipped],
                        "jp": jobs[plain],
                        "jr": jobs[replaced],
                        "rj": replacement,
                    },
                )
        engine.dispose()


def test_the_ship_ask_revision_downgrade_puts_back_the_asks_before_it(
    migrated_database: str,
) -> None:
    """`fcc1fa9bc54b`'s downgrade leaves every summary ask trigger and function as the
    revision before it installed them, with the ones it added gone."""
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    triggers = sa.text(
        "SELECT tgrelid::regclass::text || '.' || tgname, pg_get_triggerdef(oid) "
        "FROM pg_trigger WHERE NOT tgisinternal AND tgname LIKE 'run_group_ask%'"
    )
    functions = sa.text(
        "SELECT proname, prosrc FROM pg_proc WHERE proname LIKE 'run_group_ask%'"
    )

    def asks() -> tuple[dict[str, str], dict[str, str]]:
        """Every summary ask trigger's definition and ask function's source."""
        with engine.connect() as connection:
            return (
                dict(connection.execute(triggers).tuples().all()),
                dict(connection.execute(functions).tuples().all()),
            )

    try:
        # The asks as the earlier upgrades write them, from below `e7a2c4b8d15f`, which
        # installs them, not as this revision's downgrade leaves them.
        command.downgrade(config, "d4f7a1c93e2b")
        command.upgrade(config, "f0d2dd002eee")
        before = asks()
        command.upgrade(config, "fcc1fa9bc54b")
        upgraded = asks()
        command.downgrade(config, "f0d2dd002eee")
        assert asks() == before
        assert set(upgraded[1]) - set(before[1]) == {
            "run_group_ask_job_provider_phases",
            "run_group_ask_update_job_provider_phases",
        }
        update = "job_submissions.run_group_ask_update"
        assert upgraded[0][update] != before[0][update]
    finally:
        command.upgrade(config, "head")
        engine.dispose()
