"""Admit the source-proven Anthropic-compatible gateway protocol."""

from collections.abc import Sequence

from alembic import op

revision: str = "152b1c2d3e4f"
down_revision: str | Sequence[str] | None = "154f2a3b4c5e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        op.f("ck_job_gateway_routes_protocol_supported"),
        "job_gateway_routes",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_job_gateway_routes_protocol_supported"),
        "job_gateway_routes",
        "protocol IN ('openai_compatible', 'anthropic_compatible')",
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_gateway_routes
            WHERE protocol = 'anthropic_compatible'
          ) THEN
            RAISE EXCEPTION
              'cannot downgrade: Anthropic-compatible gateway routes exist';
          END IF;
        END $$
        """
    )
    op.drop_constraint(
        op.f("ck_job_gateway_routes_protocol_supported"),
        "job_gateway_routes",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_job_gateway_routes_protocol_supported"),
        "job_gateway_routes",
        "protocol IN ('openai_compatible')",
    )
