"""Record the refinement rounds and jobs the app admits (STA-1381)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3d9e5a7c1b42"
down_revision: str | None = "4b97ca2f68de"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add two empty tables; their foreign keys lock the tables they name."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.create_table(
        "refinement_rounds",
        sa.Column("round_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "workflow_id",
            sa.Uuid(),
            sa.ForeignKey("trace_folders.folder_id", ondelete="SET NULL"),
        ),
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "source_id",
            sa.Uuid(),
            sa.ForeignKey("repo_sources.source_id", ondelete="SET NULL"),
        ),
        sa.Column("github_repo_id", sa.BigInteger(), nullable=False),
        sa.Column("full_name", sa.Text(), nullable=False),
        sa.Column("folder", sa.Text(), nullable=False),
        sa.Column("commit_sha", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("commit_sha ~ '^[0-9a-f]{40}$'", name="commit_shape"),
    )
    for column in ("workflow_id", "user_id", "source_id"):
        op.create_index(f"ix_refinement_rounds_{column}", "refinement_rounds", [column])
    op.create_table(
        "refinement_jobs",
        sa.Column("job_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "round_id",
            sa.Uuid(),
            sa.ForeignKey("refinement_rounds.round_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT"),
        ),
        sa.Column("machine_type", sa.Text(), nullable=False),
        sa.Column("may_write", sa.Boolean(), nullable=False),
        sa.Column("key_sha256", sa.Text(), nullable=False),
        sa.Column(
            "admitted_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("key_sha256 ~ '^[0-9a-f]{64}$'", name="key_sha256_shape"),
    )
    for column in ("round_id", "organization_id"):
        op.create_index(f"ix_refinement_jobs_{column}", "refinement_jobs", [column])


def downgrade() -> None:
    """Drop the admissions; a job still running then gets no more tokens."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_table("refinement_jobs")
    op.drop_table("refinement_rounds")
