"""A regrade may be an additional judge's grading, stored beside the counted grade, and
a run group records each "Add a judge" press. Revision ID: d8e2a61f4c97."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d8e2a61f4c97"
down_revision = "b9d4f27a6c31"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add `grading_purpose`, every existing regrade staying `replace`, and the
    request rows."""
    op.add_column(
        "job_submissions",
        sa.Column(
            "grading_purpose", sa.Text(), nullable=False, server_default="replace"
        ),
    )
    op.create_check_constraint(
        op.f("ck_job_submissions_grading_purpose_known"),
        "job_submissions",
        "grading_purpose IN ('replace', 'additional')",
    )
    op.create_check_constraint(
        op.f("ck_job_submissions_additional_grading_regrades_a_trial"),
        "job_submissions",
        "grading_purpose = 'replace' OR retry_of_trial_id IS NOT NULL",
    )
    op.create_table(
        "run_group_additional_grading_requests",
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
        sa.Column("queued_count", sa.Integer(), nullable=False),
        sa.Column("skipped_count", sa.Integer(), nullable=False),
        sa.Column("refused_count", sa.Integer(), nullable=False),
        sa.Column("job_ids", postgresql.ARRAY(sa.Uuid()), nullable=False),
        sa.Column("estimated_usd", sa.Numeric(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(btrim(idempotency_key)) > 0",
            name=op.f("ck_run_group_additional_grading_requests_key_nonempty"),
        ),
        sa.CheckConstraint(
            "queued_count >= 0 AND skipped_count >= 0 AND refused_count >= 0",
            name=op.f("ck_run_group_additional_grading_requests_counts_nonnegative"),
        ),
        sa.CheckConstraint(
            "cardinality(job_ids) = queued_count",
            name=op.f("ck_run_group_additional_grading_requests_job_ids_match_queued"),
        ),
        sa.CheckConstraint(
            "request_digest IS NULL OR request_digest ~ '^sha256:[a-f0-9]{64}$'",
            name=op.f("ck_run_group_additional_grading_requests_request_digest_format"),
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
        op.f("ix_run_group_additional_grading_requests_group_id"),
        "run_group_additional_grading_requests",
        ["group_id"],
    )


def downgrade() -> None:
    """Drop both; refused while an additional grading exists, since the code before this
    revision would read it as a replacing regrade and change counted scores."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_submissions WHERE grading_purpose = 'additional'
          ) THEN
            RAISE EXCEPTION 'additional gradings exist; cannot downgrade';
          END IF;
        END $$;
        """
    )
    op.drop_index(
        op.f("ix_run_group_additional_grading_requests_group_id"),
        table_name="run_group_additional_grading_requests",
    )
    op.drop_table("run_group_additional_grading_requests")
    op.drop_constraint(
        op.f("ck_job_submissions_additional_grading_regrades_a_trial"),
        "job_submissions",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_job_submissions_grading_purpose_known"),
        "job_submissions",
        type_="check",
    )
    op.drop_column("job_submissions", "grading_purpose")
