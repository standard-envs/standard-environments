"""Scope `data_removals` rows by account, workflow, or lane for owner lane deletion."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4c82d1a9b37"
down_revision: str | None = "c2ecf5e0a471"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "data_removals"
_OLD = "uq_data_removals_owner_id_workflow_id"
_SHAPE_NAME = "ck_data_removals_scope_shape"
_SHAPE = (
    "(scope = 'account' AND workflow_id IS NULL AND lane IS NULL) OR "
    "(scope = 'workflow' AND workflow_id IS NOT NULL AND lane IS NULL) OR "
    "(scope = 'lane' AND workflow_id IS NOT NULL AND "
    "((lane IS NOT NULL AND lane <> '') OR (removed_at IS NOT NULL AND lane IS NULL)))"
)


def upgrade() -> None:
    """Add `scope` and `lane`, check scope shapes, and add partial unique indexes."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.add_column(
        _TABLE,
        sa.Column("scope", sa.Text(), nullable=False, server_default="workflow"),
    )
    op.add_column(_TABLE, sa.Column("lane", sa.Text(), nullable=True))
    # bounded: one row per closed account; data_removals holds only deletions.
    op.execute(f"UPDATE {_TABLE} SET scope = 'account' WHERE workflow_id IS NULL")
    op.create_check_constraint(op.f(_SHAPE_NAME), _TABLE, _SHAPE)
    op.create_index(
        "uq_data_removals_account",
        _TABLE,
        ["owner_id"],
        unique=True,
        postgresql_where=sa.text("scope = 'account'"),
    )
    op.create_index(
        "uq_data_removals_workflow",
        _TABLE,
        ["owner_id", "workflow_id"],
        unique=True,
        postgresql_where=sa.text("scope = 'workflow'"),
    )
    op.create_index(
        "uq_data_removals_open_lane",
        _TABLE,
        ["owner_id", "workflow_id", "lane"],
        unique=True,
        postgresql_where=sa.text("scope = 'lane' AND removed_at IS NULL"),
    )
    op.drop_constraint(op.f(_OLD), _TABLE, type_="unique")


def downgrade() -> None:
    """Refuse while open lane removals exist; drop completed lane rows."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    # bounded: existence check on open lane removals; refuses rollback if any exist.
    op.execute(
        f"DO $$ BEGIN "
        f"IF EXISTS (SELECT 1 FROM {_TABLE} "
        f"WHERE scope = 'lane' AND removed_at IS NULL) THEN "
        f"RAISE EXCEPTION 'cannot downgrade while open lane removals exist'; "
        f"END IF; END $$;"
    )
    # bounded: completed lane rows only; drops them so workflow uniqueness holds.
    op.execute(f"DELETE FROM {_TABLE} WHERE scope = 'lane' AND removed_at IS NOT NULL")
    op.create_unique_constraint(
        op.f(_OLD),
        _TABLE,
        ["owner_id", "workflow_id"],
        postgresql_nulls_not_distinct=True,
    )
    op.drop_index("uq_data_removals_open_lane", table_name=_TABLE)
    op.drop_index("uq_data_removals_workflow", table_name=_TABLE)
    op.drop_index("uq_data_removals_account", table_name=_TABLE)
    op.drop_constraint(op.f(_SHAPE_NAME), _TABLE, type_="check")
    op.drop_column(_TABLE, "lane")
    op.drop_column(_TABLE, "scope")
