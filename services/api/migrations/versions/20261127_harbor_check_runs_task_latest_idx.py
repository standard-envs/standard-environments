"""Index harbor_check_runs for latest-run lookup per task in sweep scans."""

import sqlalchemy as sa
from alembic import op

revision = "f3c8a1e47b09"
down_revision = "d4b7e2a19c03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Support lateral latest-run lookup ordered by active, created_at, job_id."""
    op.create_index(
        "ix_harbor_check_runs_task_latest",
        "harbor_check_runs",
        [
            "task_id",
            sa.desc("active"),
            sa.desc("created_at"),
            sa.desc("job_id"),
        ],
        postgresql_where=sa.text("draft_revision_id IS NULL"),
    )


def downgrade() -> None:
    """Drop the latest-run lookup index on harbor_check_runs."""
    op.drop_index(
        "ix_harbor_check_runs_task_latest",
        table_name="harbor_check_runs",
    )
