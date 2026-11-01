"""Keep a finished trial's trajectories, logs and grading output as rows."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "d81f5c3a9e27"
down_revision = "b6d40e7f3a19"
branch_labels = None
depends_on = None


def _record_id() -> sa.Column:
    """The key column every record table shares with `trial_records`."""
    return sa.Column(
        "record_id",
        sa.Uuid(),
        sa.ForeignKey("trial_records.record_id", ondelete="CASCADE"),
        primary_key=True,
    )


def upgrade() -> None:
    """Create the record tables; nothing is backfilled here."""
    op.create_table(
        "trial_records",
        sa.Column("record_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_revision", sa.Text(), nullable=False),
        sa.Column("extractor_version", sa.Integer(), nullable=False),
        sa.Column("scrub_version", sa.Integer(), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_trial_records_trial_id", "trial_records", ["trial_id"])
    op.create_index(
        "uq_trial_records_complete",
        "trial_records",
        ["trial_id"],
        unique=True,
        postgresql_where=sa.text("complete"),
    )
    op.create_table(
        "trial_record_files",
        _record_id(),
        sa.Column("path", sa.Text(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("phase", sa.Text(), nullable=True),
        sa.Column("media_type", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("step_count", sa.Integer(), nullable=True),
        sa.Column("details", JSONB(none_as_null=True), nullable=True),
        sa.CheckConstraint(
            "kind IN ('trajectory', 'log', 'grading')", name="kind_known"
        ),
    )
    op.create_table(
        "trial_steps",
        _record_id(),
        sa.Column("path", sa.Text(), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("step_id", sa.BigInteger(), nullable=True),
        sa.Column("source", sa.Text(), nullable=True),
        sa.Column("tool_names", ARRAY(sa.Text()), nullable=False),
        sa.Column("prompt_tokens", sa.BigInteger(), nullable=True),
        sa.Column("completion_tokens", sa.BigInteger(), nullable=True),
        sa.Column("cached_tokens", sa.BigInteger(), nullable=True),
        sa.Column("size_chars", sa.Integer(), nullable=False),
        sa.Column("tool_errors", sa.Integer(), nullable=True),
        sa.Column("body", JSONB(), nullable=False),
    )
    op.create_table(
        "trial_record_text",
        _record_id(),
        sa.Column("path", sa.Text(), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("text", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    """Remove the copies; the files they came from stay in storage."""
    op.drop_table("trial_record_text")
    op.drop_table("trial_steps")
    op.drop_table("trial_record_files")
    op.drop_table("trial_records")
