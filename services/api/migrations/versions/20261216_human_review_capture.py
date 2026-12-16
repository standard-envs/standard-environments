"""Add private FK-free human review capture tables, route/claim tokens, and
source triggers (STA-859B, ADR-0055). Revision ID: 859b4c2e1f0a.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from ge_api.services.human_review_capture import capture_downgrade_sql, capture_sql

revision: str = "859b4c2e1f0a"
down_revision: str | Sequence[str] | None = "cbb7dcfb00ba"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add nullable tokens, private FK-free capture tables, and capture triggers."""
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.add_column(
        "job_submissions", sa.Column("review_route_token", sa.Uuid(), nullable=True)
    )
    op.add_column(
        "run_group_tasks", sa.Column("review_claim_token", sa.Uuid(), nullable=True)
    )
    op.create_table(
        "human_review_requests",
        sa.Column(
            "request_id",
            sa.BigInteger(),
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column("source_table", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("group_id", sa.Uuid(), nullable=True),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("slot_id", sa.Uuid(), nullable=True),
        sa.Column("collection_id", sa.Uuid(), nullable=True),
        sa.Column("custom_benchmark_id", sa.Uuid(), nullable=True),
        sa.Column("submitted_by", sa.Text(), nullable=True),
        sa.Column("owner_only", sa.Boolean(), nullable=True),
        sa.Column("launch_deployment", sa.Text(), nullable=True),
        sa.Column("scope_key", sa.Text(), nullable=True),
        sa.Column("task_org", sa.Text(), nullable=True),
        sa.Column("task_name", sa.Text(), nullable=True),
        sa.Column("old_deployment", sa.Text(), nullable=True),
        sa.Column("new_deployment", sa.Text(), nullable=True),
        sa.Column("old_route_token", sa.Uuid(), nullable=True),
        sa.Column("new_route_token", sa.Uuid(), nullable=True),
        sa.Column("attempt_number", sa.Integer(), nullable=True),
        sa.Column("artifacts_pending", sa.Boolean(), nullable=True),
        sa.Column("payload", JSONB(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("last_attempted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_human_review_requests_attempt_order",
        "human_review_requests",
        [sa.text("last_attempted_at NULLS FIRST"), "request_id"],
    )
    op.create_index(
        "ix_human_review_requests_new_deployment",
        "human_review_requests",
        ["new_deployment", "request_id"],
        postgresql_where=sa.text("new_deployment IS NOT NULL"),
    )
    op.create_index(
        "ix_human_review_requests_old_deployment",
        "human_review_requests",
        ["old_deployment", "request_id"],
        postgresql_where=sa.text("old_deployment IS NOT NULL"),
    )
    op.create_index(
        "ix_human_review_requests_unrouted",
        "human_review_requests",
        ["request_id"],
        postgresql_where=sa.text("new_deployment IS NULL AND old_deployment IS NULL"),
    )
    op.create_table(
        "human_review_recipients",
        sa.Column(
            "recipient_id",
            sa.BigInteger(),
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column("source_request_id", sa.BigInteger(), nullable=True),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("scope_key", sa.Text(), nullable=False),
        sa.Column("task_org", sa.Text(), nullable=False),
        sa.Column("task_name", sa.Text(), nullable=False),
        sa.Column("deployment", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("source_job_id", sa.Uuid(), nullable=True),
        sa.Column("source_route_token", sa.Uuid(), nullable=True),
        sa.Column("source_collection_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_human_review_recipients_deployment_owner",
        "human_review_recipients",
        ["deployment", "group_id", "task_id", "recipient_id"],
    )
    op.create_index(
        "ix_human_review_recipients_scope_family",
        "human_review_recipients",
        ["deployment", "scope_key", "task_org", "task_name", "recipient_id"],
    )
    op.create_index(
        "ix_human_review_recipients_source_job",
        "human_review_recipients",
        ["source_job_id"],
        postgresql_where=sa.text("source_job_id IS NOT NULL"),
    )
    op.create_table(
        "human_review_capture_state",
        sa.Column("id", sa.Boolean(), primary_key=True, server_default=sa.true()),
        sa.Column("seed_cursor_group_id", sa.Uuid(), nullable=True),
        sa.Column("seed_cursor_task_id", sa.Uuid(), nullable=True),
        sa.Column("seed_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("id", name="ck_human_review_capture_state_one_row"),
    )
    for statement in capture_sql():
        op.execute(statement)  # bounded: static DDL functions and triggers


def downgrade() -> None:
    """Drop capture triggers, functions, private tables, and token columns."""
    op.execute("SET LOCAL lock_timeout = '2s'")
    for statement in capture_downgrade_sql():
        op.execute(statement)  # bounded: static DDL trigger and function drops
    op.drop_table("human_review_capture_state")
    op.drop_table("human_review_recipients")
    op.drop_table("human_review_requests")
    op.drop_column("run_group_tasks", "review_claim_token")
    op.drop_column("job_submissions", "review_route_token")
