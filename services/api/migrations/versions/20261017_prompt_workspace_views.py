"""Each user's ticked prompt files and bulk-edit tasks per benchmark."""

import sqlalchemy as sa
from alembic import op

revision = "c4d2f8a17e05"
down_revision = "b7e1a6c93f20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Keep the Prompts tab's ticks in the database instead of one browser."""
    op.create_table(
        "prompt_workspace_views",
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "benchmark_id",
            sa.Uuid(),
            sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "open_paths",
            sa.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "selected_task_ids",
            sa.ARRAY(sa.Uuid()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_prompt_workspace_views_benchmark_id",
        "prompt_workspace_views",
        ["benchmark_id"],
    )


def downgrade() -> None:
    """Drop the remembered ticks; they are view state, so nothing else needs them."""
    op.drop_table("prompt_workspace_views")
