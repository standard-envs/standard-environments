"""A job's judge share of its launch estimate is never negative, like the estimate's.
Revision ID: a3b9ae3e60fa. Revises: f4b9c2e71a83."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "a3b9ae3e60fa"
down_revision: str | None = "f4b9c2e71a83"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "ck_job_submissions_judge_estimated_usd_non_negative"


def upgrade() -> None:
    """Add the CHECK unvalidated, then validate it once the add's lock is released; a
    rerun after a failed VALIDATE first drops the unvalidated CHECK it left."""
    op.execute(f"ALTER TABLE job_submissions DROP CONSTRAINT IF EXISTS {NAME}")
    op.create_check_constraint(
        op.f(NAME),
        "job_submissions",
        "judge_estimated_usd IS NULL OR judge_estimated_usd >= 0",
        postgresql_not_valid=True,
    )
    # The NOT VALID add's lock ends at this commit, so VALIDATE's scan blocks no writes.
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE job_submissions VALIDATE CONSTRAINT {NAME}")


def downgrade() -> None:
    """Drop the judge share's CHECK."""
    op.drop_constraint(op.f(NAME), "job_submissions", type_="check")
