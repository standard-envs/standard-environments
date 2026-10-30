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
#: The columns `ge_worker.phases.phase_of` decides a job's next step from.
JOB_PHASE_COLUMNS = (
    "status",
    "cancel_requested_at",
    "terminal_status",
    "external_ref",
    "available_at",
    "wait_reason",
)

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
    """Add the look and due columns with their due-row indexes, and the job trigger."""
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
    op.add_column(
        "job_submissions",
        sa.Column("placement_held_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_job_submissions_placement_held_at",
        "job_submissions",
        ["placement_held_at"],
        postgresql_where=sa.text("placement_held_at IS NOT NULL"),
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


def downgrade() -> None:
    """Drop the trigger, its function, the indexes and the columns."""
    op.execute("DROP TRIGGER job_submissions_look_at ON job_submissions")
    op.execute("DROP FUNCTION mark_look_at()")
    op.drop_index(
        "ix_job_submissions_placement_held_at", table_name="job_submissions"
    )
    op.drop_column("job_submissions", "placement_held_at")
    for table in OWNER_DUE_TABLES:
        op.drop_index(f"ix_{table}_due_at", table_name=table)
        op.drop_column(table, "due_at")
    for table in TABLES:
        op.drop_index(f"ix_{table}_look_at", table_name=table)
        op.drop_column(table, "look_at")
