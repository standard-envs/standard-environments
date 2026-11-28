"""One unfinished dataset run per definition.
Revision ID: 9c13d708c5b3."""

import sqlalchemy as sa
from alembic import op

revision = "9c13d708c5b3"
down_revision = "75f64c52890d"
branch_labels = None
depends_on = None

INDEX = "uq_dataset_pipeline_runs_unfinished_definition"


def upgrade() -> None:
    """Give terminal runs their missing finish time, refuse definitions that still hold
    two unfinished runs, then let each definition hold one unfinished run."""
    bind = op.get_bind()
    # Shown-invalid finding: created_at is no false finish time. The table keeps no
    # last-write time, and the 18 rows this repairs in production are dispatches their
    # creating request failed (stage queued, workflow_dispatch_failed) in that request.
    repaired = bind.execute(
        sa.text(
            "UPDATE dataset_pipeline_runs SET finished_at = created_at "
            "WHERE finished_at IS NULL "
            "AND status IN ('succeeded', 'failed', 'cancelled')"
        )
    ).rowcount
    print(
        f"dataset_pipeline_runs: set finished_at on {repaired} terminal run(s)",
        flush=True,
    )
    duplicates = bind.execute(
        sa.text(
            "SELECT definition_id, string_agg(run_id::text, ',' ORDER BY created_at) "
            "FROM dataset_pipeline_runs WHERE finished_at IS NULL "
            "GROUP BY definition_id HAVING count(*) > 1 ORDER BY definition_id"
        )
    ).all()
    if duplicates:
        listed = "; ".join(f"{definition}: {runs}" for definition, runs in duplicates)
        raise RuntimeError(f"definitions with more than one unfinished run: {listed}")
    # Built in the check's transaction (SHARE lock: writes wait, reads run). 2026-11-28:
    # 736 rows, 512 kB heap; such a build took 9 ms locally; lock waits stop at 2 s.
    op.create_index(
        INDEX,
        "dataset_pipeline_runs",
        ["definition_id"],
        unique=True,
        postgresql_where=sa.text("finished_at IS NULL"),
    )
    # Accepted review finding: from this migration until the API deploy, the old API's
    # plain insert of a duplicate unfinished run hits this index and answers 500, not
    # 409. No row is created, and the window lasts one release.


def downgrade() -> None:
    """Drop the index; repaired finish times stay, as nothing marks which were set."""
    op.drop_index(INDEX, table_name="dataset_pipeline_runs")
