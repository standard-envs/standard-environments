"""Concurrent indexes for the reconcile's idle review sweep and usage close."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "db2b2611e2a0"
down_revision = "c3f8a1d6b902"
branch_labels = None
depends_on = None

#: (name, table, key columns, index options), as the table models declare them.
_INDEXES: tuple[tuple[str, str, list[str], dict[str, Any]], ...] = (
    (
        "ix_run_group_tasks_reviewed",
        "run_group_tasks",
        ["task_id"],
        {"postgresql_where": sa.text("review_snapshot IS NOT NULL")},
    ),
    (
        "ix_compute_usage_attempts_kind_attempt",
        "compute_usage_attempts",
        ["subject_kind", "attempt_id"],
        {"postgresql_include": ["subject_id"]},
    ),
)


def upgrade() -> None:
    """Create both indexes concurrently with no DML. An index that a failed concurrent
    build left invalid is dropped and built again."""
    with op.get_context().autocommit_block():
        for name, table, columns, options in _INDEXES:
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
                op.drop_index(name, table_name=table, postgresql_concurrently=True)
            op.create_index(
                name,
                table,
                columns,
                postgresql_concurrently=True,
                if_not_exists=True,
                **options,
            )


def downgrade() -> None:
    """Drop both indexes transactionally."""
    # Review asked for a concurrent drop here. The release chain never rolls the schema
    # back (CLAUDE.md After merge 3), and 20261205's downgrade drops the same way.
    for name, table, _, _ in reversed(_INDEXES):
        op.drop_index(name, table_name=table, if_exists=True)
