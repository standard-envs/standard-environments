"""Drop the 16-level cap on a self-hosted model's stated effort levels (Code rule 12:
no incident ever needed it). Revision ID: 9a3e5c71b2d4. Revises: b4d81f3c6e27."""

import sqlalchemy as sa
from alembic import op

revision = "9a3e5c71b2d4"
down_revision = "b4d81f3c6e27"
branch_labels = None
depends_on = None

_NAME = "ck_endpoint_models_reasoning_efforts_bounded"
_BOUND = "reasoning_efforts IS NULL OR cardinality(reasoning_efforts) <= 16"


def upgrade() -> None:
    """Remove the effort-count check."""
    op.drop_constraint(op.f(_NAME), "endpoint_models", type_="check")


def downgrade() -> None:
    """Cut each longer list to its first 16 levels, then restore the check."""
    op.execute(
        sa.text(
            "UPDATE endpoint_models SET reasoning_efforts = reasoning_efforts[1:16] "
            "WHERE cardinality(reasoning_efforts) > 16"
        )
    )
    op.create_check_constraint(op.f(_NAME), "endpoint_models", _BOUND)
