"""Map an SE API key to an optional workflow trace folder (STA-1138)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4d91e2a7c05"
down_revision: str | Sequence[str] | None = "09b73d1ee5c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"
_FK_NAME = "fk_api_keys_workflow_id"
_INDEX = "ix_api_keys_workflow_id"
_CHECK_VALID = "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"


def upgrade() -> None:
    """Add nullable workflow_id FK (ON DELETE SET NULL) and partial index."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.add_column(
        "api_keys",
        sa.Column("workflow_id", sa.Uuid(), nullable=True),
        if_not_exists=True,
    )
    # bounded: DDL only; drop before resumable NOT VALID foreign-key creation.
    op.execute(f"ALTER TABLE api_keys DROP CONSTRAINT IF EXISTS {_FK_NAME}")
    op.create_foreign_key(
        op.f(_FK_NAME),
        "api_keys",
        "trace_folders",
        ["workflow_id"],
        ["folder_id"],
        ondelete="SET NULL",
        postgresql_not_valid=True,
    )
    # Commit NOT VALID add first so VALIDATE and CONCURRENTLY avoid blocking writes.
    # Review note (cubic #4282), shown invalid: env.py's bound_lock_waits omits
    # lock_timeout in AUTOCOMMIT (migration_retry.py:32-36); a 2 s timeout here can
    # abort CREATE INDEX CONCURRENTLY into an invalid index, and both statements take
    # only SHARE UPDATE EXCLUSIVE (matches 20261204 and 20261211 migrations).
    with op.get_context().autocommit_block():
        # bounded: DDL only; validates FK under SHARE UPDATE EXCLUSIVE.
        op.execute(f"ALTER TABLE api_keys VALIDATE CONSTRAINT {_FK_NAME}")
        if not op.get_context().as_sql:
            # bounded: single-row pg_index catalog lookup by index name.
            valid = (
                op.get_bind().execute(sa.text(_CHECK_VALID), {"name": _INDEX}).scalar()
            )
            if valid is False:
                op.drop_index(
                    _INDEX,
                    table_name="api_keys",
                    postgresql_concurrently=True,
                )
        op.create_index(
            _INDEX,
            "api_keys",
            ["workflow_id"],
            postgresql_concurrently=True,
            if_not_exists=True,
            postgresql_where=sa.text("workflow_id IS NOT NULL"),
        )


def downgrade() -> None:
    """Drop the workflow_id partial index, FK, and column in one transaction."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_index(_INDEX, table_name="api_keys", if_exists=True)
    op.drop_constraint(op.f(_FK_NAME), "api_keys", type_="foreignkey")
    op.drop_column("api_keys", "workflow_id")
