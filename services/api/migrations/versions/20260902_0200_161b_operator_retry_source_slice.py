"""Permit one maximum run-group source slice in operator retry authority."""

from collections.abc import Sequence

from alembic import op

revision: str = "161b1a2b3c4d"
down_revision: str | Sequence[str] | None = "154g1a2b3c4d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    name = op.f("ck_run_group_operator_retry_requests_max_replacements_bounded")
    op.drop_constraint(name, "run_group_operator_retry_requests", type_="check")
    op.create_check_constraint(
        name,
        "run_group_operator_retry_requests",
        "max_replacements BETWEEN 1 AND 256",
    )


def downgrade() -> None:
    name = op.f("ck_run_group_operator_retry_requests_max_replacements_bounded")
    op.drop_constraint(name, "run_group_operator_retry_requests", type_="check")
    op.create_check_constraint(
        name,
        "run_group_operator_retry_requests",
        "max_replacements BETWEEN 1 AND 100",
        postgresql_not_valid=True,
    )
