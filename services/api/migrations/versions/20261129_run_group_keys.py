"""Store each run group's keys, the rows a viewer's permission list is matched against.

Revision ID: a4d2f6b81c37.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4d2f6b81c37"
down_revision: str | Sequence[str] | None = "c3b9e5a17d42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create `run_group_keys`, empty: worker start writes every group's keys."""
    op.create_table(
        "run_group_keys",
        sa.Column(
            "group_id",
            sa.Uuid(),
            sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("key", sa.Text(), primary_key=True),
    )
    op.create_index("ix_run_group_keys_key", "run_group_keys", ["key", "group_id"])


def downgrade() -> None:
    """Drop `run_group_keys`."""
    op.drop_index("ix_run_group_keys_key", table_name="run_group_keys")
    op.drop_table("run_group_keys")
