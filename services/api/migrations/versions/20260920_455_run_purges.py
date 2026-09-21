"""455: the audit trail for an admin's purge of failed/cancelled runs.

Revision ID: 455f6a7b8c9d
Revises: 445a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "455f6a7b8c9d"
down_revision: str | None = "445a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "run_purges",
        sa.Column(
            "purge_id",
            sa.Uuid(),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column(
            "requested_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("statuses", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("lanes", postgresql.ARRAY(sa.Text()), nullable=True),
        sa.Column("older_than_days", sa.Integer(), nullable=False),
        sa.Column(
            "job_ids", postgresql.ARRAY(sa.Uuid()), nullable=False, server_default="{}"
        ),
        sa.Column(
            "bucket_objects_deleted",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "local_bytes_freed", sa.BigInteger(), nullable=False, server_default="0"
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("older_than_days >= 0", name="older_than_days_non_negative"),
    )
    op.create_index("ix_run_purges_requested_by", "run_purges", ["requested_by"])

    op.create_table(
        "run_purge_job_outcomes",
        sa.Column(
            "purge_id",
            sa.Uuid(),
            sa.ForeignKey("run_purges.purge_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("job_id", sa.Uuid(), primary_key=True),
        sa.Column("lane", sa.Text(), nullable=False),
        sa.Column("purged", sa.Boolean(), nullable=False),
        sa.Column("bucket_objects_deleted", sa.Integer(), nullable=False),
        sa.Column("local_bytes_freed", sa.BigInteger(), nullable=False),
        sa.Column("failed_step", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
    )
    op.add_column(
        "job_submissions",
        sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("job_submissions", "purged_at")
    op.drop_table("run_purge_job_outcomes")
    op.drop_index("ix_run_purges_requested_by", table_name="run_purges")
    op.drop_table("run_purges")
