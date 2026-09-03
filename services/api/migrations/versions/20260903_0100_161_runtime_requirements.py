"""Persist immutable task runtime requirements for remote admission.

Revision ID: 161c1a2b3c4d
Revises: 144b1c2d3e4f
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "161c1a2b3c4d"
down_revision: str | Sequence[str] | None = "144b1c2d3e4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("runtime_verifier_environment_mode", sa.Text()))
    op.add_column("tasks", sa.Column("runtime_has_explicit_steps", sa.Boolean()))
    op.add_column(
        "tasks",
        sa.Column("runtime_image_references", postgresql.ARRAY(sa.Text())),
    )
    op.create_check_constraint(
        "runtime_verifier_environment_mode",
        "tasks",
        "runtime_verifier_environment_mode IS NULL OR "
        "runtime_verifier_environment_mode IN ('separate', 'shared')",
    )


def downgrade() -> None:
    op.drop_constraint("runtime_verifier_environment_mode", "tasks", type_="check")
    op.drop_column("tasks", "runtime_image_references")
    op.drop_column("tasks", "runtime_has_explicit_steps")
    op.drop_column("tasks", "runtime_verifier_environment_mode")
