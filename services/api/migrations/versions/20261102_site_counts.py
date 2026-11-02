"""Site counts: one row of public catalog counts the database keeps current."""

import sqlalchemy as sa
from alembic import op

revision = "c9a13826478a"
down_revision = "c5e81d7f2a64"
branch_labels = None
depends_on = None

#: Recounts under one lock and a fresh snapshot, so concurrent commits cannot
#: leave a stale count.
_REFRESH = """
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

#: A catalog write marks its transaction once; a deferred trigger recounts at commit.
_MARK = """
CREATE FUNCTION mark_site_counts_stale() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO site_counts_pending (txid) VALUES (txid_current())
    ON CONFLICT DO NOTHING;
    RETURN NULL;
END;
$$;
"""

_RECOUNT = """
CREATE FUNCTION recount_site_counts() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM site_counts_pending WHERE txid = NEW.txid;
    PERFORM refresh_site_counts();
    RETURN NULL;
END;
$$;
"""

_TRIGGERS = (
    """CREATE CONSTRAINT TRIGGER site_counts_recount
       AFTER INSERT ON site_counts_pending DEFERRABLE INITIALLY DEFERRED
       FOR EACH ROW EXECUTE FUNCTION recount_site_counts()""",
    """CREATE TRIGGER site_counts_publications
       AFTER INSERT OR DELETE OR UPDATE OF name, created_at OR TRUNCATE
       ON canonical_dataset_publications
       FOR EACH STATEMENT EXECUTE FUNCTION mark_site_counts_stale()""",
    """CREATE TRIGGER site_counts_members
       AFTER INSERT OR DELETE OR UPDATE OF dataset_id, task_id, task_digest OR TRUNCATE
       ON canonical_dataset_tasks
       FOR EACH STATEMENT EXECUTE FUNCTION mark_site_counts_stale()""",
    # Members pin (task_id, digest) with RESTRICT: only visibility moves a task.
    """CREATE TRIGGER site_counts_task_visibility AFTER UPDATE OF visibility ON tasks
       FOR EACH ROW WHEN (OLD.visibility = 'benchmark' OR NEW.visibility = 'benchmark')
       EXECUTE FUNCTION mark_site_counts_stale()""",
)


def upgrade() -> None:
    """Add the row and its triggers, then count once so the row starts true."""
    op.create_table(
        "site_counts",
        sa.Column("id", sa.Boolean(), primary_key=True, server_default=sa.true()),
        sa.Column("benchmarks", sa.Integer(), nullable=False),
        sa.Column("tasks", sa.Integer(), nullable=False),
        sa.Column("harnesses", sa.Integer(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("id", name="one_row"),
    )
    op.create_table(
        "site_counts_pending",
        sa.Column("txid", sa.BigInteger(), primary_key=True, autoincrement=False),
    )
    for statement in (_REFRESH, _MARK, _RECOUNT, *_TRIGGERS):
        op.execute(statement)
    op.execute("INSERT INTO site_counts (benchmarks, tasks) VALUES (0, 0)")
    op.execute("SELECT refresh_site_counts()")


def downgrade() -> None:
    """Drop the triggers, functions and tables."""
    op.execute("DROP TRIGGER site_counts_task_visibility ON tasks")
    op.execute("DROP TRIGGER site_counts_members ON canonical_dataset_tasks")
    op.execute(
        "DROP TRIGGER site_counts_publications ON canonical_dataset_publications"
    )
    op.drop_table("site_counts_pending")
    op.drop_table("site_counts")
    for function in (
        "recount_site_counts",
        "mark_site_counts_stale",
        "refresh_site_counts",
    ):
        op.execute(f"DROP FUNCTION {function}()")
