"""Date the removal of the lanes that kept a deleted workflow's sessions (ADR-0099)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5b8f2c6e1d94"
down_revision: str | None = "9c4e17d2a8b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "data_removals"
_OLD = "uq_data_removals_owner_id_workflow_id"
_NEW = "uq_data_removals_owner_id_workflow_id_kept_in"


def upgrade() -> None:
    """Add the two columns, and let a workflow have a row for each that kept it."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.add_column(_TABLE, sa.Column("kept_in", sa.Uuid()))
    op.add_column(_TABLE, sa.Column("lanes", sa.ARRAY(sa.Text())))
    # One row for each deletion, so the index is built in moments under the lock.
    op.create_unique_constraint(
        op.f(_NEW),
        _TABLE,
        ["owner_id", "workflow_id", "kept_in"],
        postgresql_nulls_not_distinct=True,
    )
    op.drop_constraint(op.f(_OLD), _TABLE, type_="unique")


def downgrade() -> None:
    """Take the lanes' rows with the columns: an owner who deleted the workflow too has
    two rows for it. The service then keeps the lanes that were still to be removed."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    # bounded: at most one row for each deleted workflow and the one that kept it.
    op.execute(f"DELETE FROM {_TABLE} WHERE kept_in IS NOT NULL")
    op.create_unique_constraint(
        op.f(_OLD),
        _TABLE,
        ["owner_id", "workflow_id"],
        postgresql_nulls_not_distinct=True,
    )
    op.drop_constraint(op.f(_NEW), _TABLE, type_="unique")
    op.drop_column(_TABLE, "lanes")
    op.drop_column(_TABLE, "kept_in")
