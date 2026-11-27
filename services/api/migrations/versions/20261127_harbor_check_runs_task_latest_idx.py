"""Index harbor_check_runs for latest-run lookup per task without blocking writes."""

import sqlalchemy as sa
from alembic import op

revision = "f3c8a1e47b09"
down_revision = "d4b7e2a19c03"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_harbor_check_runs_task_latest"


def upgrade() -> None:
    """Build latest-run lookup index concurrently, retrying any invalid build."""
    with op.get_context().autocommit_block():
        valid = (
            None
            if op.get_context().as_sql
            else op.get_bind()
            .execute(
                sa.text(
                    "SELECT indisvalid FROM pg_index "
                    "WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": INDEX_NAME},
            )
            .scalar()
        )
        if valid is False:
            op.drop_index(INDEX_NAME, postgresql_concurrently=True)
        op.create_index(
            INDEX_NAME,
            "harbor_check_runs",
            [
                "task_id",
                sa.desc("active"),
                sa.desc("created_at"),
                sa.desc("job_id"),
            ],
            postgresql_where=sa.text("draft_revision_id IS NULL"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    """Drop the latest-run lookup index transactionally."""
    op.drop_index(
        INDEX_NAME,
        table_name="harbor_check_runs",
        if_exists=True,
    )
