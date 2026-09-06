"""Add wave-pacing metadata to the run-group placement decision (ticket 180).

Five typed columns, not JSONB: `test_category_b_tables_have_no_jsonb` reserves
JSONB for a document stored whole and never queried into, and every field
here is read individually by the API and UI.

Also adds `job_provider_phases.capacity_acquired_at` (ticket 183): kept on
this revision rather than a second one, per the integrator's instruction.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "180a1b2c3d4e"
down_revision: str | Sequence[str] | None = "164a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "run_group_placement_decisions",
        sa.Column("quota_paced_metric", sa.Text(), nullable=True),
    )
    op.add_column(
        "run_group_placement_decisions",
        sa.Column("quota_paced_headroom_vcpus", sa.Float(), nullable=True),
    )
    op.add_column(
        "run_group_placement_decisions",
        sa.Column("quota_paced_limit_vcpus", sa.Float(), nullable=True),
    )
    op.add_column(
        "run_group_placement_decisions",
        sa.Column("quota_paced_wave_size", sa.Integer(), nullable=True),
    )
    op.add_column(
        "run_group_placement_decisions",
        sa.Column("quota_paced_group_size", sa.Integer(), nullable=True),
    )
    op.create_check_constraint(
        "quota_paced_complete",
        "run_group_placement_decisions",
        "(quota_paced_group_size IS NULL) = (quota_paced_wave_size IS NULL) "
        "AND (quota_paced_group_size IS NULL) = (quota_paced_headroom_vcpus IS NULL) "
        "AND (quota_paced_group_size IS NULL) = (quota_paced_limit_vcpus IS NULL)",
    )
    op.create_check_constraint(
        "quota_paced_wave_nonneg",
        "run_group_placement_decisions",
        "quota_paced_wave_size IS NULL OR quota_paced_wave_size >= 0",
    )
    op.create_check_constraint(
        "quota_paced_group_positive",
        "run_group_placement_decisions",
        "quota_paced_group_size IS NULL OR quota_paced_group_size >= 1",
    )
    op.add_column(
        "job_provider_phases",
        sa.Column("capacity_acquired_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("job_provider_phases", "capacity_acquired_at")
    op.drop_constraint(
        op.f("ck_run_group_placement_decisions_quota_paced_group_positive"),
        "run_group_placement_decisions",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_run_group_placement_decisions_quota_paced_wave_nonneg"),
        "run_group_placement_decisions",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_run_group_placement_decisions_quota_paced_complete"),
        "run_group_placement_decisions",
        type_="check",
    )
    op.drop_column("run_group_placement_decisions", "quota_paced_group_size")
    op.drop_column("run_group_placement_decisions", "quota_paced_wave_size")
    op.drop_column("run_group_placement_decisions", "quota_paced_limit_vcpus")
    op.drop_column("run_group_placement_decisions", "quota_paced_headroom_vcpus")
    op.drop_column("run_group_placement_decisions", "quota_paced_metric")
