"""Mark the one workflow that keeps refinement's sessions, and link each run kept there
to the workflow it is of, which takes the run and its files with it."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9c4e17d2a8b6"
down_revision: str | None = "c41d7e9a5b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MARKED = "uq_trace_folders_keeps_refinement"
_SOURCE = "fk_trace_runs_source_workflow_id_trace_folders"
_TRIGGER = "kept_session_run_deletion_ask"
#: The indexes on the runs, each with its column and whether it is unique.
_INDEXES = (
    ("ix_trace_runs_source_workflow_id", "source_workflow_id", False),
    ("uq_trace_runs_source_job_id", "source_job_id", True),
)


def upgrade() -> None:
    """Add the mark, the link and the trigger, then index and check the runs unlocked;
    a run that stopped before the version was written starts again."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    # A constant default is kept in the catalog, so no row is rewritten.
    op.add_column(
        "trace_folders",
        sa.Column(
            "keeps_refinement", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        if_not_exists=True,
    )
    # The table has one row for each workflow, so reading it under the lock is short.
    op.create_index(
        _MARKED,
        "trace_folders",
        ["keeps_refinement"],
        unique=True,
        if_not_exists=True,
        postgresql_where=sa.text("keeps_refinement"),
    )
    for _, column, _ in _INDEXES:
        op.add_column("trace_runs", sa.Column(column, sa.Uuid()), if_not_exists=True)
    # bounded: DDL only; no row has a source yet.
    op.execute(f"ALTER TABLE trace_runs DROP CONSTRAINT IF EXISTS {_SOURCE}")
    op.create_foreign_key(
        op.f(_SOURCE),
        "trace_runs",
        "trace_folders",
        ["source_workflow_id"],
        ["folder_id"],
        ondelete="CASCADE",
        postgresql_not_valid=True,
    )
    # A run goes with its source while the workflow that kept it stays, so its own folder
    # is asked for. When that workflow goes, its row is gone by now and its trigger has
    # asked for everything.
    # bounded: DDL only; the trigger runs once for each kept run deleted.
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {_TRIGGER}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO gateway_call_work (kind, subject)
            SELECT 'workflow', json_build_array(
                coalesce(owner_id, former_owner_id), folder_id, OLD.lane, OLD.folder
            )::text
            FROM trace_folders WHERE folder_id = OLD.workflow_id;
            RETURN NULL;
        END; $$;
        CREATE OR REPLACE TRIGGER {_TRIGGER}
        AFTER DELETE ON trace_runs
        FOR EACH ROW WHEN (OLD.source_workflow_id IS NOT NULL)
        EXECUTE FUNCTION {_TRIGGER}();
    """)
    with op.get_context().autocommit_block():
        for name, column, unique in _INDEXES:
            _index_without_a_lock(name, column, unique)
        # bounded: DDL only; validates under SHARE UPDATE EXCLUSIVE.
        op.execute(f"ALTER TABLE trace_runs VALIDATE CONSTRAINT {_SOURCE}")


def _index_without_a_lock(name: str, column: str, unique: bool) -> None:
    """Index the runs that have *column*, over what a broken-off build left."""
    if not op.get_context().as_sql:
        # bounded: single-row pg_index catalog lookup by index name
        valid = op.get_bind().scalar(
            sa.text(
                "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"
            ),
            {"name": name},
        )
        if valid is False:
            op.drop_index(name, table_name="trace_runs", postgresql_concurrently=True)
    op.create_index(
        name,
        "trace_runs",
        [column],
        unique=unique,
        if_not_exists=True,
        postgresql_concurrently=True,
        postgresql_where=sa.text(f"{column} IS NOT NULL"),
    )


def downgrade() -> None:
    """Drop the mark, the link and the trigger; the kept runs stay as ordinary ones."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    # bounded: DDL only; drops the trigger and its function and touches no rows.
    op.execute(f"DROP TRIGGER {_TRIGGER} ON trace_runs")
    op.execute(f"DROP FUNCTION {_TRIGGER}()")  # bounded: DDL only
    for _, column, _ in _INDEXES:
        # Its index and its foreign key go with it.
        op.drop_column("trace_runs", column)
    op.drop_column("trace_folders", "keeps_refinement")
