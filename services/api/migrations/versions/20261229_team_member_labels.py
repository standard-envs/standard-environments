"""Add open member labels JSONB column to team seat tables (STA-1836)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "6b3d9f12a4e8"
down_revision: str | None = "3e9a51c7d08b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"
_TABLES: tuple[str, ...] = (
    "run_group_team_target_seats",
    "job_team_seats",
    "trial_team_members",
)


def _check_name(table: str) -> str:
    """Return the conventional CHECK constraint name for *table*.labels."""
    return f"ck_{table}_labels_is_object"


def upgrade() -> None:
    """Add instant default-empty JSONB labels column and validate object CHECKs."""
    # bounded: sets session-local lock_timeout so busy tables fail fast.
    op.execute(_LOCK_TIMEOUT_SQL)
    for table in _TABLES:
        check = _check_name(table)
        op.add_column(
            table,
            sa.Column(
                "labels",
                JSONB(),
                nullable=False,
                server_default=sa.text("'{}'::jsonb"),
            ),
            if_not_exists=True,
        )
        # bounded: DDL-only constraint drop for idempotent replay on fixed table tuple.
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {check}")
        op.create_check_constraint(
            op.f(check),
            table,
            "jsonb_typeof(labels) = 'object'",
            postgresql_not_valid=True,
        )
    with op.get_context().autocommit_block():
        for table in _TABLES:
            # bounded: DDL-only VALIDATE CONSTRAINT on fixed table tuple after commit.
            op.execute(
                f"ALTER TABLE {table} VALIDATE CONSTRAINT {_check_name(table)}"
            )


def downgrade() -> None:
    """Drop labels CHECK constraints and columns in one transaction."""
    # bounded: sets session-local lock_timeout so busy tables fail fast.
    op.execute(_LOCK_TIMEOUT_SQL)
    for table in reversed(_TABLES):
        op.drop_constraint(op.f(_check_name(table)), table, type_="check")
        op.drop_column(table, "labels")
