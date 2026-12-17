"""Concurrent index on leaderboard_task_totals for owner writer_version checks (T42)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "e7b4c9a12d38"
down_revision = "2c0ad28c06cb"
branch_labels = None
depends_on = None

_INDEX = "ix_leaderboard_task_totals_writer_version"
_TABLE = "leaderboard_task_totals"
_COLUMNS = ["owner_kind", "owner_id", "creator", "writer_version"]


def upgrade() -> None:
    """Create the writer_version index concurrently, dropping any invalid leftover."""
    with op.get_context().autocommit_block():
        valid = (
            None
            if op.get_context().as_sql
            else op.get_bind()
            .execute(  # bounded: single-row pg_index catalog lookup by index name
                sa.text(
                    "SELECT indisvalid FROM pg_index "
                    "WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": _INDEX},
            )
            .scalar()
        )
        if valid is False:
            op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True)
        op.create_index(
            _INDEX,
            _TABLE,
            _COLUMNS,
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    """Drop the writer_version index transactionally."""
    op.drop_index(_INDEX, table_name=_TABLE, if_exists=True)
