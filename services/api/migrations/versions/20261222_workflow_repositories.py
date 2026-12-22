"""Link a workflow to one repository and folder (STA-1419)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8f2b6c41d9e7"
down_revision: str | None = "b4d81f6a27ce"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add one empty table; its foreign keys lock the workflow and source tables."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.create_table(
        "workflow_repositories",
        sa.Column(
            "workflow_id",
            sa.Uuid(),
            sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "source_id",
            sa.Uuid(),
            sa.ForeignKey("repo_sources.source_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("folder", sa.Text(), nullable=False),
        sa.Column(
            "linked_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            r"folder = '' OR folder !~ '(^|/)\.{0,2}(/|$)'",
            name="folder_inside_repository",
        ),
    )
    op.create_index(
        "ix_workflow_repositories_source_id", "workflow_repositories", ["source_id"]
    )


def downgrade() -> None:
    """Drop the links; the workflows and repositories stay."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_table("workflow_repositories")
