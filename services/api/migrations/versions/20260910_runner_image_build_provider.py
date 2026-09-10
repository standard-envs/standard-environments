"""Scope automatic runner builds to their provider.

Revision ID: 98bf4c72d1a0
Revises: 7f4a1c9e2b6d
"""

from alembic import op
import sqlalchemy as sa

revision = "98bf4c72d1a0"
down_revision = "7f4a1c9e2b6d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "runner_image_builds",
        sa.Column("provider", sa.Text(), nullable=False, server_default="gcpbatch"),
    )
    op.drop_index(
        "ix_runner_image_builds_digest_active", table_name="runner_image_builds"
    )
    op.create_index(
        "ix_runner_image_builds_digest_active",
        "runner_image_builds",
        ["provider", "contract_digest"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('pending'::run_status, 'running'::run_status)"
        ),
    )


def downgrade() -> None:
    active = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT id FROM runner_image_builds WHERE provider = 'awsbatch' LIMIT 1"
            )
        )
        .first()
    )
    if active:
        raise RuntimeError("Cannot erase provider identity from retained AWS runner builds")
    op.drop_index(
        "ix_runner_image_builds_digest_active", table_name="runner_image_builds"
    )
    op.create_index(
        "ix_runner_image_builds_digest_active",
        "runner_image_builds",
        ["contract_digest"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('pending'::run_status, 'running'::run_status)"
        ),
    )
    op.drop_column("runner_image_builds", "provider")
