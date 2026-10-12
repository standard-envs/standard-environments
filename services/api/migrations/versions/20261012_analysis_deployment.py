"""The deployment that launched a plugin analysis: only that stack's worker starts it,
as `job_submissions.deployment` scopes jobs; NULL until a worker claims it."""

import sqlalchemy as sa
from alembic import op

revision = "c4e8a1f6d203"
down_revision = "a21c78de903f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add `analyses.deployment`, empty on earlier rows and on rows an older API writes
    while this migration runs ahead of its deploy; the first worker to see one claims it."""
    op.add_column("analyses", sa.Column("deployment", sa.Text(), nullable=True))


def downgrade() -> None:
    """Drop `analyses.deployment`."""
    op.drop_column("analyses", "deployment")
