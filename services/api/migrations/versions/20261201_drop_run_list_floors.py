"""Drop the release floors, unread since STA-71 and unwritten since STA-76."""

import sqlalchemy as sa
from alembic import op

revision = "c4a8e1f6b2d7"
down_revision = "d9c2e7a41b58"
branch_labels = None
depends_on = None

# Review finding (no test for this drop) stands: only a migration run on a database
# could check it, which Tests rule 9 rules out, and no code is left to read the table.


def upgrade() -> None:
    """Drop `run_list_floors` and its key index; no code reads or writes it."""
    op.drop_table("run_list_floors")


def downgrade() -> None:
    """Bring the table back empty, as revision `3f1d6b9a2c47` made it."""
    op.create_table(
        "run_list_floors",
        sa.Column("job_id", sa.Uuid(), primary_key=True),
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column(
            "floor_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_run_list_floors_key", "run_list_floors", ["key"])
