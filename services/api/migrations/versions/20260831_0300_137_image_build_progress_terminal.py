"""Persist completion of terminal image-build progress publication."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "137a1b2c3d4e"
down_revision: str | Sequence[str] | None = "159a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "job_submissions",
        sa.Column(
            "image_build_progress_terminalized_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_job_submissions_image_build_progress_pending",
        "job_submissions",
        ["available_at", "finished_at", "job_id"],
        unique=False,
        postgresql_where=sa.text(
            "kind = 'image_build' AND status IN "
            "('succeeded', 'failed', 'cancelled') AND output_dir IS NOT NULL "
            "AND image_build_progress_terminalized_at IS NULL"
        ),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_job_submissions_image_build_progress_pending",
        table_name="job_submissions",
    )
    op.drop_column("job_submissions", "image_build_progress_terminalized_at")
