"""An event's issue and how its run ended, so an intake can tell what was done."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b7e3a91c4d20"
down_revision = "e8b4d17f3a26"
branch_labels = None
depends_on = None

# Alert triage is the only plugin with events: earlier runs get the key it now sets.
_BACKFILL = r"""
UPDATE analysis_events
SET issue = CASE
    WHEN verdict->>'source' = 'gcp' AND verdict->>'subject' ~ '^\[[^]]*\]\s*.+'
        THEN 'gcp:' || regexp_replace(verdict->>'subject', '^\[[^]]*\]\s*', '')
    WHEN verdict->>'source_ref' IS NOT NULL
        THEN (verdict->>'source') || ':' || (verdict->>'source_ref')
END
WHERE plugin = 'alert-triage'
"""


def upgrade() -> None:
    """Add the two columns, fill the issue of the runs already recorded, index it."""
    op.add_column("analysis_events", sa.Column("issue", sa.Text(), nullable=True))
    op.add_column(
        "analysis_events",
        sa.Column("outcome", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.execute(_BACKFILL)
    op.create_index(
        "ix_analysis_events_plugin_issue", "analysis_events", ["plugin", "issue"]
    )


def downgrade() -> None:
    """Drop the index and the two columns."""
    op.drop_index("ix_analysis_events_plugin_issue", table_name="analysis_events")
    op.drop_column("analysis_events", "outcome")
    op.drop_column("analysis_events", "issue")
