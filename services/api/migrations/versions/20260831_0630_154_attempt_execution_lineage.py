"""Persist run-group attempt execution lineage and current authority."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "154e2a3b4c5e"
down_revision: str | Sequence[str] | None = "154d2a3b4c5e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    system_error_kind = postgresql.ENUM(
        "rate_limit",
        "transient_provider_5xx",
        "sandbox_startup_loss",
        "worker_lease_loss",
        "authentication_failure",
        "configuration_failure",
        "schema_failure",
        "task_contract_failure",
        name="system_error_kind",
    )
    system_error_kind.create(op.get_bind(), checkfirst=False)
    retained_system_error_kind = postgresql.ENUM(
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
    )
    op.create_unique_constraint(
        op.f("uq_job_submissions_job_id_task_id"),
        "job_submissions",
        ["job_id", "task_id"],
    )
    op.create_table(
        "run_group_attempt_executions",
        sa.Column("slot_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("predecessor_attempt_number", sa.Integer(), nullable=True),
        sa.Column("predecessor_job_id", sa.Uuid(), nullable=True),
        sa.Column("reason_code", retained_system_error_kind, nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "attempt_number >= 0",
            name=op.f("ck_run_group_attempt_executions_attempt_nonnegative"),
        ),
        sa.CheckConstraint(
            "(attempt_number = 0 AND predecessor_attempt_number IS NULL "
            "AND predecessor_job_id IS NULL) OR "
            "(attempt_number > 0 AND predecessor_attempt_number = attempt_number - 1 "
            "AND predecessor_job_id IS NOT NULL)",
            name=op.f("ck_run_group_attempt_executions_predecessor_is_immediate"),
        ),
        sa.ForeignKeyConstraint(
            ["slot_id", "group_id", "task_id"],
            [
                "run_group_attempt_slots.slot_id",
                "run_group_attempt_slots.group_id",
                "run_group_attempt_slots.task_id",
            ],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["job_id", "task_id"],
            ["job_submissions.job_id", "job_submissions.task_id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("slot_id", "attempt_number"),
        sa.UniqueConstraint("slot_id", "attempt_number", "job_id"),
        sa.UniqueConstraint("slot_id", "job_id"),
    )
    op.create_index(
        op.f("ix_run_group_attempt_executions_group_id"),
        "run_group_attempt_executions",
        ["group_id"],
    )
    op.create_index(
        op.f("ix_run_group_attempt_executions_job_id"),
        "run_group_attempt_executions",
        ["job_id"],
    )
    op.create_table(
        "run_group_attempt_retry_requests",
        sa.Column(
            "request_id",
            sa.Uuid(),
            server_default=sa.func.gen_random_uuid(),
            nullable=False,
        ),
        sa.Column("slot_id", sa.Uuid(), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("submitted_by", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("request_digest", sa.Text(), nullable=False),
        sa.Column("source_attempt_number", sa.Integer(), nullable=False),
        sa.Column("source_job_id", sa.Uuid(), nullable=False),
        sa.Column("reason_code", retained_system_error_kind, nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("max_retries", sa.Integer(), nullable=False),
        sa.Column("spend_ceiling_usd", sa.Numeric(), nullable=False),
        sa.Column("replacement_attempt_number", sa.Integer(), nullable=False),
        sa.Column("replacement_job_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(btrim(idempotency_key)) > 0",
            name=op.f("ck_run_group_attempt_retry_requests_key_nonempty"),
        ),
        sa.CheckConstraint(
            "max_retries >= 0",
            name=op.f("ck_run_group_attempt_retry_requests_max_retries_nonnegative"),
        ),
        sa.CheckConstraint(
            "spend_ceiling_usd >= 0",
            name=op.f("ck_run_group_attempt_retry_requests_spend_ceiling_nonnegative"),
        ),
        sa.CheckConstraint(
            "replacement_attempt_number = source_attempt_number + 1",
            name=op.f(
                "ck_run_group_attempt_retry_requests_replacement_is_next_attempt"
            ),
        ),
        sa.CheckConstraint(
            "request_digest IS NULL OR request_digest ~ '^sha256:[0-9a-f]{64}$'",
            name=op.f("ck_run_group_attempt_retry_requests_request_digest_format"),
        ),
        sa.ForeignKeyConstraint(
            ["slot_id", "group_id", "task_id"],
            [
                "run_group_attempt_slots.slot_id",
                "run_group_attempt_slots.group_id",
                "run_group_attempt_slots.task_id",
            ],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["slot_id", "source_attempt_number", "source_job_id"],
            [
                "run_group_attempt_executions.slot_id",
                "run_group_attempt_executions.attempt_number",
                "run_group_attempt_executions.job_id",
            ],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["slot_id", "replacement_attempt_number", "replacement_job_id"],
            [
                "run_group_attempt_executions.slot_id",
                "run_group_attempt_executions.attempt_number",
                "run_group_attempt_executions.job_id",
            ],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["submitted_by"], ["users.user_id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["replacement_job_id"], ["job_submissions.job_id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("request_id"),
        sa.UniqueConstraint("submitted_by", "idempotency_key"),
        sa.UniqueConstraint("slot_id", "source_attempt_number"),
        sa.UniqueConstraint("replacement_job_id"),
    )
    op.create_index(
        op.f("ix_run_group_attempt_retry_requests_slot_id"),
        "run_group_attempt_retry_requests",
        ["slot_id"],
    )
    op.create_index(
        "uq_run_group_attempt_executions_replacement_job",
        "run_group_attempt_executions",
        ["job_id"],
        unique=True,
        postgresql_where=sa.text("attempt_number > 0"),
    )
    op.create_foreign_key(
        op.f("fk_run_group_attempt_executions_lineage"),
        "run_group_attempt_executions",
        "run_group_attempt_executions",
        ["slot_id", "predecessor_attempt_number", "predecessor_job_id"],
        ["slot_id", "attempt_number", "job_id"],
        ondelete="RESTRICT",
    )
    op.create_table(
        "run_group_attempt_current_executions",
        sa.Column("slot_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "attempt_number >= 0",
            name=op.f("ck_run_group_attempt_current_executions_attempt_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["slot_id", "attempt_number", "job_id"],
            [
                "run_group_attempt_executions.slot_id",
                "run_group_attempt_executions.attempt_number",
                "run_group_attempt_executions.job_id",
            ],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("slot_id"),
    )
    op.create_index(
        op.f("ix_run_group_attempt_current_executions_job_id"),
        "run_group_attempt_current_executions",
        ["job_id"],
    )
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1
            FROM run_group_attempt_initial_jobs AS initial_jobs
            LEFT JOIN job_submissions AS submissions
              ON submissions.job_id = initial_jobs.job_id
             AND submissions.task_id = initial_jobs.task_id
            WHERE submissions.job_id IS NULL
          ) THEN
            RAISE EXCEPTION
              'run-group initial execution lineage mismatch prevents upgrade';
          END IF;
        END $$
        """
    )
    op.execute(
        """
        INSERT INTO run_group_attempt_executions (
            slot_id, attempt_number, group_id, task_id, job_id
        )
        SELECT initial_jobs.slot_id, 0, initial_jobs.group_id,
               initial_jobs.task_id, initial_jobs.job_id
        FROM run_group_attempt_initial_jobs AS initial_jobs
        JOIN job_submissions AS submissions
          ON submissions.job_id = initial_jobs.job_id
         AND submissions.task_id = initial_jobs.task_id
        """
    )
    op.execute(
        """
        INSERT INTO run_group_attempt_current_executions (
            slot_id, attempt_number, job_id
        )
        SELECT slot_id, attempt_number, job_id
        FROM run_group_attempt_executions
        WHERE attempt_number = 0
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM run_group_attempt_retry_requests)
             OR EXISTS (
               SELECT 1 FROM run_group_attempt_executions
               WHERE attempt_number > 0
             ) THEN
            RAISE EXCEPTION 'run-group retry evidence prevents downgrade';
          END IF;
        END $$
        """
    )
    op.drop_index(
        op.f("ix_run_group_attempt_retry_requests_slot_id"),
        table_name="run_group_attempt_retry_requests",
    )
    op.drop_table("run_group_attempt_retry_requests")
    op.drop_index(
        op.f("ix_run_group_attempt_current_executions_job_id"),
        table_name="run_group_attempt_current_executions",
    )
    op.drop_table("run_group_attempt_current_executions")
    op.drop_constraint(
        op.f("fk_run_group_attempt_executions_lineage"),
        "run_group_attempt_executions",
        type_="foreignkey",
    )
    op.drop_index(
        "uq_run_group_attempt_executions_replacement_job",
        table_name="run_group_attempt_executions",
    )
    op.drop_index(
        op.f("ix_run_group_attempt_executions_job_id"),
        table_name="run_group_attempt_executions",
    )
    op.drop_index(
        op.f("ix_run_group_attempt_executions_group_id"),
        table_name="run_group_attempt_executions",
    )
    op.drop_table("run_group_attempt_executions")
    op.drop_constraint(
        op.f("uq_job_submissions_job_id_task_id"),
        "job_submissions",
        type_="unique",
    )
    postgresql.ENUM(name="system_error_kind").drop(op.get_bind(), checkfirst=False)
