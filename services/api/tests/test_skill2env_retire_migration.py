"""The Skill2Env retirement revision, run against a real migrated database."""

import importlib.util
import json
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

PATH = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261121_skill2env_retire_live_jobs.py"
)
ERROR = "Skill2Env was removed on 2026-11-21; this conversion did not finish"
CHECK = "ck_job_submissions_skill2env_retired"
JOB = sa.text(
    "INSERT INTO job_submissions (job_id, kind, submitted_by, status, "
    "environment, harbor_job_config, max_attempts, started_at, finished_at) "
    "VALUES (:job, :kind, :user, :status, 'docker', CAST(:config AS jsonb), 1, "
    ":started, :finished)"
)


def _migration():
    """Load the retirement revision by path, as the other migration tests do."""
    spec = importlib.util.spec_from_file_location("skill2env_retire", PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_retirement_fails_only_live_conversions(
    migrated_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pending and running conversions end failed with their generation; a finished
    conversion and an ordinary pending run keep every field."""
    migration = _migration()
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    user = f"retire-{uuid4()}"
    source = uuid4()
    live = {"pending": uuid4(), "running": uuid4()}
    done, ordinary = uuid4(), uuid4()
    digest = "sha256:" + "d" * 64
    snapshot = {
        "source_kind": "upload",
        "skill_path": "skills/pdf",
        "name": "pdf",
        "manifest_digest": digest,
        "bundle_digest": digest,
        "file_count": 1,
    }
    options = {"model": "claude-sonnet-5-5", "reasoning_effort": "high"}
    # As `_enqueue_generation` writes a conversion: its job, then a queued generation.
    generation = sa.text(
        "INSERT INTO skill2env_generations (job_id, source_id, owner_id, "
        "idempotency_key, options, stage, completed_at) VALUES (:job, :source, "
        ":user, :key, CAST(:options AS jsonb), :stage, :finished)"
    )
    finished_at = "2026-11-20T10:00:00+00:00"
    rows = sa.text(
        "SELECT j.status, j.failure_reason, j.failure_retryable, j.last_error, "
        "j.finished_at IS NOT NULL, g.stage, g.error, g.completed_at IS NOT NULL, "
        "j.workflow_run_id IS NULL "
        "FROM job_submissions j LEFT JOIN skill2env_generations g USING (job_id) "
        "WHERE j.job_id = :job"
    )
    try:
        command.downgrade(config, migration.down_revision)
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"),
                {"u": user},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO skill2env_sources (source_id, owner_id, "
                    "manifest_digest, snapshot) VALUES (:s, :u, :d, CAST(:n AS jsonb))"
                ),
                {"s": source, "u": user, "d": digest, "n": json.dumps(snapshot)},
            )
            for status, stage, job_id, started, finished in (
                ("pending", "queued", live["pending"], None, None),
                ("running", "generating", live["running"], finished_at, None),
                ("succeeded", "completed", done, finished_at, finished_at),
            ):
                config_json = {
                    "skill2env": {
                        "job_id": str(job_id),
                        "owner_id": user,
                        "source": snapshot,
                        "options": options,
                    }
                }
                connection.execute(
                    JOB,
                    {
                        "job": job_id,
                        "kind": "skill2env_generate",
                        "user": user,
                        "status": status,
                        "config": json.dumps(config_json),
                        "started": started,
                        "finished": finished,
                    },
                )
                connection.execute(
                    generation,
                    {
                        "job": job_id,
                        "source": source,
                        "user": user,
                        "key": str(job_id),
                        "options": json.dumps(options),
                        "stage": stage,
                        "finished": finished,
                    },
                )
            connection.execute(
                JOB,
                {
                    "job": ordinary,
                    "kind": "harbor_run",
                    "user": user,
                    "status": "pending",
                    "config": "{}",
                    "started": None,
                    "finished": None,
                },
            )
            # Each row's claiming workflow, the one value `_owned_session` fences on.
            connection.execute(
                sa.text(
                    "UPDATE job_submissions SET workflow_run_id = 'run-' || job_id "
                    "WHERE job_id = ANY(:jobs)"
                ),
                {"jobs": [*live.values(), done, ordinary]},
            )
        capsys.readouterr()
        command.upgrade(config, migration.revision)
        assert "failed 2 pending or running Skill2Env conversions" in (
            capsys.readouterr().out
        )
        with engine.connect() as connection:
            for job_id in live.values():
                # Its workflow is cleared, so an old worker's terminal write is stale.
                assert connection.execute(rows, {"job": job_id}).one() == (
                    "failed", "kind_retired", False, ERROR, True,
                    "failed", ERROR, True, True,
                )  # fmt: skip
            assert connection.execute(rows, {"job": done}).one() == (
                "succeeded", None, None, None, True, "completed", None, True, False,
            )  # fmt: skip
            assert connection.execute(rows, {"job": ordinary}).one() == (
                "pending", None, None, None, False, None, None, False, False,
            )  # fmt: skip
        # The downgrade drops only the check: a failed conversion stays failed.
        command.downgrade(config, migration.down_revision)
        with engine.connect() as connection:
            assert connection.execute(rows, {"job": live["pending"]}).one()[0] == (
                "failed"
            )
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            jobs = [*live.values(), done, ordinary]
            for statement in (
                "DELETE FROM skill2env_generations WHERE job_id = ANY(:jobs)",
                "DELETE FROM job_submissions WHERE job_id = ANY(:jobs)",
                "DELETE FROM skill2env_sources WHERE source_id = :source",
                "DELETE FROM users WHERE user_id = :user",
                # The run_list_ask triggers ask for each job written or deleted here,
                # so remove those asks. Review finding shown invalid: these rows set no
                # retry, source-agent or attempt link, so the triggers' lineage walk
                # asks for no job outside this list.
                "DELETE FROM run_list_asks WHERE job_id = ANY(:jobs)",
            ):
                connection.execute(
                    sa.text(statement), {"jobs": jobs, "source": source, "user": user}
                )
        engine.dispose()


def test_retirement_refuses_a_live_conversion_written_after_it(
    migrated_database: str,
) -> None:
    """After the retirement no write leaves a conversion pending or running, so an old
    process cannot admit one that never finishes; other kinds and the downgrade do."""
    migration = _migration()
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    user = f"retire-late-{uuid4()}"
    late, retired, ordinary = uuid4(), uuid4(), uuid4()
    at = "2026-11-21T10:00:00+00:00"

    def insert(connection: sa.Connection, job_id: object, kind: str, status: str):
        """Write one job row the way the API's admission does."""
        started = None if status == "pending" else at
        finished = at if status == "failed" else None
        connection.execute(
            JOB,
            {
                "job": job_id,
                "kind": kind,
                "user": user,
                "status": status,
                "config": "{}",
                "started": started,
                "finished": finished,
            },
        )

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"),
                {"u": user},
            )
            insert(connection, retired, "skill2env_generate", "failed")
            insert(connection, ordinary, "harbor_run", "pending")
        for status in ("pending", "running"):
            with (
                pytest.raises(sa.exc.IntegrityError, match=CHECK),
                engine.begin() as connection,
            ):
                insert(connection, late, "skill2env_generate", status)
        with (
            pytest.raises(sa.exc.IntegrityError, match=CHECK),
            engine.begin() as connection,
        ):
            connection.execute(
                sa.text(
                    "UPDATE job_submissions SET status = 'running' WHERE job_id = :job"
                ),
                {"job": retired},
            )
        command.downgrade(config, migration.down_revision)
        with engine.begin() as connection:
            insert(connection, late, "skill2env_generate", "pending")
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = ANY(:jobs)"),
                {"jobs": [late, retired, ordinary]},
            )
            connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user"), {"user": user}
            )
            # The run_list_ask triggers ask for each job written or deleted here, so
            # remove those asks. Review finding shown invalid: an assert after either
            # cleanup would test the cleanup, not the migration, and inside `finally`
            # it would hide the test body's own failure.
            connection.execute(
                sa.text("DELETE FROM run_list_asks WHERE job_id = ANY(:jobs)"),
                {"jobs": [late, retired, ordinary]},
            )
        engine.dispose()


def test_retirement_reruns_after_an_upgrade_stopped_before_its_stamp(
    migrated_database: str,
) -> None:
    """An upgrade that died after its autocommitted add, before Alembic stamped the
    revision, runs again and validates the check it finds instead of failing."""
    migration = _migration()
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    validated = sa.text(
        "SELECT convalidated FROM pg_constraint WHERE conname = :name "
        "AND conrelid = 'job_submissions'::regclass"
    )
    try:
        command.downgrade(config, migration.down_revision)
        # What the first run committed before its VALIDATE died: the check, unvalidated.
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    f"ALTER TABLE job_submissions ADD CONSTRAINT {CHECK} "
                    f"CHECK ({migration.RULE}) NOT VALID"
                )
            )
        command.upgrade(config, migration.revision)
        with engine.connect() as connection:
            assert connection.execute(validated, {"name": CHECK}).scalar_one() is True
    finally:
        command.upgrade(config, "head")
        engine.dispose()
