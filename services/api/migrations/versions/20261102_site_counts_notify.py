"""Site counts: catalog writes only notify; the API recounts off the commit path."""

from alembic import op

revision = "453d5f70e2e0"
down_revision = "e4a9c7d21f58"
branch_labels = None
depends_on = None

#: Postgres delivers this at commit and folds repeats inside one transaction into one.
_NOTIFY = """
CREATE OR REPLACE FUNCTION mark_site_counts_stale() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('site_counts', '');
    RETURN NULL;
END;
$$;
"""

#: No lock: one API recounts, and a count that lags a burst is fine.
_REFRESH = """
CREATE FUNCTION refresh_site_counts() RETURNS boolean LANGUAGE plpgsql AS $$
BEGIN
    UPDATE site_counts AS s SET
        benchmarks = c.benchmarks, tasks = c.tasks, updated_at = now()
    FROM (
        SELECT
            (SELECT count(DISTINCT name) FROM canonical_dataset_publications)
                AS benchmarks,
            (
                SELECT count(DISTINCT t.task_id)
                FROM canonical_dataset_tasks m
                JOIN tasks t ON t.task_id = m.task_id AND t.digest = m.task_digest
                WHERE t.visibility = 'benchmark'
                  AND m.dataset_id IN (
                      SELECT DISTINCT ON (name) dataset_id
                      FROM canonical_dataset_publications
                      ORDER BY name, created_at DESC, dataset_id DESC
                  )
            ) AS tasks
    ) AS c
    WHERE (s.benchmarks, s.tasks) IS DISTINCT FROM (c.benchmarks, c.tasks);
    RETURN FOUND;
END;
$$;
"""

_OLD_MARK = """
CREATE OR REPLACE FUNCTION mark_site_counts_stale() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO site_counts_pending (txid) VALUES (txid_current())
    ON CONFLICT DO NOTHING;
    RETURN NULL;
END;
$$;
"""

_OLD_REFRESH = """
CREATE FUNCTION refresh_site_counts() RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('ge.site_counts'));
    UPDATE site_counts SET
        benchmarks = (
            SELECT count(DISTINCT name) FROM canonical_dataset_publications
        ),
        tasks = (
            SELECT count(DISTINCT t.task_id)
            FROM canonical_dataset_tasks m
            JOIN tasks t ON t.task_id = m.task_id AND t.digest = m.task_digest
            WHERE t.visibility = 'benchmark'
              AND m.dataset_id IN (
                  SELECT DISTINCT ON (name) dataset_id
                  FROM canonical_dataset_publications
                  ORDER BY name, created_at DESC, dataset_id DESC
              )
        ),
        updated_at = now();
END;
$$;
"""

_OLD_RECOUNT = """
CREATE FUNCTION recount_site_counts() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM site_counts_pending WHERE txid = NEW.txid;
    PERFORM refresh_site_counts();
    RETURN NULL;
END;
$$;
"""


def upgrade() -> None:
    """Drop the commit-time recount and its lock; the triggers now only notify."""
    op.execute("DROP TRIGGER site_counts_recount ON site_counts_pending")
    op.execute("DROP FUNCTION recount_site_counts()")
    op.execute(_NOTIFY)
    op.drop_table("site_counts_pending")
    op.execute("DROP FUNCTION refresh_site_counts()")
    op.execute(_REFRESH)


def downgrade() -> None:
    """Restore the deferred recount at commit under its advisory lock."""
    op.execute("CREATE TABLE site_counts_pending (txid BIGINT NOT NULL PRIMARY KEY)")
    op.execute("DROP FUNCTION refresh_site_counts()")
    op.execute(_OLD_REFRESH)
    op.execute(_OLD_MARK)
    op.execute(_OLD_RECOUNT)
    op.execute(
        """CREATE CONSTRAINT TRIGGER site_counts_recount
           AFTER INSERT ON site_counts_pending DEFERRABLE INITIALLY DEFERRED
           FOR EACH ROW EXECUTE FUNCTION recount_site_counts()"""
    )
    op.execute("SELECT refresh_site_counts()")
