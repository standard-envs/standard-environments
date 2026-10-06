"""A self-hosted model stores its server's reasoning style and the owner's choice, and
a run's route freezes it. Revision ID: e7a41c9d2b58. Revises: d52e8fa3c171."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e7a41c9d2b58"
down_revision: str | Sequence[str] | None = "d52e8fa3c171"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ROUTE_CHECK = "ck_job_gateway_routes_sampling_reasoning_bounded"
_MODEL_CHECK = "ck_endpoint_models_sampling_reasoning_bounded"
_STYLE_CHECK = "ck_endpoint_models_reasoning_style_bounded"


def upgrade() -> None:
    """Add the probed style, the owner's choice, and the two frozen route columns."""
    op.add_column("endpoint_models", sa.Column("reasoning_style", sa.Text()))
    op.add_column("endpoint_models", sa.Column("reasoning_always_on", sa.Boolean()))
    op.add_column("endpoint_models", sa.Column("sampling_reasoning", sa.Text()))
    op.create_check_constraint(
        op.f(_STYLE_CHECK),
        "endpoint_models",
        "reasoning_style IS NULL OR length(reasoning_style) BETWEEN 1 AND 100",
    )
    op.create_check_constraint(
        op.f(_MODEL_CHECK),
        "endpoint_models",
        "sampling_reasoning IS NULL OR length(sampling_reasoning) BETWEEN 1 AND 100",
    )
    op.add_column(
        "job_gateway_routes", sa.Column("model_sampling_reasoning", sa.Text())
    )
    op.add_column(
        "job_gateway_routes", sa.Column("judge_model_sampling_reasoning", sa.Text())
    )
    op.create_check_constraint(
        op.f(_ROUTE_CHECK),
        "job_gateway_routes",
        "(model_sampling_reasoning IS NULL OR "
        "length(model_sampling_reasoning) BETWEEN 1 AND 100) AND "
        "(judge_model_sampling_reasoning IS NULL OR "
        "length(judge_model_sampling_reasoning) BETWEEN 1 AND 100)",
    )


def downgrade() -> None:
    """Drop the five columns; a run then reads as having frozen no reasoning."""
    op.drop_constraint(op.f(_ROUTE_CHECK), "job_gateway_routes", type_="check")
    op.drop_column("job_gateway_routes", "judge_model_sampling_reasoning")
    op.drop_column("job_gateway_routes", "model_sampling_reasoning")
    op.drop_constraint(op.f(_MODEL_CHECK), "endpoint_models", type_="check")
    op.drop_constraint(op.f(_STYLE_CHECK), "endpoint_models", type_="check")
    op.drop_column("endpoint_models", "sampling_reasoning")
    op.drop_column("endpoint_models", "reasoning_always_on")
    op.drop_column("endpoint_models", "reasoning_style")
