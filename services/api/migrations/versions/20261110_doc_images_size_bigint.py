"""Widen `doc_images.size_bytes` to BIGINT so a video of 2 GiB or more records its size.

Video uploads have no size cap in the API or the web bridge, and INTEGER stops at
2,147,483,647 bytes, so such an upload failed on commit after its CAS write.

Revision ID: 3b8e5d1f9a27
Revises: 7c1e4a9d2b60
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "3b8e5d1f9a27"
down_revision: str | None = "7c1e4a9d2b60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Widen the column; every existing INTEGER value fits."""
    op.execute("ALTER TABLE doc_images ALTER COLUMN size_bytes TYPE BIGINT")


def downgrade() -> None:
    """Narrow the column back; refused while any row holds 2 GiB or more."""
    op.execute("ALTER TABLE doc_images ALTER COLUMN size_bytes TYPE INTEGER")
