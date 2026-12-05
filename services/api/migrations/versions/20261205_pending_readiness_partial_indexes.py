"""Build concurrent partial indexes for pending (`run_readiness IS NULL`) member rows
so startup recovery reads only pending rows without scanning member tables (STA-441)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c8f4a2e91b03"
down_revision = "a9d6e3c7b205"
branch_labels = None
depends_on = None

_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    (
        "ix_canonical_task_members_pending_readiness",
        "canonical_dataset_task_members",
        ["dataset_id"],
    ),
    (
        "ix_custom_benchmark_task_members_pending_readiness",
        "custom_benchmark_task_members",
        ["org", "name"],
    ),
)
_WHERE = sa.text("run_readiness IS NULL")


def upgrade() -> None:
    """Create both partial pending-readiness indexes concurrently with no DML."""
    with op.get_context().autocommit_block():
        for name, table, columns in _INDEXES:
            valid = (
                None
                if op.get_context().as_sql
                else op.get_bind()
                .execute(  # bounded: single-row pg_index catalog lookup by index name
                    sa.text(
                        "SELECT indisvalid FROM pg_index "
                        "WHERE indexrelid = to_regclass(:name)"
                    ),
                    {"name": name},
                )
                .scalar()
            )
            if valid is False:
                op.drop_index(
                    name,
                    table_name=table,
                    postgresql_concurrently=True,
                )
            op.create_index(
                name,
                table,
                columns,
                postgresql_where=_WHERE,
                postgresql_concurrently=True,
                if_not_exists=True,
            )


def downgrade() -> None:
    """Drop both partial pending-readiness indexes transactionally."""
    for name, table, _ in reversed(_INDEXES):
        op.drop_index(
            name,
            table_name=table,
            postgresql_where=_WHERE,
            if_exists=True,
        )
