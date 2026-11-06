"""Generated per-task metadata documents."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c3a71f9d2e58"
down_revision = "5e1c7a90d2b4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table, keyed to the exact task version each document describes."""
    op.create_table(
        "task_metadata_documents",
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("instruction_sha256", sa.Text(), nullable=False),
        sa.Column("document", JSONB(), nullable=False),
        sa.Column("generator", JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "instruction_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_task_metadata_documents_instruction_sha256_format",
        ),
        sa.CheckConstraint(
            "digest IS NULL OR digest ~ '^sha256:[a-f0-9]{64}$'",
            name="ck_task_metadata_documents_digest_format",
        ),
        sa.ForeignKeyConstraint(
            ["task_id", "digest"],
            ["tasks.task_id", "tasks.digest"],
            name="fk_task_metadata_documents_task",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("task_id", name="pk_task_metadata_documents"),
    )


def downgrade() -> None:
    """Drop the table; the documents are derived and can be imported again."""
    op.drop_table("task_metadata_documents")
