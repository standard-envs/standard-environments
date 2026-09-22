"""456: normalized evaluated configuration for comparable benchmark trials.

Revision ID: 211a1b2c3d4e
Revises: 462a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "211a1b2c3d4e"
down_revision: str | None = "462a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "trials",
        sa.Column("evaluation_config", postgresql.JSONB(astext_type=sa.Text())),
    )
    op.add_column("trials", sa.Column("evaluation_config_digest", sa.Text()))
    op.create_check_constraint(
        op.f("ck_trials_evaluation_config_complete"),
        "trials",
        "(evaluation_config IS NULL) = (evaluation_config_digest IS NULL)",
    )
    op.create_check_constraint(
        op.f("ck_trials_evaluation_config_digest"),
        "trials",
        "evaluation_config_digest IS NULL OR "
        "evaluation_config_digest ~ '^sha256:[0-9a-f]{64}$'",
    )
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_trials_evaluation_config_task",
            "trials",
            ["evaluation_config_digest", "task_id", "finished_at"],
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_trials_evaluation_config_task",
            table_name="trials",
            postgresql_concurrently=True,
        )
    op.drop_constraint(
        op.f("ck_trials_evaluation_config_digest"), "trials", type_="check"
    )
    op.drop_constraint(
        op.f("ck_trials_evaluation_config_complete"), "trials", type_="check"
    )
    op.drop_column("trials", "evaluation_config_digest")
    op.drop_column("trials", "evaluation_config")
