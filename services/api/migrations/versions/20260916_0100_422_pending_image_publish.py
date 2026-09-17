"""Hold a job on the image publish it started instead of failing it (422)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "2a95a45b90ec"
down_revision: str | Sequence[str] | None = "e4f1a7c2b9d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "job_submissions", sa.Column("pending_image_publish_workflow_id", sa.Text())
    )
    op.add_column(
        "job_submissions", sa.Column("pending_image_publish_run_id", sa.Text())
    )
    op.add_column(
        "job_submissions", sa.Column("pending_image_publish_dataset", sa.Text())
    )
    op.add_column(
        "job_submissions",
        sa.Column("pending_image_publish_deadline_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_column("job_submissions", "pending_image_publish_deadline_at")
    op.drop_column("job_submissions", "pending_image_publish_dataset")
    op.drop_column("job_submissions", "pending_image_publish_run_id")
    op.drop_column("job_submissions", "pending_image_publish_workflow_id")
