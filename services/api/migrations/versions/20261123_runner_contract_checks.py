"""Store runner contract probe claims and verdicts for selected policies."""

import sqlalchemy as sa
from alembic import op

revision = "e4a82b6c1d70"
down_revision = "7f2b9c4e1a60"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create one runner contract check row per deployment lane."""
    op.create_table(
        "runner_contract_checks",
        sa.Column("deployment", sa.Text(), primary_key=True),
        sa.Column("environment", sa.Text(), primary_key=True),
        sa.Column("preparation_identity", sa.Text(), nullable=False),
        sa.Column("policy_updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("probe_id", sa.Uuid(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("digest", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["deployment", "environment"],
            [
                "runner_preparation_policies.deployment",
                "runner_preparation_policies.environment",
            ],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "(checked_at IS NOT NULL) = (digest IS NOT NULL OR reason IS NOT NULL)",
            name="verdict_matches_completion",
        ),
    )


def downgrade() -> None:
    """Drop the runner contract check rows."""
    op.drop_table("runner_contract_checks")
