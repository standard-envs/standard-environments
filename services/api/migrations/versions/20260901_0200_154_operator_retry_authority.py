"""Persist group-level operator retry authority and response evidence."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "154f2a3b4c5e"
down_revision: str | Sequence[str] | None = "154f1a2b3c4d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "run_group_operator_retry_requests",
        sa.Column(
            "request_id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("submitted_by", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("request_digest", sa.Text(), nullable=False),
        sa.Column("max_replacements", sa.Integer(), nullable=False),
        sa.Column("spend_ceiling_usd", sa.Numeric(), nullable=False),
        sa.Column("affected_count", sa.Integer(), nullable=False),
        sa.Column("created_count", sa.Integer(), nullable=False),
        sa.Column("skipped_count", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "affected_count >= 0",
            name=op.f("ck_run_group_operator_retry_requests_affected_nonnegative"),
        ),
        sa.CheckConstraint(
            "created_count + skipped_count = affected_count",
            name=op.f("ck_run_group_operator_retry_requests_counts_complete"),
        ),
        sa.CheckConstraint(
            "created_count >= 0",
            name=op.f("ck_run_group_operator_retry_requests_created_nonnegative"),
        ),
        sa.CheckConstraint(
            "created_count <= max_replacements",
            name=op.f("ck_run_group_operator_retry_requests_created_within_authority"),
        ),
        sa.CheckConstraint(
            "length(btrim(idempotency_key)) > 0",
            name=op.f("ck_run_group_operator_retry_requests_key_nonempty"),
        ),
        sa.CheckConstraint(
            "max_replacements BETWEEN 1 AND 100",
            name=op.f("ck_run_group_operator_retry_requests_max_replacements_bounded"),
        ),
        sa.CheckConstraint(
            "skipped_count >= 0",
            name=op.f("ck_run_group_operator_retry_requests_skipped_nonnegative"),
        ),
        sa.CheckConstraint(
            "spend_ceiling_usd >= 0",
            name=op.f("ck_run_group_operator_retry_requests_spend_nonnegative"),
        ),
        sa.CheckConstraint(
            "request_digest IS NULL OR request_digest ~ '^sha256:[0-9a-f]{64}$'",
            name=op.f("ck_run_group_operator_retry_requests_request_digest_format"),
        ),
        sa.ForeignKeyConstraint(
            ["group_id"], ["run_groups.group_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["submitted_by"], ["users.user_id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("request_id"),
        sa.UniqueConstraint("submitted_by", "idempotency_key"),
    )
    op.create_index(
        op.f("ix_run_group_operator_retry_requests_group_id"),
        "run_group_operator_retry_requests",
        ["group_id"],
        unique=False,
    )
    op.create_table(
        "run_group_operator_retry_reasons",
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column(
            "reason_code",
            postgresql.ENUM(
                "rate_limit",
                "transient_provider_5xx",
                "sandbox_startup_loss",
                "worker_lease_loss",
                "authentication_failure",
                "configuration_failure",
                "schema_failure",
                "task_contract_failure",
                name="system_error_kind",
                create_type=False,
            ),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["run_group_operator_retry_requests.request_id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "reason_code IN ('rate_limit', 'transient_provider_5xx', "
            "'sandbox_startup_loss', 'worker_lease_loss')",
            name=op.f("ck_run_group_operator_retry_reasons_reason_retryable"),
        ),
        sa.PrimaryKeyConstraint("request_id", "reason_code"),
    )
    op.add_column(
        "run_group_attempt_retry_requests",
        sa.Column("operator_request_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_run_group_attempt_retry_requests_operator_request_id"),
        "run_group_attempt_retry_requests",
        "run_group_operator_retry_requests",
        ["operator_request_id"],
        ["request_id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        op.f("ix_run_group_attempt_retry_requests_operator_request_id"),
        "run_group_attempt_retry_requests",
        ["operator_request_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_run_group_attempt_retry_requests_operator_request_id"),
        table_name="run_group_attempt_retry_requests",
    )
    op.drop_constraint(
        op.f("fk_run_group_attempt_retry_requests_operator_request_id"),
        "run_group_attempt_retry_requests",
        type_="foreignkey",
    )
    op.drop_column("run_group_attempt_retry_requests", "operator_request_id")
    op.drop_table("run_group_operator_retry_reasons")
    op.drop_index(
        op.f("ix_run_group_operator_retry_requests_group_id"),
        table_name="run_group_operator_retry_requests",
    )
    op.drop_table("run_group_operator_retry_requests")
