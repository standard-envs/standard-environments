"""Freeze what each team seat was admitted to run on its key (STA-1073)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b4d81f6a27ce"
down_revision: str | None = "e71d462b0f5c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "job_seat_credentials"
_CHECK = "ck_job_seat_credentials_binding_is_object"


def upgrade() -> None:
    """Add the column and its check; a rerun after a failed validation is safe."""
    op.add_column(
        _TABLE,
        sa.Column("binding", postgresql.JSONB(), nullable=True),
        if_not_exists=True,
    )
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_CHECK}")
    op.create_check_constraint(
        op.f(_CHECK),
        _TABLE,
        "binding IS NULL OR jsonb_typeof(binding) = 'object'",
        postgresql_not_valid=True,
    )
    # Release the exclusive lock before scanning the table.
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE {_TABLE} VALIDATE CONSTRAINT {_CHECK}")


def downgrade() -> None:
    """Drop the check with its column."""
    op.drop_constraint(op.f(_CHECK), _TABLE, type_="check")
    op.drop_column(_TABLE, "binding")
