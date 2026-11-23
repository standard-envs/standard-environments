"""Add the stored Analyze outcome's refusal bit and queue its families.

Revision ID: 5e7a1c9d2b4f. Revises: 9e4b7a1c3d62.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5e7a1c9d2b4f"
down_revision: str | None = "c8204f59a7e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Queue every family holding a scored refusal, as the no-answer migration did.
QUEUE_REFUSAL_FAMILIES = (
    "INSERT INTO score_refresh_queue(task_org, task_name) "
    "SELECT t.org, t.name FROM trials r JOIN job_submissions j ON j.job_id = r.job_id "
    "JOIN tasks t ON t.task_id = j.task_id "
    "WHERE r.harbor_payload->>'_ge_score_reason' = 'refusal' "
    "UNION SELECT t.org, t.name FROM trials r JOIN tasks t ON t.task_id = r.task_id "
    "WHERE r.harbor_payload->>'_ge_score_reason' = 'refusal'"
)


def upgrade() -> None:
    """Add the constant default, then let the key-ordered refresh fill it."""
    op.add_column(
        "trial_outcomes",
        sa.Column("refusal", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    # Commit the ADD COLUMN lock, then queue outside that transaction.
    with op.get_context().autocommit_block():
        op.execute(QUEUE_REFUSAL_FAMILIES)


def downgrade() -> None:
    """Drop the derived bit; the stored boards rebuild on their next refresh."""
    op.drop_column("trial_outcomes", "refusal")
