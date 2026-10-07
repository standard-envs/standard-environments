"""Persist Studio settings, load reservations and the frozen judge context."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "f8b52da03c69"
down_revision = "f3b82d6a1c47"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Remember load settings and freeze the judge window beside the entry window."""
    op.add_column(
        "job_gateway_routes",
        sa.Column("judge_model_context_length", sa.Integer(), nullable=True),
    )
    op.add_column(
        "model_endpoints",
        sa.Column("studio_load_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "endpoint_models", sa.Column("requested_load_options", JSONB(), nullable=True)
    )


def downgrade() -> None:
    """Remove saved preferences without changing observed model facts."""
    op.drop_column("job_gateway_routes", "judge_model_context_length")
    op.drop_column("endpoint_models", "requested_load_options")
    op.drop_column("model_endpoints", "studio_load_expires_at")
