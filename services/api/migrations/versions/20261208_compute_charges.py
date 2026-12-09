"""Add the charge tables: what accounts are charged, with nothing of our cost."""

import sqlalchemy as sa
from alembic import op

revision = "8f3a6d1c50e7"
down_revision = "e1a7c4b8f903"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create both tables; the worker's next start fills them, as it rewrites views."""
    op.create_table(
        "compute_charge_totals",
        sa.Column("month", sa.Text(), primary_key=True),
        sa.Column("organization_id", sa.Text(), primary_key=True),
        sa.Column("user_id", sa.Text(), primary_key=True),
        sa.Column("feature", sa.Text(), primary_key=True),
        sa.Column("charge_cents", sa.BigInteger(), nullable=False),
        sa.Column("runs", sa.Integer(), nullable=False),
        sa.Column("running", sa.Integer(), nullable=False),
    )
    op.create_index(
        "ix_compute_charge_totals_user", "compute_charge_totals", ["user_id"]
    )
    op.create_index(
        "ix_compute_charge_totals_organization",
        "compute_charge_totals",
        ["organization_id"],
    )
    op.create_table(
        "compute_charges",
        sa.Column("month", sa.Text(), primary_key=True),
        sa.Column("organization_id", sa.Text(), primary_key=True),
        sa.Column("user_id", sa.Text(), primary_key=True),
        sa.Column("feature", sa.Text(), primary_key=True),
        sa.Column("subject_kind", sa.Text(), primary_key=True),
        sa.Column("subject_id", sa.Text(), primary_key=True),
        sa.Column("launched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("charge_cents", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
    )
    op.create_index(
        "ix_compute_charges_user",
        "compute_charges",
        ["user_id", "month", "launched_at"],
    )
    op.create_index(
        "ix_compute_charges_organization",
        "compute_charges",
        ["organization_id", "month", "launched_at"],
    )


def downgrade() -> None:
    """Drop both tables."""
    op.drop_table("compute_charges")
    op.drop_table("compute_charge_totals")
