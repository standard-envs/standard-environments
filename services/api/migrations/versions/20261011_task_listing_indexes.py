"""Index current task pages in catalog and owner order without blocking writes."""

import sqlalchemy as sa
from alembic import op

revision = "8c12e7d4a690"
down_revision = "3f1c9d2e7a40"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_tasks_current_recent", [sa.text("created_at DESC"), sa.text("task_id DESC")]),
    (
        "ix_tasks_owner_current_recent",
        ["contributor_id", sa.text("created_at DESC"), sa.text("task_id DESC")],
    ),
)


def upgrade() -> None:
    """Retry interrupted concurrent builds, retaining an already completed index."""
    with op.get_context().autocommit_block():
        for name, columns in INDEXES:
            valid = (
                None
                if op.get_context().as_sql
                else op.get_bind()
                .execute(
                    sa.text(
                        "SELECT indisvalid FROM pg_index "
                        "WHERE indexrelid = to_regclass(:name)"
                    ),
                    {"name": name},
                )
                .scalar()
            )
            if valid is False:
                op.drop_index(name, postgresql_concurrently=True)
            op.create_index(
                name,
                "tasks",
                columns,
                postgresql_where=sa.text("superseded_by_task_id IS NULL"),
                postgresql_concurrently=True,
                if_not_exists=True,
            )


def downgrade() -> None:
    """Remove only the two task-page indexes."""
    with op.get_context().autocommit_block():
        for name, _columns in reversed(INDEXES):
            op.drop_index(name, postgresql_concurrently=True, if_exists=True)
