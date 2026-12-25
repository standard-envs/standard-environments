"""Give the sessions collected of refinement jobs a row that is nobody's workflow, and
drop what the refinement service's copies of them needed (ADR-0099)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e2a64c0b97f3"
down_revision: str | None = "5b8f2c6e1d94"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ONE_OWNER = "ck_trace_folders_one_owner"
_OWNERS = "num_nonnulls(owner_id, former_owner_id)"
_REMOVALS = "data_removals"
_OF_WORKFLOW = "uq_data_removals_owner_id_workflow_id"
_OF_LANES = "uq_data_removals_owner_id_workflow_id_kept_in"


def _name_files_under(old: str, kept: str) -> None:
    """Have both triggers ask for a deleted folder's files under the names given."""
    # bounded: DDL only; each runs once for a folder or a collected run deleted.
    op.execute(f"""
        CREATE OR REPLACE FUNCTION trace_folder_deletion_ask() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO gateway_call_work (kind, subject)
            VALUES ('workflow', json_build_array({old}, OLD.folder_id)::text);
            RETURN NULL;
        END; $$;
        CREATE OR REPLACE FUNCTION kept_session_run_deletion_ask() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO gateway_call_work (kind, subject)
            SELECT 'workflow', json_build_array(
                {kept}, folder_id, OLD.lane, OLD.folder
            )::text
            FROM trace_folders WHERE folder_id = OLD.workflow_id;
            RETURN NULL;
        END; $$;
    """)


def upgrade() -> None:
    """Take the mark from a workflow that has it, which stays its owner's, and allow one
    marked row with no owner. A run that stopped in between starts again."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    # bounded: one row at most, by its unique index.
    op.execute(
        "UPDATE trace_folders SET keeps_refinement = false "
        "WHERE keeps_refinement AND num_nonnulls(owner_id, former_owner_id) = 1"
    )
    # A constant default is kept in the catalog, so no row is rewritten.
    op.add_column(
        "trace_folders",
        sa.Column("collecting", sa.Boolean(), nullable=False, server_default=sa.false()),
        if_not_exists=True,
    )
    op.drop_constraint(op.f(_ONE_OWNER), "trace_folders", type_="check", if_exists=True)
    op.create_check_constraint(
        op.f(_ONE_OWNER),
        "trace_folders",
        f"{_OWNERS} = CASE WHEN keeps_refinement THEN 0 ELSE 1 END",
        postgresql_not_valid=True,
    )
    _name_files_under(
        "coalesce(OLD.owner_id, OLD.former_owner_id, 'app')",
        "coalesce(owner_id, former_owner_id, 'app')",
    )
    # Release the exclusive lock before reading the folders.
    with op.get_context().autocommit_block():
        # bounded: DDL only; validates under SHARE UPDATE EXCLUSIVE.
        op.execute(f"ALTER TABLE trace_folders VALIDATE CONSTRAINT {_ONE_OWNER}")
    _one_row_for_each_removal()


def _one_row_for_each_removal() -> None:
    """Drop the lanes' columns with their rows, in the transaction of the stamp."""
    # bounded: at most one row for each deleted workflow, and none until a job has run.
    op.execute(f"DELETE FROM {_REMOVALS} WHERE kept_in IS NOT NULL")
    # One row for each deletion, so the index is built in moments under the lock.
    op.create_unique_constraint(
        op.f(_OF_WORKFLOW),
        _REMOVALS,
        ["owner_id", "workflow_id"],
        postgresql_nulls_not_distinct=True,
    )
    op.drop_constraint(op.f(_OF_LANES), _REMOVALS, type_="unique")
    op.drop_column(_REMOVALS, "lanes")
    op.drop_column(_REMOVALS, "kept_in")


def downgrade() -> None:
    """Require an owner of every folder again, which refuses while the sessions have
    their row: it is nobody's to give them to."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.drop_constraint(op.f(_ONE_OWNER), "trace_folders", type_="check")
    op.create_check_constraint(op.f(_ONE_OWNER), "trace_folders", f"{_OWNERS} = 1")
    op.drop_column("trace_folders", "collecting")
    _name_files_under(
        "coalesce(OLD.owner_id, OLD.former_owner_id)",
        "coalesce(owner_id, former_owner_id)",
    )
    op.add_column(_REMOVALS, sa.Column("kept_in", sa.Uuid()))
    op.add_column(_REMOVALS, sa.Column("lanes", sa.ARRAY(sa.Text())))
    op.create_unique_constraint(
        op.f(_OF_LANES),
        _REMOVALS,
        ["owner_id", "workflow_id", "kept_in"],
        postgresql_nulls_not_distinct=True,
    )
    op.drop_constraint(op.f(_OF_WORKFLOW), _REMOVALS, type_="unique")
