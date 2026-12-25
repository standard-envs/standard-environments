"""Keep a deleted workflow without an owner until its removal (STA-1417)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d7b2f04c9e61"
down_revision: str | None = "c3a91e5d7f08"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ONE_OWNER = "ck_trace_folders_one_owner"
_FORMER_OWNER = "fk_trace_folders_former_owner_id_users"
_INDEX = "ix_trace_folders_former_owner_id"


def _name_in_the_files_trigger(owner: str) -> None:
    """Queue a deleted folder's files under the account that *owner* reads."""
    # bounded: DDL only; the trigger runs once for each folder deleted.
    op.execute(f"""
        CREATE OR REPLACE FUNCTION trace_folder_deletion_ask() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO gateway_call_work (kind, subject)
            VALUES ('workflow', json_build_array({owner}, OLD.folder_id)::text);
            RETURN NULL;
        END; $$;
    """)


def upgrade() -> None:
    """Name a folder's former owner, with exactly one of the two set."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.add_column(
        "trace_folders", sa.Column("former_owner_id", sa.Text()), if_not_exists=True
    )
    # bounded: DDL only; a run that ended before the version was written starts again.
    for name in (_FORMER_OWNER, _ONE_OWNER):
        op.execute(f"ALTER TABLE trace_folders DROP CONSTRAINT IF EXISTS {name}")
    op.create_foreign_key(
        op.f(_FORMER_OWNER),
        "trace_folders",
        "users",
        ["former_owner_id"],
        ["user_id"],
        ondelete="CASCADE",
        postgresql_not_valid=True,
    )
    op.alter_column("trace_folders", "owner_id", nullable=True)
    op.create_check_constraint(
        op.f(_ONE_OWNER),
        "trace_folders",
        "num_nonnulls(owner_id, former_owner_id) = 1",
        postgresql_not_valid=True,
    )
    # The table has one row for each workflow, so reading it under the lock is short.
    op.create_index(
        _INDEX,
        "trace_folders",
        ["former_owner_id"],
        if_not_exists=True,
        postgresql_where=sa.text("former_owner_id IS NOT NULL"),
    )
    _name_in_the_files_trigger("coalesce(OLD.owner_id, OLD.former_owner_id)")
    # Release the exclusive lock before reading the folders.
    with op.get_context().autocommit_block():
        for name in (_FORMER_OWNER, _ONE_OWNER):
            # bounded: DDL only; validates under SHARE UPDATE EXCLUSIVE.
            op.execute(f"ALTER TABLE trace_folders VALIDATE CONSTRAINT {name}")


def downgrade() -> None:
    """Restore the owner as required, which refuses while a deleted one is kept."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.alter_column("trace_folders", "owner_id", nullable=False)
    _name_in_the_files_trigger("OLD.owner_id")
    op.drop_index(_INDEX, table_name="trace_folders")
    op.drop_constraint(op.f(_ONE_OWNER), "trace_folders", type_="check")
    op.drop_constraint(op.f(_FORMER_OWNER), "trace_folders", type_="foreignkey")
    op.drop_column("trace_folders", "former_owner_id")
