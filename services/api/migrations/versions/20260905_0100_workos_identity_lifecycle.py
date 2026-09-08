"""Persist WorkOS deletion tombstones and transactional reconciliation position."""

import sqlalchemy as sa
from alembic import op

revision = "a04d1e7e9100"
down_revision = "191a1b2c3d4e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "identity_deletions",
        sa.Column("provider", sa.Text(), primary_key=True),
        sa.Column("subject", sa.Text(), primary_key=True),
        sa.Column("event_id", sa.Text(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_table(
        "identity_event_cursors",
        sa.Column("provider", sa.Text(), primary_key=True),
        sa.Column("event_id", sa.Text(), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM identity_deletions) THEN
            RAISE EXCEPTION 'cannot downgrade: identity deletion tombstones exist';
          END IF;
        END $$
    """)
    op.drop_table("identity_event_cursors")
    op.drop_table("identity_deletions")
