"""Conversational sessions name their plugin and the benchmark a chat built."""

import sqlalchemy as sa
from alembic import op

revision = "3b7e1c94d2a6"
down_revision = "b8e4f1a7c3d6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Every existing session is a Task QA session."""
    op.add_column(
        "task_qa_sessions",
        sa.Column("plugin", sa.Text, nullable=False, server_default="task-qa"),
    )
    op.add_column(
        "task_qa_sessions",
        sa.Column(
            "built_benchmark_id",
            sa.Uuid,
            sa.ForeignKey(
                "custom_benchmarks.benchmark_id",
                name="fk_task_qa_sessions_built_benchmark_id",
                ondelete="SET NULL",
            ),
        ),
    )


def downgrade() -> None:
    """Remove both columns; a session then reads as Task QA again."""
    op.drop_column("task_qa_sessions", "built_benchmark_id")
    op.drop_column("task_qa_sessions", "plugin")
