"""Separate human-preference tasks from quality scores and retain output comments."""

import sqlalchemy as sa
from alembic import op

revision = "c49a72e8bd10"
down_revision = "b6e2d8f4a1c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Freeze each task's evaluation mode and add artifact-bound comments."""
    op.add_column(
        "tasks",
        sa.Column(
            "evaluation_mode", sa.Text(), server_default="scored", nullable=False
        ),
    )
    op.create_check_constraint(
        op.f("ck_tasks_evaluation_mode"),
        "tasks",
        "evaluation_mode IN ('scored', 'human_preference')",
    )
    op.execute("""
        CREATE FUNCTION guard_task_evaluation_mode() RETURNS trigger AS $$
        BEGIN
            IF NEW.evaluation_mode IS DISTINCT FROM OLD.evaluation_mode THEN
                RAISE EXCEPTION 'task evaluation mode is immutable';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER trg_tasks_evaluation_mode
        BEFORE UPDATE OF evaluation_mode ON tasks
        FOR EACH ROW EXECUTE FUNCTION guard_task_evaluation_mode();
    """)
    op.create_table(
        "trial_artifact_comments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("artifact_name", sa.Text(), nullable=False),
        sa.Column("archive_name", sa.Text(), nullable=True),
        sa.Column("artifact_sha256", sa.Text(), nullable=False),
        sa.Column("change_id", sa.Text(), nullable=True),
        sa.Column("user_id", sa.Text(), sa.ForeignKey("users.user_id"), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_trial_artifact_comments_trial_digest_created",
        "trial_artifact_comments",
        ["trial_id", "artifact_sha256", "created_at"],
    )


def downgrade() -> None:
    """Remove output comments and the task evaluation-mode contract."""
    op.drop_table("trial_artifact_comments")
    op.execute("DROP TRIGGER trg_tasks_evaluation_mode ON tasks")
    op.execute("DROP FUNCTION guard_task_evaluation_mode()")
    op.drop_constraint(op.f("ck_tasks_evaluation_mode"), "tasks", type_="check")
    op.drop_column("tasks", "evaluation_mode")
