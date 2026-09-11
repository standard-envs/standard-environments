"""Keep immutable per-capture references to log redaction material."""

import sqlalchemy as sa
from alembic import op

revision = "f641a0d27e9b"
down_revision = "b3e52d479c10"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "job_log_redaction_contexts",
        sa.Column("context_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("secret_ref", sa.Text(), nullable=False),
        sa.Column("invalidated_at", sa.DateTime(timezone=True)),
        sa.Column("purged_at", sa.DateTime(timezone=True)),
        sa.Column("purge_attempted_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_job_log_redaction_contexts_job_id", "job_log_redaction_contexts", ["job_id"]
    )

    op.create_table(
        "job_log_redaction_credentials",
        sa.Column("association_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "context_id",
            sa.Uuid(),
            sa.ForeignKey("job_log_redaction_contexts.context_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "credential_id",
            sa.Uuid(),
            sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_job_log_redaction_credentials_context_id",
        "job_log_redaction_credentials",
        ["context_id"],
    )
    op.create_index(
        "ix_job_log_redaction_credentials_credential_id",
        "job_log_redaction_credentials",
        ["credential_id"],
    )


def downgrade() -> None:
    op.drop_table("job_log_redaction_credentials")
    op.drop_table("job_log_redaction_contexts")
