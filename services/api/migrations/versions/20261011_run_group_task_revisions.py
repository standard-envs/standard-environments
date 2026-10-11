"""Record a draft revision that runs in a member's slot of a run group."""

import sqlalchemy as sa
from alembic import op

revision = "8d2f4b6a1c93"
down_revision = "8c12e7d4a690"
branch_labels = None
depends_on = None

_DIGEST = r"^sha256:[0-9a-f]{64}$"


def upgrade() -> None:
    """Create `run_group_task_revisions`."""
    op.create_table(
        "run_group_task_revisions",
        sa.Column("group_id", sa.Uuid(), primary_key=True),
        sa.Column("task_id", sa.Uuid(), primary_key=True),
        sa.Column("draft_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("revision_digest", sa.Text(), nullable=False),
        sa.Column("manifest_digest", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ("group_id", "task_id"),
            ("run_group_tasks.group_id", "run_group_tasks.task_id"),
            name="fk_run_group_task_revisions_slot",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("revision_id", "revision_digest"),
            ("draft_revisions.revision_id", "draft_revisions.harbor_digest"),
            name="fk_run_group_task_revisions_revision_digest",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            f"revision_digest IS NULL OR revision_digest ~ '{_DIGEST}'",
            name="revision_digest_format",
        ),
        sa.CheckConstraint(
            f"manifest_digest IS NULL OR manifest_digest ~ '{_DIGEST}'",
            name="manifest_digest_format",
        ),
    )


def downgrade() -> None:
    """Drop `run_group_task_revisions`."""
    op.drop_table("run_group_task_revisions")
