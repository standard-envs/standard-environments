"""154: backfill the ASI Bench repository publication date.
Revision ID: 154a1b2c3d4e; revises: 153a1b2c3d4e.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "154a1b2c3d4e"
down_revision: str | Sequence[str] | None = "153a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE canonical_dataset_publications "
        "SET source_published_at = TIMESTAMPTZ '2026-07-28 09:59:52+00' "
        "WHERE source_published_at IS NULL AND name IN ("
        "'apexintelligence-ai/asi-bench-seed31415-b1',"
        "'apexintelligence-ai/asi-bench-seed31415-b2',"
        "'apexintelligence-ai/asi-bench-seed31415-b3',"
        "'apexintelligence-ai/asi-bench-seed31415-b4')"
    )


def downgrade() -> None:
    # Publication dates are source facts, not schema state. Do not erase a value
    # that may also have been resolved independently after this migration ran.
    pass
