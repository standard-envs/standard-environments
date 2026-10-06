"""Merge the Skill2Env and gateway login model heads.

Revision ID: b980fe205c1b
Revises: 2ea34cde8901, e6a1c4d8b702
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "b980fe205c1b"
down_revision: tuple[str, str] = ("2ea34cde8901", "e6a1c4d8b702")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
