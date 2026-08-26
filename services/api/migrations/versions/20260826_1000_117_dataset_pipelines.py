"""117: catalog-backed dataset pipeline definitions and durable runs.

Revision ID: 117a1b2c3d4e
Revises: 125b1c2d3e4f
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "117a1b2c3d4e"
down_revision: str | None = "125b1c2d3e4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DIGEST_REGEX = r"^sha256:[a-f0-9]{64}$"


def upgrade() -> None:
    op.create_table(
        "dataset_pipeline_definitions",
        sa.Column("definition_id", sa.Uuid(), primary_key=True),
        sa.Column("catalog_dataset_id", sa.Text(), nullable=False),
        sa.Column("dataset_root", sa.Text(), nullable=False),
        sa.Column("tasks_path", sa.Text(), nullable=False),
        sa.Column("manifest_path", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("source_revision", sa.Text(), nullable=False),
        sa.Column("family", sa.Text(), nullable=False),
        sa.Column("readiness", sa.Text(), nullable=False),
        sa.Column("task_count", sa.Integer(), nullable=False),
        sa.Column("adapter_name", sa.Text(), nullable=False),
        sa.Column("adapter_version", sa.Text(), nullable=False),
        sa.Column("mapping_digest", sa.Text(), nullable=False),
        sa.Column("catalog_commit", sa.Text(), nullable=False),
        sa.Column("catalog_digest", sa.Text(), nullable=False),
        sa.Column("plugin_commit", sa.Text(), nullable=False),
        sa.Column(
            "blocked_reasons", postgresql.ARRAY(sa.Text()), nullable=False
        ),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "observed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "catalog_dataset_id",
            "manifest_path",
            name="uq_dataset_pipeline_logical_key",
        ),
        sa.CheckConstraint(
            "readiness IN ('blocked','generated','runnable','benchmark-faithful')",
            name="readiness_closed",
        ),
        sa.CheckConstraint("task_count >= 0", name="task_count_nonnegative"),
        sa.CheckConstraint(
            "length(catalog_dataset_id) > 0 AND length(dataset_root) > 0 "
            "AND length(tasks_path) > 0 AND length(manifest_path) > 0 "
            "AND length(source_id) > 0 AND length(source_revision) > 0 "
            "AND length(adapter_name) > 0 AND length(adapter_version) > 0",
            name="definition_text_nonempty",
        ),
        sa.CheckConstraint(
            f"catalog_digest ~ '{_DIGEST_REGEX}'", name="catalog_digest_format"
        ),
        sa.CheckConstraint(
            f"mapping_digest ~ '{_DIGEST_REGEX}'", name="mapping_digest_format"
        ),
    )
    op.create_table(
        "dataset_pipeline_runs",
        sa.Column("run_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "definition_id",
            sa.Uuid(),
            sa.ForeignKey(
                "dataset_pipeline_definitions.definition_id", ondelete="RESTRICT"
            ),
            nullable=False,
        ),
        sa.Column("workflow_id", sa.Text(), unique=True),
        sa.Column(
            "status", sa.Text(), nullable=False, server_default="dispatching"
        ),
        sa.Column("stage", sa.Text(), nullable=False, server_default="queued"),
        sa.Column(
            "requested_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("conversion_identity", sa.Text(), nullable=False),
        sa.Column("manifest_digest", sa.Text()),
        sa.Column(
            "publication_dataset_id",
            sa.Uuid(),
            sa.ForeignKey(
                "canonical_dataset_publications.dataset_id", ondelete="RESTRICT"
            ),
        ),
        sa.Column("task_total", sa.Integer()),
        sa.Column("failure_total", sa.Integer()),
        sa.Column("logical_bytes", sa.BigInteger()),
        sa.Column("unique_bytes", sa.BigInteger()),
        sa.Column("dedup_ratio", sa.Float()),
        sa.Column("walk_seconds", sa.Float()),
        sa.Column("upload_seconds", sa.Float()),
        sa.Column("replay_verified", sa.Boolean()),
        sa.Column("error_code", sa.Text()),
        sa.Column("error_detail", sa.Text()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "status IN ('dispatching','queued','running','succeeded','failed',"
            "'cancel_requested','cancelled')",
            name="status_closed",
        ),
        sa.CheckConstraint(
            "stage IN ('queued','prepare','convert','curate','publish','verify',"
            "'replay','cleanup','complete')",
            name="stage_closed",
        ),
        sa.CheckConstraint(
            f"conversion_identity ~ '{_DIGEST_REGEX}'",
            name="conversion_identity_format",
        ),
        sa.CheckConstraint(
            f"manifest_digest IS NULL OR manifest_digest ~ '{_DIGEST_REGEX}'",
            name="manifest_digest_format",
        ),
        sa.CheckConstraint(
            "(task_total IS NULL OR task_total >= 0) "
            "AND (failure_total IS NULL OR failure_total >= 0) "
            "AND (logical_bytes IS NULL OR logical_bytes >= 0) "
            "AND (unique_bytes IS NULL OR unique_bytes >= 0) "
            "AND (dedup_ratio IS NULL OR dedup_ratio >= 0) "
            "AND (walk_seconds IS NULL OR walk_seconds >= 0) "
            "AND (upload_seconds IS NULL OR upload_seconds >= 0)",
            name="metrics_nonnegative",
        ),
    )
    op.create_index(
        "ix_dataset_pipeline_runs_definition_id",
        "dataset_pipeline_runs",
        ["definition_id"],
    )


def downgrade() -> None:
    op.drop_table("dataset_pipeline_runs")
    op.drop_table("dataset_pipeline_definitions")
