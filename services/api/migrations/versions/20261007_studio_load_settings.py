"""A Studio model stores the settings its last load reported, and a run's route freezes
them with its lanes. Revision ID: f3b82d6a1c47. Revises: f1c62d8a3e47."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "f3b82d6a1c47"
down_revision: str | Sequence[str] | None = "f1c62d8a3e47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MODEL_CHECK = "ck_endpoint_models_load_settings_bounded"
_ROUTE_CHECK = "ck_job_gateway_routes_model_load_settings_bounded"
_TEXT = ("cache_type_kv", "speculative_type", "gpu_memory_mode")
_ARGUMENTS = "llama_extra_args"
_MAX_ARGUMENT_CHARACTERS = 32768


def _bounds(prefix: str) -> str:
    """The length checks for one table's load-setting columns."""
    text = [
        f"({prefix}{name} IS NULL OR length({prefix}{name}) BETWEEN 1 AND 100)"
        for name in _TEXT
    ]
    arguments = (
        f"({prefix}{_ARGUMENTS} IS NULL OR "
        f"length(array_to_string({prefix}{_ARGUMENTS}, '')) <= {_MAX_ARGUMENT_CHARACTERS})"
    )
    return " AND ".join([*text, arguments])


def _add(table: str, prefix: str) -> None:
    """Add one table's load-setting columns."""
    for name in _TEXT:
        op.add_column(table, sa.Column(f"{prefix}{name}", sa.Text()))
    op.add_column(table, sa.Column(f"{prefix}{_ARGUMENTS}", ARRAY(sa.Text())))


def _drop(table: str, prefix: str) -> None:
    """Drop one table's load-setting columns."""
    op.drop_column(table, f"{prefix}{_ARGUMENTS}")
    for name in reversed(_TEXT):
        op.drop_column(table, f"{prefix}{name}")


def upgrade() -> None:
    """Add the four settings to a model and to a route, and a route's lanes."""
    _add("endpoint_models", "load_")
    op.create_check_constraint(op.f(_MODEL_CHECK), "endpoint_models", _bounds("load_"))
    _add("job_gateway_routes", "model_load_")
    op.add_column("job_gateway_routes", sa.Column("model_parallel_slots", sa.Integer()))
    op.create_check_constraint(
        op.f(_ROUTE_CHECK),
        "job_gateway_routes",
        _bounds("model_load_")
        + " AND (model_parallel_slots IS NULL OR model_parallel_slots > 0)",
    )


def downgrade() -> None:
    """Drop the nine columns; a model and a run then read as having set none."""
    op.drop_constraint(op.f(_ROUTE_CHECK), "job_gateway_routes", type_="check")
    op.drop_column("job_gateway_routes", "model_parallel_slots")
    _drop("job_gateway_routes", "model_load_")
    op.drop_constraint(op.f(_MODEL_CHECK), "endpoint_models", type_="check")
    _drop("endpoint_models", "load_")
