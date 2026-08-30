"""Persist platform gateway route ownership without key plaintext."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "408a1b2c3d4e"
down_revision: str | Sequence[str] | None = "157a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "job_gateway_routes",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("token_id", sa.Text(), nullable=False),
        sa.Column("secret_ref", sa.Text(), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("released_at", sa.DateTime(timezone=True)),
        sa.Column("release_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("release_error", sa.Text()),
        sa.CheckConstraint(
            "length(token_id) BETWEEN 1 AND 500",
            name=op.f("ck_job_gateway_routes_token_id_bounded"),
        ),
        sa.CheckConstraint(
            "length(secret_ref) BETWEEN 1 AND 1000",
            name=op.f("ck_job_gateway_routes_secret_ref_bounded"),
        ),
        sa.CheckConstraint(
            "length(base_url) BETWEEN 1 AND 2000",
            name=op.f("ck_job_gateway_routes_base_url_bounded"),
        ),
        sa.CheckConstraint(
            "release_attempts >= 0",
            name=op.f("ck_job_gateway_routes_release_attempts_non_negative"),
        ),
        sa.CheckConstraint(
            "(released_at IS NULL) OR (release_error IS NULL)",
            name=op.f("ck_job_gateway_routes_released_has_no_error"),
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["job_submissions.job_id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("job_id"),
        sa.UniqueConstraint("secret_ref"),
        sa.UniqueConstraint("token_id"),
    )
    op.create_index(
        "ix_job_gateway_routes_unreleased",
        "job_gateway_routes",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("released_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_job_gateway_routes_unreleased", table_name="job_gateway_routes")
    op.drop_table("job_gateway_routes")
