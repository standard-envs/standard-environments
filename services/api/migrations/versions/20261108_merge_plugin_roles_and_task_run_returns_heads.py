"""Merge the plugin roles and task run returns heads.

Revision ID: 6f1d8a3c2b47
Revises: c4a8f1d27e93, a4c7e19b3d62
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "6f1d8a3c2b47"
down_revision: tuple[str, str] = ("c4a8f1d27e93", "a4c7e19b3d62")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """No-op merge: joins the two heads and changes no schema."""


def downgrade() -> None:
    """No-op merge: splits back into the two heads and changes no schema."""
