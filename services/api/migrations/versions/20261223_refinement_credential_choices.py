"""Store which saved sign-in or key a workflow's owner chose for each agent role
(STA-1441)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b27d5e0f9a63"
down_revision: str | None = "5c7e2b9d4f16"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add one empty table; its foreign keys lock `trace_folders` and
    `user_credentials`, which people write to."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.create_table(
        "refinement_credential_choices",
        sa.Column(
            "choice_id",
            sa.Uuid(),
            server_default=sa.func.gen_random_uuid(),
            primary_key=True,
        ),
        sa.Column(
            "workflow_id",
            sa.Uuid(),
            sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("lane", sa.Text(), server_default="", nullable=False),
        sa.Column("eval_id", sa.Uuid()),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("cli", sa.Text(), nullable=False),
        sa.Column(
            "credential_id",
            sa.Uuid(),
            sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL"),
        ),
        sa.Column(
            "chosen_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("eval_id IS NULL OR lane = ''", name="one_scope"),
    )
    op.create_index(
        "one_refinement_choice_per_scope",
        "refinement_credential_choices",
        ["workflow_id", "role", "cli", "lane", "eval_id"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )
    op.create_index(
        "ix_refinement_credential_choices_credential_id",
        "refinement_credential_choices",
        ["credential_id"],
    )


def downgrade() -> None:
    """Drop the choices; every role is then back on the account's default."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_table("refinement_credential_choices")
