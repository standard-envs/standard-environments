"""Give each stored dataset round a random key, its public row, its registered round,
its tie rank and whether REST pages it, so Zero publishes them by that key.
Revision ID: cbb7dcfb00ba.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "cbb7dcfb00ba"
down_revision: str | Sequence[str] | None = "8e0d251960a9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROWS = "stored_dataset_round_rows"
ROW_KEY = "uq_stored_dataset_round_rows_row_id"


def upgrade() -> None:
    """Add the columns, then make the random key the rows' replica identity, since
    the publication leaves out the digest the primary key holds."""
    op.add_column(
        "stored_dataset_rounds",
        sa.Column(
            "public_rows", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    # One statement, so the random keys and the generated column rewrite the table once.
    op.execute(
        f"ALTER TABLE {ROWS}"
        " ADD COLUMN row_id uuid NOT NULL DEFAULT gen_random_uuid(),"
        " ADD COLUMN public_row jsonb,"
        " ADD COLUMN round_id uuid,"
        " ADD COLUMN tie_rank integer NOT NULL DEFAULT 0,"
        " ADD COLUMN has_public_gap boolean NOT NULL"
        " GENERATED ALWAYS AS (missing_ordinals IS NOT NULL) STORED"
    )
    op.create_index(ROW_KEY, ROWS, ["row_id"], unique=True)
    # bounded: DDL only; names the replica identity index and touches no rows.
    op.execute(f"ALTER TABLE {ROWS} REPLICA IDENTITY USING INDEX {ROW_KEY}")


def downgrade() -> None:
    """Restore the primary key as replica identity, then drop what upgrade added."""
    op.execute(f"ALTER TABLE {ROWS} REPLICA IDENTITY DEFAULT")
    op.drop_index(ROW_KEY, table_name=ROWS)
    for column in ("has_public_gap", "tie_rank", "round_id", "public_row", "row_id"):
        op.drop_column(ROWS, column)
    op.drop_column("stored_dataset_rounds", "public_rows")
