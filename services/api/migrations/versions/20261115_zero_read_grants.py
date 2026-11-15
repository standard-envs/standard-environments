"""Zero's read grants and grantees, the subjects writes queue, and account checks.
Revision ID: 5e2a7c9d1b40. Revises: f0d2dd002eee."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from ge_api.db import zero_grant_inputs

revision: str = "5e2a7c9d1b40"
down_revision: str | None = "f0d2dd002eee"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the tables and the triggers that queue subjects into them, and queue
    `all:` so the shared reconcile's next pass fills every grant."""
    op.create_table(
        "zero_read_grants",
        sa.Column("grantee", sa.Text, primary_key=True),
        sa.Column("kind", sa.Text, primary_key=True),
        sa.Column("resource_id", sa.Uuid, primary_key=True),
        sa.Column("allow", sa.Boolean, nullable=False, server_default=sa.true()),
    )
    op.create_index(
        "ix_zero_read_grants_kind_resource", "zero_read_grants", ["kind", "resource_id"]
    )
    op.create_table(
        "zero_grantees",
        sa.Column("grantee", sa.Text, primary_key=True),
        sa.Column("user_id", sa.Text, primary_key=True),
    )
    op.create_table(
        "zero_grant_dirty",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("subject", sa.Text, nullable=False),
        sa.Column(
            "xid",
            sa.Text,
            nullable=False,
            server_default=sa.text("pg_current_xact_id()::text"),
        ),
    )
    op.create_index("ix_zero_grant_dirty_xid", "zero_grant_dirty", ["xid"])
    op.create_table(
        "zero_grant_checks",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("deployment", sa.Text, nullable=False),
        sa.Column(
            "finished_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("accounts", sa.Integer, nullable=False),
        sa.Column("kinds", sa.Integer, nullable=False),
        sa.Column("mismatches", sa.Integer, nullable=False),
        sa.Column("found", JSONB, nullable=False),
    )
    zero_grant_inputs.install(op)
    op.execute("INSERT INTO zero_grant_dirty (subject) VALUES ('all:')")


def downgrade() -> None:
    """Drop the triggers before the tables they write."""
    zero_grant_inputs.uninstall(op)
    op.drop_table("zero_grant_checks")
    op.drop_table("zero_grant_dirty")
    op.drop_table("zero_grantees")
    op.drop_table("zero_read_grants")
