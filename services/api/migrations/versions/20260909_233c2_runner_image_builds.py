"""233c-2: runner-image builds, keyed by the wanted contract digest.

Revision ID: 83da9f2883d8
Revises: 265a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "83da9f2883d8"
down_revision: str | None = "265a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    run_status = postgresql.ENUM(
        "pending",
        "running",
        "succeeded",
        "failed",
        "cancelled",
        name="run_status",
        create_type=False,
    )
    op.create_table(
        "runner_image_builds",
        sa.Column(
            "id", sa.Uuid(), primary_key=True, server_default=sa.func.gen_random_uuid()
        ),
        sa.Column("contract_digest", sa.Text(), nullable=False),
        sa.Column("executor", sa.Text(), nullable=False),
        # No server_default: `RunnerImageBuild.status` sets it client-side
        # (default=RunStatus.PENDING), matching job_submissions.status.
        sa.Column("status", run_status, nullable=False),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        #: 233c-2 review finding 2: refreshed every ~30s while running; a
        #: running row whose heartbeat goes stale is swept as `worker lost`.
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pushed_digest", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        #: 233c-2 review adjustment 3: the exact argv and env *keys* (never
        #: values) the executor ran, so a failed build is diagnosable from
        #: the row alone.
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
    )
    # One active build per digest -- a second request while pending/running
    # joins this row instead of starting a second build. A failed build's
    # digest is unique-index-free again so a later launch can retry it.
    op.create_index(
        "ix_runner_image_builds_digest_active",
        "runner_image_builds",
        ["contract_digest"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('pending'::run_status, 'running'::run_status)"
        ),
    )
    # The worker poller claims the oldest pending row.
    op.create_index(
        "ix_runner_image_builds_claimable",
        "runner_image_builds",
        ["requested_at"],
        postgresql_where=sa.text("status = 'pending'::run_status"),
    )
    # The stale-running sweep (finding 2) scans this set every tick.
    op.create_index(
        "ix_runner_image_builds_running",
        "runner_image_builds",
        ["heartbeat_at"],
        postgresql_where=sa.text("status = 'running'::run_status"),
    )


def downgrade() -> None:
    op.drop_index("ix_runner_image_builds_running", table_name="runner_image_builds")
    op.drop_index("ix_runner_image_builds_claimable", table_name="runner_image_builds")
    op.drop_index(
        "ix_runner_image_builds_digest_active", table_name="runner_image_builds"
    )
    op.drop_table("runner_image_builds")
