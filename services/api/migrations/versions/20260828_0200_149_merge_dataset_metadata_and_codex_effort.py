"""149: merge dataset metadata and Codex judge effort heads.

Revision ID: 149a1b2c3d4e
Revises: 145a1b2c3d4e, 148a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "149a1b2c3d4e"
down_revision: tuple[str, str] = ("145a1b2c3d4e", "148a1b2c3d4e")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
