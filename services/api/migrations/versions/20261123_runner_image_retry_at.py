"""Keep held runner-image retry authorization on the job row."""

import sqlalchemy as sa
from alembic import op

revision: str = "7f2b9c4e1a60"
down_revision: str | None = "86641f090fe7"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Add an optional retry time without changing existing held jobs."""
    op.add_column(
        "job_submissions",
        sa.Column("runner_image_retry_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Remove the runner-image recovery retry time."""
    op.drop_column("job_submissions", "runner_image_retry_at")
