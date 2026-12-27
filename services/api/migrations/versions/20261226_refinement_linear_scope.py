"""Keep the initial planner's Linear references on its round (STA-1667)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5bc19d87a26"
down_revision: str | None = "95d8a3c47f26"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Leave existing rounds without planning evidence."""
    op.add_column("refinement_rounds", sa.Column("linear_job_id", sa.Uuid()))
    op.add_column("refinement_rounds", sa.Column("linear_targets", sa.ARRAY(sa.Text())))
    op.add_column("refinement_rounds", sa.Column("linear_credential_id", sa.Uuid()))
    op.add_column("refinement_rounds", sa.Column("linear_secret_ref", sa.Text()))


def downgrade() -> None:
    """Discard Linear evidence while keeping admitted jobs and repository pins."""
    op.drop_column("refinement_rounds", "linear_secret_ref")
    op.drop_column("refinement_rounds", "linear_credential_id")
    op.drop_column("refinement_rounds", "linear_targets")
    op.drop_column("refinement_rounds", "linear_job_id")
