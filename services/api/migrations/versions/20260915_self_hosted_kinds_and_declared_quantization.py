"""Unsloth Studio and llama.cpp server kinds; declared GGUF quantization."""

import sqlalchemy as sa
from alembic import op

revision = "d4e5f6a7b8c9"
down_revision = "c1b90f44d720"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # PostgreSQL 12+ accepts ADD VALUE inside a transaction; the new labels
    # are only used by later transactions.
    op.execute("ALTER TYPE server_kind ADD VALUE IF NOT EXISTS 'unsloth_studio'")
    op.execute("ALTER TYPE server_kind ADD VALUE IF NOT EXISTS 'llamacpp'")
    op.add_column("endpoint_models", sa.Column("declared_quantization", sa.Text()))
    op.create_check_constraint(
        op.f("ck_endpoint_models_declared_quantization_bounded"),
        "endpoint_models",
        "declared_quantization IS NULL OR "
        "length(declared_quantization) BETWEEN 1 AND 100",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_endpoint_models_declared_quantization_bounded"),
        "endpoint_models",
        type_="check",
    )
    op.drop_column("endpoint_models", "declared_quantization")
    # An enum label cannot be dropped; rows carrying one fall back to unprobed.
    op.execute(
        "UPDATE model_endpoints SET server_kind = NULL "
        "WHERE server_kind IN ('unsloth_studio', 'llamacpp')"
    )
