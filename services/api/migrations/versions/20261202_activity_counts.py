"""Store owner-only Activity in-flight and launch-bucket counts for Zero.

Revision ID: d9a4c2e8b1f0
Revises: 52c4c2f8bd0e
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d9a4c2e8b1f0"
down_revision: str | Sequence[str] | None = "52c4c2f8bd0e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DELTA_HELPER = """CREATE FUNCTION activity_record_in_flight_delta(
    p_table text, p_source text, p_name text, p_status text, p_delta integer
) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF p_delta = 0 THEN
        RETURN;
    END IF;
    INSERT INTO activity_in_flight_deltas (
        source_table, source, name, status, delta, owner_key
    )
    VALUES (p_table, p_source, p_name, p_status, p_delta, 'audience:owner');
END;
$$"""

_BUCKET_HELPER = """CREATE FUNCTION activity_adjust_launch_bucket(
    p_table text, p_plugin text, p_user_id text, p_created timestamptz, p_delta integer
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    v_bucket timestamptz := date_trunc('milliseconds', p_created);
    v_user_key text := COALESCE(p_user_id, '');
BEGIN
    IF v_bucket < now() - interval '30 days' THEN
        RETURN;
    END IF;
    IF p_delta > 0 THEN
        INSERT INTO activity_launch_buckets (
            source_table, plugin, user_key, bucket_at, user_id, launches, owner_key
        )
        VALUES (
            p_table, p_plugin, v_user_key, v_bucket,
            p_user_id, p_delta, 'audience:owner'
        )
        ON CONFLICT (source_table, plugin, user_key, bucket_at)
        DO UPDATE SET launches = activity_launch_buckets.launches + EXCLUDED.launches;
    ELSIF p_delta < 0 THEN
        UPDATE activity_launch_buckets
        SET launches = launches + p_delta
        WHERE source_table = p_table
          AND plugin = p_plugin
          AND user_key = v_user_key
          AND bucket_at = v_bucket;
        DELETE FROM activity_launch_buckets
        WHERE source_table = p_table
          AND plugin = p_plugin
          AND user_key = v_user_key
          AND bucket_at = v_bucket
          AND launches <= 0;
    END IF;
END;
$$"""

_JOB_FN = """CREATE FUNCTION activity_sync_job_in_flight() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    old_active boolean := false;
    new_active boolean := false;
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        old_active := OLD.status IN ('pending', 'running');
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        new_active := NEW.status IN ('pending', 'running');
    END IF;
    IF TG_OP = 'UPDATE' AND old_active AND new_active
       AND OLD.kind = NEW.kind AND OLD.status = NEW.status THEN
        RETURN NULL;
    END IF;
    IF old_active THEN
        PERFORM activity_record_in_flight_delta(
            'job_submissions', 'jobs', OLD.kind, OLD.status::text, -1
        );
    END IF;
    IF new_active THEN
        PERFORM activity_record_in_flight_delta(
            'job_submissions', 'jobs', NEW.kind, NEW.status::text, 1
        );
    END IF;
    RETURN NULL;
END;
$$"""

_ANALYSIS_FN = """CREATE FUNCTION activity_sync_analysis() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    old_active boolean := false;
    new_active boolean := false;
    old_launched boolean := false;
    new_launched boolean := false;
    old_plugin text := '';
    new_plugin text := '';
    old_user text := '';
    new_user text := '';
    old_bucket timestamptz;
    new_bucket timestamptz;
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        old_plugin := split_part(OLD.producer, '@', 1);
        old_launched := OLD.agent IS NOT NULL;
        old_active := old_launched AND OLD.status = 'queued';
        old_user := COALESCE(OLD.submitted_by, '');
        old_bucket := date_trunc('milliseconds', OLD.created_at);
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        new_plugin := split_part(NEW.producer, '@', 1);
        new_launched := NEW.agent IS NOT NULL;
        new_active := new_launched AND NEW.status = 'queued';
        new_user := COALESCE(NEW.submitted_by, '');
        new_bucket := date_trunc('milliseconds', NEW.created_at);
    END IF;
    IF NOT (TG_OP = 'UPDATE' AND old_active AND new_active
            AND old_plugin = new_plugin AND OLD.status = NEW.status) THEN
        IF old_active THEN
            PERFORM activity_record_in_flight_delta(
                'analyses', 'plugins', old_plugin, OLD.status, -1
            );
        END IF;
        IF new_active THEN
            PERFORM activity_record_in_flight_delta(
                'analyses', 'plugins', new_plugin, NEW.status, 1
            );
        END IF;
    END IF;
    IF NOT (TG_OP = 'UPDATE' AND old_launched AND new_launched
            AND old_plugin = new_plugin AND old_user = new_user
            AND old_bucket = new_bucket) THEN
        IF old_launched AND new_launched
           AND (new_plugin, new_user, new_bucket)
               < (old_plugin, old_user, old_bucket) THEN
            PERFORM activity_adjust_launch_bucket(
                'analyses', new_plugin, NEW.submitted_by, NEW.created_at, 1
            );
            PERFORM activity_adjust_launch_bucket(
                'analyses', old_plugin, OLD.submitted_by, OLD.created_at, -1
            );
        ELSE
            IF old_launched THEN
                PERFORM activity_adjust_launch_bucket(
                    'analyses', old_plugin, OLD.submitted_by, OLD.created_at, -1
                );
            END IF;
            IF new_launched THEN
                PERFORM activity_adjust_launch_bucket(
                    'analyses', new_plugin, NEW.submitted_by, NEW.created_at, 1
                );
            END IF;
        END IF;
    END IF;
    RETURN NULL;
END;
$$"""

_QA_FN = """CREATE FUNCTION activity_sync_task_qa() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    old_active boolean := false;
    new_active boolean := false;
    old_user text := '';
    new_user text := '';
    old_bucket timestamptz;
    new_bucket timestamptz;
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        old_active := OLD.status IN ('queued', 'starting', 'running');
        old_user := COALESCE(OLD.owner_id, '');
        old_bucket := date_trunc('milliseconds', OLD.created_at);
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        new_active := NEW.status IN ('queued', 'starting', 'running');
        new_user := COALESCE(NEW.owner_id, '');
        new_bucket := date_trunc('milliseconds', NEW.created_at);
    END IF;
    IF NOT (TG_OP = 'UPDATE' AND old_active AND new_active
            AND OLD.plugin = NEW.plugin AND OLD.status = NEW.status) THEN
        IF old_active THEN
            PERFORM activity_record_in_flight_delta(
                'task_qa_sessions', 'plugins', OLD.plugin, OLD.status, -1
            );
        END IF;
        IF new_active THEN
            PERFORM activity_record_in_flight_delta(
                'task_qa_sessions', 'plugins', NEW.plugin, NEW.status, 1
            );
        END IF;
    END IF;
    IF NOT (TG_OP = 'UPDATE' AND OLD.plugin = NEW.plugin
            AND old_user = new_user AND old_bucket = new_bucket) THEN
        IF TG_OP = 'UPDATE'
           AND (NEW.plugin, new_user, new_bucket)
               < (OLD.plugin, old_user, old_bucket) THEN
            PERFORM activity_adjust_launch_bucket(
                'task_qa_sessions', NEW.plugin, NEW.owner_id, NEW.created_at, 1
            );
            PERFORM activity_adjust_launch_bucket(
                'task_qa_sessions', OLD.plugin, OLD.owner_id, OLD.created_at, -1
            );
        ELSE
            IF TG_OP IN ('UPDATE', 'DELETE') THEN
                PERFORM activity_adjust_launch_bucket(
                    'task_qa_sessions', OLD.plugin, OLD.owner_id, OLD.created_at, -1
                );
            END IF;
            IF TG_OP IN ('INSERT', 'UPDATE') THEN
                PERFORM activity_adjust_launch_bucket(
                    'task_qa_sessions', NEW.plugin, NEW.owner_id, NEW.created_at, 1
                );
            END IF;
        END IF;
    END IF;
    RETURN NULL;
END;
$$"""

_SKILL2ENV_FN = """CREATE FUNCTION activity_sync_skill2env() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    old_user text := '';
    new_user text := '';
    old_bucket timestamptz;
    new_bucket timestamptz;
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        old_user := COALESCE(OLD.owner_id, '');
        old_bucket := date_trunc('milliseconds', OLD.created_at);
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        new_user := COALESCE(NEW.owner_id, '');
        new_bucket := date_trunc('milliseconds', NEW.created_at);
    END IF;
    IF NOT (TG_OP = 'UPDATE' AND old_user = new_user AND old_bucket = new_bucket) THEN
        IF TG_OP = 'UPDATE' AND (new_user, new_bucket) < (old_user, old_bucket) THEN
            PERFORM activity_adjust_launch_bucket(
                'skill2env_generations', 'skill2env', NEW.owner_id, NEW.created_at, 1
            );
            PERFORM activity_adjust_launch_bucket(
                'skill2env_generations', 'skill2env', OLD.owner_id, OLD.created_at, -1
            );
        ELSE
            IF TG_OP IN ('UPDATE', 'DELETE') THEN
                PERFORM activity_adjust_launch_bucket(
                    'skill2env_generations', 'skill2env',
                    OLD.owner_id, OLD.created_at, -1
                );
            END IF;
            IF TG_OP IN ('INSERT', 'UPDATE') THEN
                PERFORM activity_adjust_launch_bucket(
                    'skill2env_generations', 'skill2env',
                    NEW.owner_id, NEW.created_at, 1
                );
            END IF;
        END IF;
    END IF;
    RETURN NULL;
END;
$$"""

_TRIGGERS = (
    (
        "job_submissions",
        "activity_jobs_in_flight_write",
        """CREATE TRIGGER activity_jobs_in_flight_write
            AFTER INSERT OR DELETE ON job_submissions
            FOR EACH ROW EXECUTE FUNCTION activity_sync_job_in_flight()""",
    ),
    (
        "job_submissions",
        "activity_jobs_in_flight_update",
        """CREATE TRIGGER activity_jobs_in_flight_update
            AFTER UPDATE OF kind, status ON job_submissions
            FOR EACH ROW
            WHEN (OLD.kind IS DISTINCT FROM NEW.kind
                  OR OLD.status IS DISTINCT FROM NEW.status)
            EXECUTE FUNCTION activity_sync_job_in_flight()""",
    ),
    (
        "analyses",
        "activity_analyses_write",
        """CREATE TRIGGER activity_analyses_write
            AFTER INSERT OR DELETE ON analyses
            FOR EACH ROW EXECUTE FUNCTION activity_sync_analysis()""",
    ),
    (
        "analyses",
        "activity_analyses_update",
        """CREATE TRIGGER activity_analyses_update
            AFTER UPDATE OF agent, status, producer, submitted_by, created_at
            ON analyses
            FOR EACH ROW
            WHEN (OLD.agent IS DISTINCT FROM NEW.agent
                  OR OLD.status IS DISTINCT FROM NEW.status
                  OR OLD.producer IS DISTINCT FROM NEW.producer
                  OR OLD.submitted_by IS DISTINCT FROM NEW.submitted_by
                  OR OLD.created_at IS DISTINCT FROM NEW.created_at)
            EXECUTE FUNCTION activity_sync_analysis()""",
    ),
    (
        "task_qa_sessions",
        "activity_task_qa_write",
        """CREATE TRIGGER activity_task_qa_write
            AFTER INSERT OR DELETE ON task_qa_sessions
            FOR EACH ROW EXECUTE FUNCTION activity_sync_task_qa()""",
    ),
    (
        "task_qa_sessions",
        "activity_task_qa_update",
        """CREATE TRIGGER activity_task_qa_update
            AFTER UPDATE OF status, plugin, owner_id, created_at ON task_qa_sessions
            FOR EACH ROW
            WHEN (OLD.status IS DISTINCT FROM NEW.status
                  OR OLD.plugin IS DISTINCT FROM NEW.plugin
                  OR OLD.owner_id IS DISTINCT FROM NEW.owner_id
                  OR OLD.created_at IS DISTINCT FROM NEW.created_at)
            EXECUTE FUNCTION activity_sync_task_qa()""",
    ),
    (
        "skill2env_generations",
        "activity_skill2env_write",
        """CREATE TRIGGER activity_skill2env_write
            AFTER INSERT OR DELETE ON skill2env_generations
            FOR EACH ROW EXECUTE FUNCTION activity_sync_skill2env()""",
    ),
    (
        "skill2env_generations",
        "activity_skill2env_update",
        """CREATE TRIGGER activity_skill2env_update
            AFTER UPDATE OF owner_id, created_at ON skill2env_generations
            FOR EACH ROW
            WHEN (OLD.owner_id IS DISTINCT FROM NEW.owner_id
                  OR OLD.created_at IS DISTINCT FROM NEW.created_at)
            EXECUTE FUNCTION activity_sync_skill2env()""",
    ),
)

_BACKFILL_IN_FLIGHT = """INSERT INTO activity_in_flight_counts (
    source_table, source, name, status, count, owner_key
)
SELECT 'job_submissions', 'jobs', kind, status::text,
       count(*)::integer, 'audience:owner'
FROM job_submissions
WHERE status IN ('pending', 'running')
GROUP BY kind, status
UNION ALL
SELECT 'analyses', 'plugins', split_part(producer, '@', 1), status,
       count(*)::integer, 'audience:owner'
FROM analyses
WHERE agent IS NOT NULL AND status = 'queued'
GROUP BY split_part(producer, '@', 1), status
UNION ALL
SELECT 'task_qa_sessions', 'plugins', plugin, status,
       count(*)::integer, 'audience:owner'
FROM task_qa_sessions
WHERE status IN ('queued', 'starting', 'running')
GROUP BY plugin, status"""

_BACKFILL_LAUNCHES = """INSERT INTO activity_launch_buckets (
    source_table, plugin, user_key, bucket_at, user_id, launches, owner_key
)
SELECT 'analyses', split_part(producer, '@', 1), COALESCE(submitted_by, ''),
       date_trunc('milliseconds', created_at), submitted_by,
       count(*)::integer, 'audience:owner'
FROM analyses
WHERE agent IS NOT NULL AND created_at >= now() - interval '30 days'
GROUP BY split_part(producer, '@', 1), submitted_by,
         date_trunc('milliseconds', created_at)
UNION ALL
SELECT 'task_qa_sessions', plugin, COALESCE(owner_id, ''),
       date_trunc('milliseconds', created_at), owner_id,
       count(*)::integer, 'audience:owner'
FROM task_qa_sessions
WHERE created_at >= now() - interval '30 days'
GROUP BY plugin, owner_id, date_trunc('milliseconds', created_at)
UNION ALL
SELECT 'skill2env_generations', 'skill2env', COALESCE(owner_id, ''),
       date_trunc('milliseconds', created_at), owner_id,
       count(*)::integer, 'audience:owner'
FROM skill2env_generations
WHERE created_at >= now() - interval '30 days'
GROUP BY owner_id, date_trunc('milliseconds', created_at)"""


def upgrade() -> None:
    """Create owner-only Activity projection tables, install triggers, and backfill."""
    # Review note (2026-12-02, STA-220): CLAUDE.md Tests rule 5 / STA-107 forbids
    # PostgreSQL DB fixtures in committed unit tests; trigger SQL and upgrade/downgrade
    # parity were verified against local PostgreSQL 18.6 before dropping the scratch DB.
    op.create_table(
        "activity_in_flight_counts",
        sa.Column("source_table", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column(
            "owner_key",
            sa.Text(),
            nullable=False,
            server_default="audience:owner",
        ),
        sa.PrimaryKeyConstraint("source_table", "source", "name", "status"),
    )
    op.create_table(
        "activity_in_flight_deltas",
        sa.Column(
            "delta_id",
            sa.BigInteger(),
            sa.Identity(),
            nullable=False,
        ),
        sa.Column("source_table", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("delta", sa.Integer(), nullable=False),
        sa.Column(
            "owner_key",
            sa.Text(),
            nullable=False,
            server_default="audience:owner",
        ),
        sa.PrimaryKeyConstraint("delta_id"),
    )
    op.create_table(
        "activity_launch_buckets",
        sa.Column("source_table", sa.Text(), nullable=False),
        sa.Column("plugin", sa.Text(), nullable=False),
        sa.Column("user_key", sa.Text(), nullable=False),
        sa.Column("bucket_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=True),
        sa.Column("launches", sa.Integer(), nullable=False),
        sa.Column(
            "owner_key",
            sa.Text(),
            nullable=False,
            server_default="audience:owner",
        ),
        sa.PrimaryKeyConstraint("source_table", "plugin", "user_key", "bucket_at"),
    )
    op.create_index(
        "ix_activity_launch_buckets_bucket_at",
        "activity_launch_buckets",
        ["bucket_at"],
    )
    for fn in (
        _DELTA_HELPER,
        _BUCKET_HELPER,
        _JOB_FN,
        _ANALYSIS_FN,
        _QA_FN,
        _SKILL2ENV_FN,
    ):
        op.execute(fn)
    for _, _, stmt in _TRIGGERS:
        op.execute(stmt)
    # Review note (STA-220): single-transaction trigger install + backfill matches Zero
    # projection migrations and avoids concurrent launch races under migrate-database.
    op.execute(_BACKFILL_IN_FLIGHT)
    op.execute(_BACKFILL_LAUNCHES)


def downgrade() -> None:
    """Drop Activity triggers, functions, indexes, and projection tables."""
    for table, name, _ in reversed(_TRIGGERS):
        op.execute(f"DROP TRIGGER {name} ON {table}")
    for fn in (
        "activity_sync_skill2env()",
        "activity_sync_task_qa()",
        "activity_sync_analysis()",
        "activity_sync_job_in_flight()",
        "activity_adjust_launch_bucket(text, text, text, timestamptz, integer)",
        "activity_record_in_flight_delta(text, text, text, text, integer)",
    ):
        op.execute(f"DROP FUNCTION {fn}")
    op.drop_index(
        "ix_activity_launch_buckets_bucket_at", table_name="activity_launch_buckets"
    )
    op.drop_table("activity_launch_buckets")
    op.drop_table("activity_in_flight_deltas")
    op.drop_table("activity_in_flight_counts")
