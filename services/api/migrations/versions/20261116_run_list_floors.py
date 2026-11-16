"""Keep, per key of a narrowed run's old row, the time of the pass that narrowed it, so
Zero waits for its replica to hold that pass. Revision ID: 3f1d6b9a2c47."""

import sqlalchemy as sa
from alembic import op

revision = "3f1d6b9a2c47"
down_revision = "5d2e8b7c1f43"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """The floors the consumer's pass writes and `/sync/authorize` reads by key."""
    op.create_table(
        "run_list_floors",
        sa.Column("job_id", sa.Uuid(), primary_key=True),
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column(
            "floor_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_run_list_floors_key", "run_list_floors", ["key"])


def downgrade() -> None:
    """Drop the floors; Zero then serves a narrowed run once its ask is answered."""
    op.drop_table("run_list_floors")
