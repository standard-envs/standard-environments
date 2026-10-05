"""Store a self-hosted model's sampling and freeze it on each job's gateway route."""

import sqlalchemy as sa
from alembic import op

revision = "d3f4a7b9c015"
down_revision = "b95e8a0c7d21"
branch_labels = None
depends_on = None

#: One column per sampling field, on the model and (frozen) on the job route,
#: there once for the agent's model and once for a self-hosted judge.
_COLUMNS = (
    ("temperature", sa.Float),
    ("top_p", sa.Float),
    ("top_k", sa.Integer),
)
_TABLES = (
    ("endpoint_models", "sampling_"),
    ("job_gateway_routes", "model_sampling_"),
    ("job_gateway_routes", "judge_model_sampling_"),
)


def upgrade() -> None:
    """Add the nullable sampling columns; NULL is the server's own default."""
    for table, prefix in _TABLES:
        for name, column_type in _COLUMNS:
            op.add_column(table, sa.Column(f"{prefix}{name}", column_type))


def downgrade() -> None:
    """Drop the columns; a run's recorded sampling is lost with them."""
    for table, prefix in _TABLES:
        for name, _ in _COLUMNS:
            op.drop_column(table, f"{prefix}{name}")
