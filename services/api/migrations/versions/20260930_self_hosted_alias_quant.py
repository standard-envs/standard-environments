"""Self-hosted aliases carry the quant: a moved row keeps its pre-quant name, and the
model's stated reasoning is kept on the row and frozen on its job route."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "20a1b2c3d4e5"
down_revision: str | None = "184c1d2e3f40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "endpoint_models", sa.Column("legacy_gateway_alias", sa.Text(), nullable=True)
    )
    op.create_unique_constraint(
        op.f("uq_endpoint_models_legacy_gateway_alias"),
        "endpoint_models",
        ["legacy_gateway_alias"],
    )
    op.create_check_constraint(
        op.f("ck_endpoint_models_legacy_gateway_alias_shape"),
        "endpoint_models",
        "legacy_gateway_alias IS NULL OR "
        "legacy_gateway_alias ~ '^sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$'",
    )
    op.add_column(
        "endpoint_models",
        sa.Column("reasoning_efforts", ARRAY(sa.Text()), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_endpoint_models_reasoning_efforts_bounded"),
        "endpoint_models",
        "reasoning_efforts IS NULL OR cardinality(reasoning_efforts) <= 16",
    )
    op.add_column(
        "endpoint_models",
        sa.Column("default_reasoning_effort", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_endpoint_models_default_reasoning_effort_bounded"),
        "endpoint_models",
        "default_reasoning_effort IS NULL OR "
        "length(default_reasoning_effort) BETWEEN 1 AND 100",
    )
    op.add_column(
        "job_gateway_routes",
        sa.Column("model_supports_reasoning", sa.Boolean(), nullable=True),
    )
    op.add_column(
        "job_gateway_routes",
        sa.Column("model_default_reasoning_effort", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_job_gateway_routes_model_default_reasoning_effort_bounded"),
        "job_gateway_routes",
        "model_default_reasoning_effort IS NULL OR "
        "length(model_default_reasoning_effort) BETWEEN 1 AND 100",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_job_gateway_routes_model_default_reasoning_effort_bounded"),
        "job_gateway_routes",
        type_="check",
    )
    op.drop_column("job_gateway_routes", "model_default_reasoning_effort")
    op.drop_column("job_gateway_routes", "model_supports_reasoning")
    op.drop_constraint(
        op.f("ck_endpoint_models_default_reasoning_effort_bounded"),
        "endpoint_models",
        type_="check",
    )
    op.drop_column("endpoint_models", "default_reasoning_effort")
    op.drop_constraint(
        op.f("ck_endpoint_models_reasoning_efforts_bounded"),
        "endpoint_models",
        type_="check",
    )
    op.drop_column("endpoint_models", "reasoning_efforts")
    op.drop_constraint(
        op.f("ck_endpoint_models_legacy_gateway_alias_shape"),
        "endpoint_models",
        type_="check",
    )
    op.drop_constraint(
        op.f("uq_endpoint_models_legacy_gateway_alias"),
        "endpoint_models",
        type_="unique",
    )
    op.drop_column("endpoint_models", "legacy_gateway_alias")
