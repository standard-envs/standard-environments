"""153.C: keep the quality credential off spendless gate jobs.
Revision 153c1b2c3d4e revises 121a1b2c3d4e.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "153c1b2c3d4e"
down_revision: str | None = "121a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "validity_gate_runs",
        sa.Column("quality_credential_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_validity_gate_runs_quality_credential_id_user_credentials"),
        "validity_gate_runs",
        "user_credentials",
        ["quality_credential_id"],
        ["credential_id"],
        ondelete="SET NULL",
    )
    op.execute(
        """
        UPDATE validity_gate_runs AS run
        SET quality_credential_id = binding.credential_id
        FROM job_credentials AS binding
        WHERE binding.job_id = run.job_id
          AND binding.role = 'agent'
          AND run.quality_estimated_usd IS NOT NULL
        """
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("fk_validity_gate_runs_quality_credential_id_user_credentials"),
        "validity_gate_runs",
        type_="foreignkey",
    )
    op.drop_column("validity_gate_runs", "quality_credential_id")
