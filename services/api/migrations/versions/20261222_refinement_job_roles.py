"""Record a refinement round's lane, and which saved credential each role of a job runs
on (STA-1435)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8a4c1f6e2d73"
down_revision: str | None = "3d9e5a7c1b42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add one empty table, whose foreign keys lock the tables they name, and a column
    to one that nothing writes yet."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.create_table(
        "refinement_job_roles",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("refinement_jobs.job_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("role", sa.Text(), primary_key=True),
        sa.Column("cli", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("cli_model", sa.Text(), nullable=False),
        sa.Column(
            "credential_id",
            sa.Uuid(),
            sa.ForeignKey("user_credentials.credential_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("secret_ref", sa.Text()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.add_column(
        "refinement_rounds",
        sa.Column("lane", sa.Text(), server_default="", nullable=False),
    )
    op.create_index(
        "ix_refinement_job_roles_credential_id",
        "refinement_job_roles",
        ["credential_id"],
    )


def downgrade() -> None:
    """Drop the choices; a job still running can then hand no sign-in back."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_column("refinement_rounds", "lane")
    op.drop_table("refinement_job_roles")
