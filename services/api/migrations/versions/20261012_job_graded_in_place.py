"""Whether a gcpbatch job grades in place: its task cannot be regraded by Harbor."""

import sqlalchemy as sa
from alembic import op

revision = "e4b7c19a0d52"
down_revision = "7c2e4b9d1f30"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add `job_submissions.sandbox_graded_in_place`; earlier jobs ran two phases."""
    op.add_column(
        "job_submissions",
        sa.Column(
            "sandbox_graded_in_place",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    """Drop `job_submissions.sandbox_graded_in_place`."""
    op.drop_column("job_submissions", "sandbox_graded_in_place")
