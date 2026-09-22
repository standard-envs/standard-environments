"""Index recent Harbor runs by task.

Revision ID: 212a1b2c3d4e
Revises: 211a1b2c3d4e
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "212a1b2c3d4e"
down_revision: str | None = "211a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_job_submissions_task_recent_runs",
        "job_submissions",
        [
            "task_id",
            sa.text("submitted_at DESC NULLS LAST"),
            sa.text("job_id DESC"),
        ],
        unique=False,
        postgresql_where=sa.text("kind = 'harbor_run' AND purged_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_job_submissions_task_recent_runs",
        table_name="job_submissions",
    )
