"""Store each trial's keys, the rows a viewer's permission list is matched against.

Revision ID: d8f2b5c6e471.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d8f2b5c6e471"
down_revision: str | Sequence[str] | None = "c7e1a94b3d26"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create `trial_keys`, empty: worker start writes every trial's keys."""
    op.create_table(
        "trial_keys",
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("key", sa.Text(), primary_key=True),
    )
    op.create_index("ix_trial_keys_key", "trial_keys", ["key", "trial_id"])


def downgrade() -> None:
    """Drop `trial_keys`."""
    op.drop_index("ix_trial_keys_key", table_name="trial_keys")
    op.drop_table("trial_keys")
