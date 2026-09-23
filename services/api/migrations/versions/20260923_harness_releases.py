"""Catalog of each harness CLI's releases, synced and never deleted.
Revision ID: 463a1b2c3d4e. Revises: 457a1b2c3d4e."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "463a1b2c3d4e"
down_revision: str | None = "457a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "harness_releases",
        sa.Column("harness", sa.Text(), primary_key=True),
        sa.Column("version", sa.Text(), primary_key=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("length(harness) BETWEEN 1 AND 100", name="harness_bounded"),
        sa.CheckConstraint("length(version) BETWEEN 1 AND 100", name="version_bounded"),
        sa.CheckConstraint("length(source) BETWEEN 1 AND 100", name="source_bounded"),
    )
    op.create_index(
        "ix_harness_releases_harness_published_at",
        "harness_releases",
        ["harness", sa.text("published_at DESC")],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_harness_releases_harness_published_at", table_name="harness_releases"
    )
    op.drop_table("harness_releases")
