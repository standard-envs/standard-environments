"""Keep a Batch grader's group Cancel across a Retry that reopens the group."""

import sqlalchemy as sa
from alembic import op

revision: str = "1c7f0a59e8b4"
down_revision: str | None = "4f8c2e19a7b3"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Add an optional grader-only intent to existing jobs."""
    op.add_column(
        "job_submissions",
        sa.Column(
            "batch_grader_cancel_requested_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )


def downgrade() -> None:
    """Remove the grader-only job intent."""
    op.drop_column("job_submissions", "batch_grader_cancel_requested_at")
