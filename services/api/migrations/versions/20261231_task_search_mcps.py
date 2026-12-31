"""Store compact MCP server names for exact task versions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "2e6d3a8704bc"
down_revision = "1952b4e7c9d1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the sparse projection with task-version cascade deletion."""
    op.create_table(
        "task_search_mcps",
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("names", ARRAY(sa.Text()), nullable=False),
        sa.PrimaryKeyConstraint("task_id", name="pk_task_search_mcps"),
        sa.ForeignKeyConstraint(
            ("task_id", "digest"),
            ("tasks.task_id", "tasks.digest"),
            name="fk_task_search_mcps_task",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("cardinality(names) > 0", name="names_nonempty"),
    )


def downgrade() -> None:
    """Drop the derived MCP rows."""
    op.drop_table("task_search_mcps")
