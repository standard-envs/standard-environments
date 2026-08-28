"""153: immutable provenance for historical Harbor CLI projections.
Revision ID: 153a1b2c3d4e; revises: 135b1c2d3e4f.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "153a1b2c3d4e"
down_revision: str | Sequence[str] | None = "135b1c2d3e4f"
branch_labels = None
depends_on = None

_DIGEST = r"^sha256:[0-9a-f]{64}$"


def upgrade() -> None:
    op.create_table(
        "cli_job_imports",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("projection_kind", sa.Text(), nullable=False),
        sa.Column("source_harbor_job_id", sa.Uuid(), nullable=False),
        sa.Column("source_trial_id", sa.Uuid(), nullable=False),
        sa.Column("source_job_digest", sa.Text(), nullable=False),
        sa.Column("source_trial_digest", sa.Text(), nullable=False),
        sa.Column("source_report_digest", sa.Text(), nullable=True),
        sa.Column("executed_task_digest", sa.Text(), nullable=True),
        sa.Column("canonical_task_id", sa.Uuid(), nullable=True),
        sa.Column("canonical_task_digest", sa.Text(), nullable=True),
        sa.Column("dataset_id", sa.Uuid(), nullable=True),
        sa.Column("artifact_ref", sa.Text(), nullable=False),
        sa.Column("importer_version", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "projection_kind IN ('task_run','trial_analysis')",
            name=op.f("ck_cli_job_imports_projection_kind_closed"),
        ),
        sa.CheckConstraint(
            "(projection_kind = 'task_run' "
            "AND source_report_digest IS NULL "
            "AND executed_task_digest IS NOT NULL "
            "AND canonical_task_id IS NOT NULL "
            "AND canonical_task_digest IS NOT NULL "
            "AND dataset_id IS NOT NULL) "
            "OR (projection_kind = 'trial_analysis' "
            "AND source_report_digest IS NOT NULL "
            "AND executed_task_digest IS NULL "
            "AND canonical_task_id IS NULL "
            "AND canonical_task_digest IS NULL "
            "AND dataset_id IS NULL)",
            name=op.f("ck_cli_job_imports_projection_shape"),
        ),
        sa.CheckConstraint(
            "length(btrim(artifact_ref)) > 0 AND length(btrim(importer_version)) > 0",
            name=op.f("ck_cli_job_imports_text_nonempty"),
        ),
        sa.CheckConstraint(
            f"source_job_digest IS NULL OR source_job_digest ~ '{_DIGEST}'",
            name=op.f("ck_cli_job_imports_source_job_digest_format"),
        ),
        sa.CheckConstraint(
            f"source_trial_digest IS NULL OR source_trial_digest ~ '{_DIGEST}'",
            name=op.f("ck_cli_job_imports_source_trial_digest_format"),
        ),
        sa.CheckConstraint(
            f"source_report_digest IS NULL OR source_report_digest ~ '{_DIGEST}'",
            name=op.f("ck_cli_job_imports_source_report_digest_format"),
        ),
        sa.CheckConstraint(
            f"executed_task_digest IS NULL OR executed_task_digest ~ '{_DIGEST}'",
            name=op.f("ck_cli_job_imports_executed_task_digest_format"),
        ),
        sa.CheckConstraint(
            f"canonical_task_digest IS NULL OR canonical_task_digest ~ '{_DIGEST}'",
            name=op.f("ck_cli_job_imports_canonical_task_digest_format"),
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["job_submissions.job_id"],
            name=op.f("fk_cli_job_imports_job_id_job_submissions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["canonical_task_id", "canonical_task_digest"],
            ["tasks.task_id", "tasks.digest"],
            name="fk_cli_job_imports_canonical_task_exact",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["canonical_dataset_publications.dataset_id"],
            name=op.f("fk_cli_job_imports_dataset_id_canonical_dataset_publications"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("job_id", name=op.f("pk_cli_job_imports")),
        sa.UniqueConstraint(
            "source_trial_id", name=op.f("uq_cli_job_imports_source_trial_id")
        ),
    )


def downgrade() -> None:
    op.drop_table("cli_job_imports")
