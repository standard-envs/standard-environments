"""Store explicit follow-origin settings (`manual` or `auto`, null to inherit) on users,
custom benchmarks, and forked tasks. Revision ID: 4f8c2e19a7b3."""

import sqlalchemy as sa
from alembic import op

revision = "4f8c2e19a7b3"
down_revision = "7c41e9a2d5b8"
branch_labels = None
depends_on = None

_CLOSED = "follow_origin IS NULL OR follow_origin IN ('manual', 'auto')"
_FORK_ONLY = "follow_origin IS NULL OR forked_from_digest IS NOT NULL"


def upgrade() -> None:
    """Add nullable `follow_origin` columns and closed-set check constraints."""
    for table in ("users", "custom_benchmarks", "tasks"):
        op.add_column(table, sa.Column("follow_origin", sa.Text(), nullable=True))
        op.create_check_constraint(
            op.f(f"ck_{table}_follow_origin_closed"), table, _CLOSED
        )
    op.create_check_constraint(
        op.f("ck_tasks_follow_origin_fork_only"), "tasks", _FORK_ONLY
    )


def downgrade() -> None:
    """Drop the `follow_origin` check constraints and columns."""
    op.drop_constraint(op.f("ck_tasks_follow_origin_fork_only"), "tasks", type_="check")
    for table in ("tasks", "custom_benchmarks", "users"):
        op.drop_constraint(
            op.f(f"ck_{table}_follow_origin_closed"), table, type_="check"
        )
        op.drop_column(table, "follow_origin")
