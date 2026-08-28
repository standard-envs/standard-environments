"""121: per-job sandbox selection and remote-phase facts for the GCP Batch lane.

Revision ID: 121a1b2c3d4e
Revises: 149a1b2c3d4e

No jsonb (SPEC 7.1, `test_category_b_tables_have_no_jsonb`): the selection
is three columns, the image mapping and per-phase provider facts are rows.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "121a1b2c3d4e"
down_revision: str | None = "155a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("job_submissions", sa.Column("sandbox_project_id", sa.Text()))
    op.add_column("job_submissions", sa.Column("sandbox_region", sa.Text()))
    op.add_column("job_submissions", sa.Column("sandbox_machine_type", sa.Text()))
    op.add_column("job_submissions", sa.Column("artifact_ref", sa.Text()))
    op.create_table(
        "job_sandbox_images",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("reference", sa.Text(), primary_key=True),
        sa.Column("registry_reference", sa.Text(), nullable=False),
    )
    op.create_table(
        "job_provider_phases",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("phase", sa.Text(), primary_key=True),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("external_job_name", sa.Text(), nullable=False),
        sa.Column("external_uid", sa.Text()),
        sa.Column("state", sa.Text()),
        sa.Column("machine_type", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("scheduled_at", sa.DateTime(timezone=True)),
        sa.Column("running_at", sa.DateTime(timezone=True)),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.Column("harbor_status", sa.Text()),
        sa.Column("harbor_exit_code", sa.Integer()),
        sa.Column("output_digest", sa.Text()),
    )


def downgrade() -> None:
    op.drop_table("job_provider_phases")
    op.drop_table("job_sandbox_images")
    for column in (
        "artifact_ref",
        "sandbox_machine_type",
        "sandbox_region",
        "sandbox_project_id",
    ):
        op.drop_column("job_submissions", column)
