"""Store owner-only per-attempt compute usage views for Zero drill-down reads."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "e8c4b1f92a61"
down_revision = "c6e2f8a19b4d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the per-attempt projection table and enqueue a backfill rebuild."""
    op.create_table(
        "compute_usage_attempt_views",
        sa.Column("attempt_id", sa.Uuid(), primary_key=True),
        sa.Column("month", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("feature", sa.Text(), nullable=False),
        sa.Column("started_at_key", sa.Text(), nullable=False),
        sa.Column("attempt_key", sa.Text(), nullable=False),
        sa.Column("has_estimate", sa.Boolean(), nullable=False),
        sa.Column("estimate_cents", sa.BigInteger(), nullable=False),
        sa.Column("has_billed", sa.Boolean(), nullable=False),
        sa.Column("billed_cents", sa.BigInteger(), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("document", JSONB(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("owner_key", sa.Text(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_compute_usage_attempt_views_month_user",
        "compute_usage_attempt_views",
        ["month", "user_id", "started_at_key", "attempt_key"],
    )
    op.create_index(
        "ix_compute_usage_attempt_views_month_user_feature",
        "compute_usage_attempt_views",
        ["month", "user_id", "feature", "started_at_key", "attempt_key"],
    )
    # Backfill existing v1 months with user_features and per-attempt rows on deploy.
    op.execute("INSERT INTO compute_usage_view_asks (month) VALUES (NULL)")


def downgrade() -> None:
    """Drop the per-attempt projection table and its indexes."""
    op.drop_index(
        "ix_compute_usage_attempt_views_month_user_feature",
        table_name="compute_usage_attempt_views",
    )
    op.drop_index(
        "ix_compute_usage_attempt_views_month_user",
        table_name="compute_usage_attempt_views",
    )
    op.drop_table("compute_usage_attempt_views")
