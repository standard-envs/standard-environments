"""The key a user-funded gateway route was admitted on, so launch can refuse a
replaced one. Revision ID: 466a1b2c3d4e. Revises: 465a1b2c3d4e."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "466a1b2c3d4e"
down_revision: str | None = "465a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "job_gateway_routes", sa.Column("credential_secret_ref", sa.Text())
    )


def downgrade() -> None:
    op.drop_column("job_gateway_routes", "credential_secret_ref")
