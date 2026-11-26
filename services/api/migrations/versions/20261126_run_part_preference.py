"""Publish only the preference from each keyed run part.
Revision ID: e91a76c4b2d8."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "e91a76c4b2d8"
down_revision = "f6b967361a4f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Backfill existing parts and derive the projection on every later write."""
    op.add_column(
        "run_list_parts",
        sa.Column(
            "has_preference", sa.Boolean(),
            sa.Computed("body ? 'human_preference'", persisted=True),
            nullable=False,
        ),
    )
    op.add_column(
        "run_list_parts",
        sa.Column(
            "preference",
            JSONB,
            sa.Computed(
                "CASE WHEN body ? 'human_preference' THEN "
                "jsonb_set('{}'::jsonb, '{human_preference}', "
                "body -> 'human_preference') END",
                persisted=True,
            ),
            nullable=True,
        ),
    )


def downgrade() -> None:
    """Remove the preference-only projection."""
    op.drop_column("run_list_parts", "preference")
    op.drop_column("run_list_parts", "has_preference")
