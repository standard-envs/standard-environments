"""Persist the admitted gateway wire protocol through worker launch."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "152a1b2c3d4e"
down_revision: str | Sequence[str] | None = "408a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "job_gateway_routes",
        sa.Column(
            "protocol",
            sa.Text(),
            server_default="openai_compatible",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f("ck_job_gateway_routes_protocol_supported"),
        "job_gateway_routes",
        "protocol IN ('openai_compatible')",
    )
    op.alter_column("job_gateway_routes", "protocol", server_default=None)


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_job_gateway_routes_protocol_supported"),
        "job_gateway_routes",
        type_="check",
    )
    op.drop_column("job_gateway_routes", "protocol")
