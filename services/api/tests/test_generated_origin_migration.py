"""The generated-origin cutover, run against a real migrated database."""

import importlib.util
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

PATH = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261123_stamp_generated_origin.py"
)
REVISION = "d1a7c3e59b24"
PARENT = "5e7a1c9d2b4f"
TABLES = (
    "skill2env_sources",
    "skill2env_generations",
    "skill2env_task_origins",
    "skill2env_share_requests",
)
TASK = sa.text(
    "INSERT INTO tasks (task_id, org, name, version, digest, forked_from_digest, "
    "state, visibility, contributor_id, title, domain) VALUES (:task, :org, :name, "
    ":version, :digest, :forked_from, CAST(:state AS review_state), "
    "CAST(:visibility AS task_visibility), :user, :title, 'migration-test')"
)


def _migration():
    """Load this revision by path, following the neighboring migration witnesses."""
    spec = importlib.util.spec_from_file_location("stamp_generated_origin", PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _insert_task(
    connection: sa.Connection,
    *,
    task_id: UUID,
    user: str,
    org: str,
    name: str,
    version: int,
    digest: str,
    forked_from: str | None = None,
    state: str = "draft",
    visibility: str = "private",
) -> None:
    """Write one task row with the production's required fields."""
    connection.execute(
        TASK,
        {
            "task": task_id,
            "user": user,
            "org": org,
            "name": name,
            "version": version,
            "digest": digest,
            "forked_from": forked_from,
            "state": state,
            "visibility": visibility,
            "title": name,
        },
    )


def test_stamp_preserves_origin_writes_asks_and_downgrade(
    database_url: str,
) -> None:
    """Stamp every origin without asks, then retain old writes and guards."""
    with temporary_migrated_database(database_url, purpose="generated-origin") as url:
        _exercise_origin_cutover(url)


def _exercise_origin_cutover(migrated_database: str) -> None:
    """Run the cutover, writer, and rollback checks in an isolated database."""
    migration = _migration()
    assert migration.revision == REVISION
    assert migration.down_revision == PARENT
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    user = f"generated-origin-{uuid4()}"
    source, generation = uuid4(), uuid4()
    generation_job, parent_run, ordinary_run = uuid4(), uuid4(), uuid4()
    unapproved, approved, approved_successor, ordinary = (uuid4() for _ in range(4))
    inserted, linked, invalid_link = uuid4(), uuid4(), uuid4()
    digests = {
        task_id: "sha256:" + char * 64
        for task_id, char in (
            (unapproved, "a"),
            (approved, "b"),
            (approved_successor, "c"),
            (ordinary, "d"),
            (inserted, "e"),
            (linked, "f"),
            (invalid_link, "9"),
        )
    }
    run_list_count = sa.text("SELECT count(*) FROM run_list_asks")
    insert_job = sa.text(
        "INSERT INTO job_submissions (job_id, kind, submitted_by, task_id, status, "
        "environment, harbor_job_config, max_attempts) VALUES (:job, :kind, :user, "
        ":task, CAST('failed' AS run_status), 'docker', '{}'::jsonb, 1)"
    )
    origin_row = sa.text(
        "INSERT INTO skill2env_task_origins (task_id, digest, generation_id, "
        "source_task_id, security_approved_at) VALUES (:task, :digest, :generation, "
        ":source_task, CASE WHEN :approved THEN now() ELSE NULL END)"
    )

    try:
        command.downgrade(config, PARENT)
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES (:u, 'contributor')"),
                {"u": user},
            )
            for task_id, name, digest in (
                (unapproved, "held", digests[unapproved]),
                (approved, "approved", digests[approved]),
                (approved_successor, "approved-successor", digests[approved_successor]),
                (ordinary, "ordinary", digests[ordinary]),
            ):
                _insert_task(
                    connection,
                    task_id=task_id,
                    user=user,
                    org=f"generated-origin-{task_id}",
                    name=name,
                    version=1,
                    digest=digest,
                )
            for job_id, task_id, kind in (
                (generation_job, None, "skill2env_generate"),
                (parent_run, approved, "harbor_run"),
                (ordinary_run, ordinary, "harbor_run"),
            ):
                connection.execute(
                    insert_job,
                    {"job": job_id, "kind": kind, "user": user, "task": task_id},
                )
            connection.execute(
                sa.text(
                    "INSERT INTO skill2env_sources (source_id, owner_id, "
                    "manifest_digest, snapshot) VALUES (:source, :user, :digest, "
                    "'{}'::jsonb)"
                ),
                {"source": source, "user": user, "digest": "sha256:" + "1" * 64},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO skill2env_generations (generation_id, job_id, "
                    "source_id, owner_id, idempotency_key, options, stage) VALUES "
                    "(:generation, :job, :source, :user, :key, '{}'::jsonb, "
                    "'completed')"
                ),
                {
                    "generation": generation,
                    "job": generation_job,
                    "source": source,
                    "user": user,
                    "key": str(generation),
                },
            )
            for task_id, source_task, is_approved in (
                (unapproved, None, False),
                (approved, None, True),
                (approved_successor, ordinary, True),
            ):
                connection.execute(
                    origin_row,
                    {
                        "task": task_id,
                        "digest": digests[task_id],
                        "generation": generation,
                        "source_task": source_task,
                        "approved": is_approved,
                    },
                )
            connection.execute(
                sa.text(
                    "INSERT INTO skill2env_share_requests (owner_id, task_id, digest) "
                    "VALUES (:user, :task, :digest)"
                ),
                {"user": user, "task": unapproved, "digest": digests[unapproved]},
            )
            before_stamp = connection.scalar(run_list_count)

        command.upgrade(config, REVISION)
        with engine.connect() as connection:
            assert connection.scalar(run_list_count) == before_stamp
            assert connection.execute(
                sa.text(
                    "SELECT task_id, generated_origin FROM tasks "
                    "WHERE task_id = ANY(:tasks) ORDER BY task_id"
                ),
                {"tasks": [unapproved, approved, approved_successor, ordinary]},
            ).all() == sorted(
                [
                    (unapproved, "unapproved"),
                    (approved, "approved"),
                    (approved_successor, "approved"),
                    (ordinary, None),
                ]
            )
            assert (
                connection.scalar(
                    sa.text("SELECT count(*) FROM skill2env_task_origins")
                )
                == 3
            )
            assert set(
                connection.scalars(
                    sa.text(
                        "SELECT to_regclass('public.' || name)::text FROM "
                        "unnest(CAST(:tables AS text[])) AS names(name)"
                    ),
                    {"tables": list(TABLES)},
                )
            ) == set(TABLES)
            assert connection.execute(
                sa.text(
                    "SELECT (SELECT count(*) FROM skill2env_sources), "
                    "(SELECT count(*) FROM skill2env_generations), "
                    "(SELECT count(*) FROM skill2env_task_origins), "
                    "(SELECT count(*) FROM skill2env_share_requests)"
                )
            ).one() == (1, 1, 3, 1)
            assert (
                connection.scalar(
                    sa.text(
                        "SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal "
                        "AND tgname = 'trg_skill2env_task' "
                        "AND tgrelid = 'tasks'::regclass"
                    )
                )
                == 1
            )

        with engine.begin() as connection:
            ask_transaction = connection.scalar(
                sa.text("SELECT pg_current_xact_id()::text::bigint")
            )
            _insert_task(
                connection,
                task_id=inserted,
                user=user,
                org=f"generated-origin-{approved}",
                name="approved",
                version=2,
                digest=digests[inserted],
                forked_from=digests[approved],
            )
            assert connection.execute(
                sa.text(
                    "SELECT task_id, generated_origin, visibility::text, state::text "
                    "FROM tasks WHERE task_id = :task"
                ),
                {"task": inserted},
            ).one() == (inserted, "unapproved", "private", "draft")
            assert connection.execute(
                sa.text(
                    "SELECT generation_id, source_task_id, security_approved_at "
                    "FROM skill2env_task_origins WHERE task_id = :task"
                ),
                {"task": inserted},
            ).one() == (generation, approved, None)
            asked = list(
                connection.scalars(
                    sa.text("SELECT job_id FROM run_list_asks WHERE asked_in = :xid"),
                    {"xid": ask_transaction},
                )
            )
            assert asked.count(parent_run) == 1
            assert ordinary_run not in asked

        with engine.begin() as connection:
            _insert_task(
                connection,
                task_id=linked,
                user=user,
                org="generated-origin-linked",
                name="linked-successor",
                version=1,
                digest=digests[linked],
            )
            connection.execute(
                sa.text(
                    "UPDATE tasks SET superseded_by_task_id = :successor "
                    "WHERE task_id = :parent"
                ),
                {"successor": linked, "parent": unapproved},
            )
            assert connection.execute(
                sa.text(
                    "SELECT task_id, generated_origin, visibility::text, state::text "
                    "FROM tasks WHERE task_id = :task"
                ),
                {"task": linked},
            ).one() == (linked, "unapproved", "private", "draft")
            assert connection.execute(
                sa.text(
                    "SELECT generation_id, source_task_id, security_approved_at "
                    "FROM skill2env_task_origins WHERE task_id = :task"
                ),
                {"task": linked},
            ).one() == (generation, unapproved, None)
            connection.execute(
                sa.text(
                    "UPDATE tasks SET superseded_by_task_id = :successor "
                    "WHERE task_id = :parent"
                ),
                {"successor": approved_successor, "parent": approved},
            )
            assert (
                connection.execute(
                    sa.text("SELECT generated_origin FROM tasks WHERE task_id = :task"),
                    {"task": approved_successor},
                ).scalar_one()
                == "approved"
            )
            assert connection.execute(
                sa.text(
                    "SELECT generation_id, source_task_id, "
                    "security_approved_at IS NOT NULL "
                    "FROM skill2env_task_origins WHERE task_id = :task"
                ),
                {"task": approved_successor},
            ).one() == (generation, ordinary, True)
            _insert_task(
                connection,
                task_id=invalid_link,
                user=user,
                org="generated-origin-invalid-link",
                name="accepted-successor",
                version=1,
                digest=digests[invalid_link],
                state="accepted",
            )

        with (
            pytest.raises(sa.exc.DBAPIError, match="security approval") as refused,
            engine.begin() as connection,
        ):
            connection.execute(
                sa.text(
                    "UPDATE tasks SET superseded_by_task_id = :successor "
                    "WHERE task_id = :parent"
                ),
                {"successor": invalid_link, "parent": unapproved},
            )
        assert getattr(refused.value.orig, "sqlstate", None) == "P0001"

        with (
            pytest.raises(sa.exc.DBAPIError, match="security approval") as refused,
            engine.begin() as connection,
        ):
            _insert_task(
                connection,
                task_id=uuid4(),
                user=user,
                org="generated-origin-public",
                name="invalid-public-successor",
                version=1,
                digest="sha256:" + uuid4().hex * 2,
                forked_from=digests[approved],
                state="accepted",
            )
        assert getattr(refused.value.orig, "sqlstate", None) == "P0001"

        command.downgrade(config, PARENT)
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text(
                        "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND table_name = 'tasks' "
                        "AND column_name = 'generated_origin')"
                    )
                )
                is False
            )
            guard = connection.scalar(
                sa.text(
                    "SELECT pg_get_functiondef('guard_skill2env_task()'::regprocedure)"
                )
            )
            assert "security_approved_at IS NULL" in guard
            assert "generated_origin" not in guard

        with (
            pytest.raises(sa.exc.DBAPIError, match="security approval") as refused,
            engine.begin() as connection,
        ):
            connection.execute(
                sa.text("UPDATE tasks SET state = 'accepted' WHERE task_id = :task"),
                {"task": unapproved},
            )
        assert getattr(refused.value.orig, "sqlstate", None) == "P0001"
    finally:
        engine.dispose()
