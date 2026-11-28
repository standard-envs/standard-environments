"""Drop the 16-level cap on a self-hosted model's stated effort levels (Code rule 12:
no incident ever needed it). Revision ID: 9a3e5c71b2d4. Revises: 9c13d708c5b3."""

import sqlalchemy as sa
from alembic import op

revision = "9a3e5c71b2d4"
down_revision = "9c13d708c5b3"
branch_labels = None
depends_on = None

_NAME = "ck_endpoint_models_reasoning_efforts_bounded"
_BOUND = "reasoning_efforts IS NULL OR cardinality(reasoning_efforts) <= 16"


def upgrade() -> None:
    """Remove the effort-count check."""
    op.drop_constraint(op.f(_NAME), "endpoint_models", type_="check")


def downgrade() -> None:
    """Restore the check, refusing while a row states more than 16 effort levels."""
    # Cutting the list loses levels, and a NOT VALID check still rejects that row's
    # next update, so refuse before changing anything.
    if op.get_bind().scalar(
        sa.text(f"SELECT EXISTS (SELECT 1 FROM endpoint_models WHERE NOT ({_BOUND}))")
    ):
        raise RuntimeError(
            "cannot downgrade: a model states more than 16 effort levels"
        )
    op.execute(
        sa.text(f"ALTER TABLE endpoint_models ADD CONSTRAINT {_NAME} CHECK ({_BOUND})")
    )
