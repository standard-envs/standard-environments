"""Upload sessions: a task's file list ahead of its bytes, uploaded to staging."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "9b4d2f6a8c15"
down_revision = "a3c8e1f0b7d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create `upload_sessions` and `upload_session_files`."""
    op.create_table(
        "upload_sessions",
        sa.Column("session_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "owner_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("task_name", sa.Text(), nullable=True),
        sa.Column(
            "allow",
            postgresql.ARRAY(sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "task_id",
            sa.Uuid(),
            sa.ForeignKey("tasks.task_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("finalized_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "last_active_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_upload_sessions_owner", "upload_sessions", ["owner_id", "expires_at"]
    )
    op.create_table(
        "upload_session_files",
        sa.Column(
            "session_id",
            sa.Uuid(),
            sa.ForeignKey("upload_sessions.session_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("executable", sa.Boolean(), nullable=False),
        sa.Column("needed", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("session_id", "path"),
        sa.CheckConstraint(
            "digest IS NULL OR digest ~ '^sha256:[a-f0-9]{64}$'", name="digest_format"
        ),
        sa.CheckConstraint("size >= 0", name="size_nonnegative"),
    )


def downgrade() -> None:
    """Drop the upload session tables."""
    op.drop_table("upload_session_files")
    op.drop_index("ix_upload_sessions_owner", table_name="upload_sessions")
    op.drop_table("upload_sessions")
