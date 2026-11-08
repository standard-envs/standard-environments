"""Forks whose runs an admin returned to the Library task they were forked from."""

import sqlalchemy as sa
from alembic import op

revision = "a4c7e19b3d62"
down_revision = "c4a8f1d27e93"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table, one row per returned fork."""
    op.create_table(
        "task_run_returns",
        sa.Column("fork_task_id", sa.Uuid(), nullable=False),
        sa.Column("parent_task_id", sa.Uuid(), nullable=False),
        sa.Column("fork_digest", sa.Text(), nullable=False),
        sa.Column("parent_org", sa.Text(), nullable=False),
        sa.Column("parent_name", sa.Text(), nullable=False),
        sa.Column("parent_version", sa.Integer(), nullable=False),
        sa.Column("returned_by", sa.Text(), nullable=True),
        sa.Column(
            "returned_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["fork_task_id"],
            ["tasks.task_id"],
            name="fk_task_run_returns_fork_task_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["parent_task_id"],
            ["tasks.task_id"],
            name="fk_task_run_returns_parent_task_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["returned_by"],
            ["users.user_id"],
            name="fk_task_run_returns_returned_by",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("fork_task_id", name="pk_task_run_returns"),
    )
    op.create_index(
        "ix_task_run_returns_parent_task_id", "task_run_returns", ["parent_task_id"]
    )
    op.create_index(
        "ix_task_run_returns_parent_family",
        "task_run_returns",
        ["parent_org", "parent_name", "parent_version"],
    )


def downgrade() -> None:
    """Drop the table: returned runs count only on their forks again."""
    op.drop_index("ix_task_run_returns_parent_family", table_name="task_run_returns")
    op.drop_index("ix_task_run_returns_parent_task_id", table_name="task_run_returns")
    op.drop_table("task_run_returns")
