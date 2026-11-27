"""Record a group press's regrades that run on another task version beside the slot."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "7d41c0b9e2a6"
down_revision = "e59b6c2a174d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the press's off-slot regrade ids, empty for every earlier press."""
    op.add_column(
        "run_group_operator_retry_requests",
        sa.Column(
            "regraded_job_ids",
            ARRAY(sa.Uuid),
            nullable=False,
            server_default="{}",
        ),
    )


def downgrade() -> None:
    """Drop the off-slot regrade ids."""
    op.drop_column("run_group_operator_retry_requests", "regraded_job_ids")
