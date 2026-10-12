"""Retain Harbor analysis documents and hosted wrappers in CAS."""

import sqlalchemy as sa
from alembic import op

from ge_api.db.base import PG_DIGEST_REGEX

revision = "a21c78de903f"
down_revision = "9b4d2f6a8c15"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add nullable references without rewriting historical reports."""
    for name in ("report_digest", "bundle_digest"):
        op.add_column("trial_analyses", sa.Column(name, sa.Text(), nullable=True))
        op.create_check_constraint(
            f"{name}_format",
            "trial_analyses",
            f"{name} IS NULL OR {name} ~ '{PG_DIGEST_REGEX}'",
        )


def downgrade() -> None:
    """Remove document references while retaining structured reports."""
    for name in ("report_digest", "bundle_digest"):
        op.drop_constraint(f"{name}_format", "trial_analyses", type_="check")
        op.drop_column("trial_analyses", name)
