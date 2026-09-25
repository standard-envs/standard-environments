"""Runner code ships per job, so the on-demand runner-image rebuild queue goes.

Revision ID: 63a252230ed3
Revises: 463a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "63a252230ed3"
down_revision: str | None = "463a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACTIVE = "status IN ('pending'::run_status, 'running'::run_status)"


def upgrade() -> None:
    op.drop_column("job_submissions", "runner_contract_digest")
    op.drop_table("runner_image_builds")


def downgrade() -> None:
    run_status = postgresql.ENUM(name="run_status", create_type=False)
    op.create_table(
        "runner_image_builds",
        sa.Column(
            "id", sa.Uuid(), primary_key=True, server_default=sa.func.gen_random_uuid()
        ),
        sa.Column("contract_digest", sa.Text(), nullable=False),
        sa.Column("executor", sa.Text(), nullable=False),
        sa.Column("status", run_status, nullable=False),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pushed_digest", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("build_command", sa.Text(), nullable=True),
        sa.Column(
            "build_env_keys",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default="{}",
        ),
        sa.Column(
            "requested_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("provider", sa.Text(), nullable=False, server_default="gcpbatch"),
    )
    op.create_index(
        "ix_runner_image_builds_digest_active",
        "runner_image_builds",
        ["provider", "contract_digest"],
        unique=True,
        postgresql_where=sa.text(_ACTIVE),
    )
    op.create_index(
        "ix_runner_image_builds_claimable",
        "runner_image_builds",
        ["requested_at"],
        postgresql_where=sa.text("status = 'pending'::run_status"),
    )
    op.create_index(
        "ix_runner_image_builds_running",
        "runner_image_builds",
        ["heartbeat_at"],
        postgresql_where=sa.text("status = 'running'::run_status"),
    )
    op.create_index(
        "ix_runner_image_builds_digest_succeeded",
        "runner_image_builds",
        ["contract_digest"],
        postgresql_where=sa.text("status = 'succeeded'::run_status"),
    )
    op.add_column(
        "job_submissions",
        sa.Column("runner_contract_digest", sa.Text(), nullable=True),
    )
