"""Serving provider totals for one job, model and provider."""

import sqlalchemy as sa
from alembic import op

revision = "b7c41e8a2d90"
down_revision = "a8d41f6c0e92"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Store gateway call and cache totals per job, model and serving provider."""
    op.create_table(
        "job_serving_providers",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("calls", sa.BigInteger(), nullable=False),
        sa.Column("prompt_tokens", sa.BigInteger(), nullable=False),
        sa.Column("cached_tokens", sa.BigInteger(), nullable=True),
        sa.Column("cache_write_tokens", sa.BigInteger(), nullable=True),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "calls >= 0", name="ck_job_serving_providers_calls_non_negative"
        ),
        sa.CheckConstraint(
            "prompt_tokens >= 0",
            name="ck_job_serving_providers_prompt_tokens_non_negative",
        ),
        sa.CheckConstraint(
            "cached_tokens IS NULL OR cached_tokens >= 0",
            name="ck_job_serving_providers_cached_tokens_non_negative",
        ),
        sa.CheckConstraint(
            "cache_write_tokens IS NULL OR cache_write_tokens >= 0",
            name="ck_job_serving_providers_cache_write_tokens_non_negative",
        ),
        sa.CheckConstraint(
            "model <> ''", name="ck_job_serving_providers_model_nonempty"
        ),
        sa.CheckConstraint(
            "provider <> ''", name="ck_job_serving_providers_provider_nonempty"
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["job_submissions.job_id"],
            name="fk_job_serving_providers_job_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "job_id", "model", "provider", name="pk_job_serving_providers"
        ),
    )


def downgrade() -> None:
    """Drop serving-provider totals; they are derived from gateway spend logs."""
    op.drop_table("job_serving_providers")
