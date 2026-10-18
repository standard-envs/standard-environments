"""Record the trials a row-scoped jobs analysis reads."""

import sqlalchemy as sa
from alembic import op

revision = "e7a3c91f5b20"
down_revision = "d58b9e4c2a71"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add `analysis_trials`, the trial set of a row-scoped jobs analysis."""
    op.create_table(
        "analysis_trials",
        sa.Column(
            "analysis_id",
            sa.Uuid(),
            sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
    op.create_index("ix_analysis_trials_trial", "analysis_trials", ["trial_id"])


def downgrade() -> None:
    """Drop the trial sets; those analyses then read as whole-jobs analyses."""
    op.drop_index("ix_analysis_trials_trial", table_name="analysis_trials")
    op.drop_table("analysis_trials")
