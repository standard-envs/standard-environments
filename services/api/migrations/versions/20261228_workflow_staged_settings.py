"""Keep a workflow's Loop settings until the refinement service is there (STA-1775)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3e9a51c7d08b"
down_revision: str | None = "b7e15c9d2a64"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add one empty table; nothing saved before belongs in it."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.create_table(
        "workflow_staged_settings",
        sa.Column(
            "workflow_id",
            sa.Uuid(),
            sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("lane", sa.Text(), server_default="", primary_key=True),
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column(
            "saved_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("claim_id", sa.Uuid(), nullable=True),
        sa.Column("claim_until", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(claim_id IS NULL) = (claim_until IS NULL)",
            name=op.f("ck_workflow_staged_settings_claim_complete"),
        ),
    )


def downgrade() -> None:
    """Drop the settings still staged; the workflows stay."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_table("workflow_staged_settings")
