"""Let a serving-provider row hold calls with no token counts (issue 1610).
Revision ID: 5d2e8b7c1f43. Revises: f0d2dd002eee."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5d2e8b7c1f43"
down_revision: str | None = "f0d2dd002eee"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Make prompt_tokens nullable: a direct-lane client counts calls, not tokens."""
    op.alter_column(
        "job_serving_providers",
        "prompt_tokens",
        existing_type=sa.BigInteger(),
        nullable=True,
    )


def downgrade() -> None:
    """Delete rows with null prompt tokens, then require prompt tokens again.
    The trials keep their counts; a job's rows return only if it is ingested again."""
    op.execute("DELETE FROM job_serving_providers WHERE prompt_tokens IS NULL")
    op.alter_column(
        "job_serving_providers",
        "prompt_tokens",
        existing_type=sa.BigInteger(),
        nullable=False,
    )
