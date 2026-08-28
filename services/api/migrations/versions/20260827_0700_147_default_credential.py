"""147: one owner-designated default per credential provider path.

Revision ID: 147a1b2c3d4e
Revises: 142a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "147a1b2c3d4e"
down_revision: str | None = "142a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "user_credentials",
        sa.Column(
            "is_default", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
    )
    op.create_index(
        "uq_user_credentials_live_default_path",
        "user_credentials",
        ["user_id", "provider", "kind"],
        unique=True,
        postgresql_where=sa.text("is_default IS TRUE AND revoked_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_user_credentials_live_default_path", table_name="user_credentials"
    )
    op.drop_column("user_credentials", "is_default")
