"""Keep the source-agent outcome on new grading replacements."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "8c2f7a19d0e3"
down_revision = "9a3c7e51d2f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add nullable provenance without backfilling existing jobs."""
    op.add_column(
        "job_submissions",
        sa.Column("source_agent_provenance", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    """Remove the provenance column."""
    op.drop_column("job_submissions", "source_agent_provenance")
