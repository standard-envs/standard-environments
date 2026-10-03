"""Each user's model lists per CLI, one row per user per harness.
Revision ID: 2b8d5f2a0c4e. Revises: 3b8d5e2f7a10."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "2b8d5f2a0c4e"
down_revision: str | None = "3b8d5e2f7a10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create `user_cli_models` and the index the listing sweep scans."""
    op.create_table(
        "user_cli_models",
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("harness", sa.Text(), primary_key=True),
        sa.Column(
            "versions", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "requested", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "length(harness) BETWEEN 1 AND 100",
            name="harness_bounded",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(versions) = 'object'",
            name="versions_is_object",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(requested) = 'array'",
            name="requested_is_array",
        ),
    )
    op.create_index(
        "ix_user_cli_models_pending",
        "user_cli_models",
        ["updated_at"],
        postgresql_where=sa.text("requested <> '[]'::jsonb"),
    )


def downgrade() -> None:
    """Drop the table; the next requests re-list from the CLIs."""
    op.drop_index("ix_user_cli_models_pending", table_name="user_cli_models")
    op.drop_table("user_cli_models")
