"""Each workflow-driven row carries when its workflow must next look at it."""

import sqlalchemy as sa
from alembic import op

revision = "5e2b8c1f9a47"
down_revision = "b3f0d82c4e19"
branch_labels = None
depends_on = None

TABLES = ("job_submissions", "analyses", "task_qa_sessions")
#: The owning workflow's own next due time; only the owner writes it, so a waker
#: clearing `look_at` can never erase it.
OWNER_DUE_TABLES = ("job_submissions",)
#: Since when a row waits on what sends no event (zone capacity, a registry or Temporal
#: coming back); the oldest of each group is the one row a batched pass retries.
HELD_COLUMNS = ("placement_held_at", "runner_image_held_at")
#: The columns `ge_worker.phases.phase_of` decides a job's next step from.
JOB_PHASE_COLUMNS = (
    "status",
    "cancel_requested_at",
    "terminal_status",
    "external_ref",
    "available_at",
    "wait_reason",
)

#: Each workflow table's own trigger: its key, and the columns its workflow acts on.
ROW_TRIGGERS = (
    ("analyses", "analysis_id", ("status",)),
    ("task_qa_sessions", "session_id", ("status", "generation")),
)

#: A source analysis that changes status wakes the comparisons that list it.
MARK_COMPARISONS = """
CREATE OR REPLACE FUNCTION mark_comparisons_look_at() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
 UPDATE analyses SET look_at = now()
 WHERE analysis_id IN (
  SELECT analysis_id FROM analysis_sources WHERE source_analysis_id = NEW.analysis_id
 );
 RETURN NULL;
END $$
"""

MARK_LOOK_AT = """
CREATE OR REPLACE FUNCTION mark_look_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 -- The owning workflow's own writes mark their transaction and need no look.
 IF current_setting('ge.look_owner', true) IS DISTINCT FROM to_jsonb(NEW) ->> TG_ARGV[0]
 THEN
  NEW.look_at := now();
 END IF;
 RETURN NEW;
END $$
"""


def upgrade() -> None:
    """Add the look and due columns with their due-row indexes, and each table's
    trigger."""
    for table in TABLES:
        op.add_column(
            table, sa.Column("look_at", sa.DateTime(timezone=True), nullable=True)
        )
        op.create_index(
            f"ix_{table}_look_at",
            table,
            ["look_at"],
            postgresql_where=sa.text("look_at IS NOT NULL"),
        )
    for table in OWNER_DUE_TABLES:
        op.add_column(
            table, sa.Column("due_at", sa.DateTime(timezone=True), nullable=True)
        )
        op.create_index(
            f"ix_{table}_due_at",
            table,
            ["due_at"],
            postgresql_where=sa.text("due_at IS NOT NULL"),
        )
    for column in HELD_COLUMNS:
        op.add_column(
            "job_submissions",
            sa.Column(column, sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index(
            f"ix_job_submissions_{column}",
            "job_submissions",
            [column],
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )
    op.execute(MARK_LOOK_AT)
    columns = ", ".join(JOB_PHASE_COLUMNS)
    old = ", ".join(f"OLD.{c}" for c in JOB_PHASE_COLUMNS)
    new = ", ".join(f"NEW.{c}" for c in JOB_PHASE_COLUMNS)
    op.execute(
        f"CREATE TRIGGER job_submissions_look_at BEFORE UPDATE OF {columns} "
        f"ON job_submissions FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new})) "
        "EXECUTE FUNCTION mark_look_at('job_id')"
    )
    for table, key, watched in ROW_TRIGGERS:
        columns = ", ".join(watched)
        old = ", ".join(f"OLD.{c}" for c in watched)
        new = ", ".join(f"NEW.{c}" for c in watched)
        op.execute(
            f"CREATE TRIGGER {table}_look_at BEFORE UPDATE OF {columns} ON {table} "
            f"FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new})) "
            f"EXECUTE FUNCTION mark_look_at('{key}')"
        )
    op.execute(MARK_COMPARISONS)
    op.execute(
        "CREATE TRIGGER analyses_sources_look_at AFTER UPDATE OF status ON analyses "
        "FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status) "
        "EXECUTE FUNCTION mark_comparisons_look_at()"
    )


def downgrade() -> None:
    """Drop the trigger, its function, the indexes and the columns."""
    op.execute("DROP TRIGGER analyses_sources_look_at ON analyses")
    op.execute("DROP FUNCTION mark_comparisons_look_at()")
    for table, _key, _watched in ROW_TRIGGERS:
        op.execute(f"DROP TRIGGER {table}_look_at ON {table}")
    op.execute("DROP TRIGGER job_submissions_look_at ON job_submissions")
    op.execute("DROP FUNCTION mark_look_at()")
    for column in HELD_COLUMNS:
        op.drop_index(f"ix_job_submissions_{column}", table_name="job_submissions")
        op.drop_column("job_submissions", column)
    for table in OWNER_DUE_TABLES:
        op.drop_index(f"ix_{table}_due_at", table_name=table)
        op.drop_column(table, "due_at")
    for table in TABLES:
        op.drop_index(f"ix_{table}_look_at", table_name=table)
        op.drop_column(table, "look_at")
