"""The deployment that launched a plugin analysis: only that stack's worker starts it,
as `job_submissions.deployment` scopes jobs."""

import sqlalchemy as sa
from alembic import op

revision = "c4e8a1f6d203"
down_revision = "a21c78de903f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add `analyses.deployment`; earlier rows take `local`, as earlier job rows did."""
    op.add_column(
        "analyses",
        sa.Column("deployment", sa.Text(), nullable=False, server_default="local"),
    )


def downgrade() -> None:
    """Drop `analyses.deployment`."""
    op.drop_column("analyses", "deployment")
