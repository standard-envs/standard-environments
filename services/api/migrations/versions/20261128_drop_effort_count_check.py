"""Drop the 16-level cap on a self-hosted model's stated effort levels (Code rule 12:
no incident ever needed it). Revision ID: 9a3e5c71b2d4. Revises: 75f64c52890d."""

import sqlalchemy as sa
from alembic import op

revision = "9a3e5c71b2d4"
down_revision = "75f64c52890d"
branch_labels = None
depends_on = None

_NAME = "ck_endpoint_models_reasoning_efforts_bounded"
_BOUND = "reasoning_efforts IS NULL OR cardinality(reasoning_efforts) <= 16"


def upgrade() -> None:
    """Remove the effort-count check."""
    op.drop_constraint(op.f(_NAME), "endpoint_models", type_="check")


def downgrade() -> None:
    """Restore the check NOT VALID: new writes are bounded, longer lists are kept."""
    op.execute(
        sa.text(
            f"ALTER TABLE endpoint_models ADD CONSTRAINT {_NAME} "
            f"CHECK ({_BOUND}) NOT VALID"
        )
    )
