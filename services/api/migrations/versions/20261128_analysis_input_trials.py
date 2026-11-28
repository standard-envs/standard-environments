"""Record the trials each group, round or jobs report read, for its read check.
Revision ID: 7d3a5c19e8b2."""

import sqlalchemy as sa
from alembic import op

revision = "7d3a5c19e8b2"
down_revision = "e63b5d8c41a9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create `analysis_input_trials`; reports written before it keep no rows."""
    op.create_table(
        "analysis_input_trials",
        sa.Column(
            "analysis_id",
            sa.Uuid(),
            sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("trial_id", sa.Uuid(), primary_key=True),
    )
    op.create_index(
        "ix_analysis_input_trials_trial", "analysis_input_trials", ["trial_id"]
    )


def downgrade() -> None:
    """Drop the rows; every report is then checked against its target's members."""
    op.drop_index("ix_analysis_input_trials_trial", table_name="analysis_input_trials")
    op.drop_table("analysis_input_trials")
