"""Durable catalog definitions and Temporal-backed publication runs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, digest_check
from ge_api.services.dataset_source_metadata import SOURCE_PUBLISHED_AT_KINDS

_PUBLISHED_AT_KINDS_SQL = ",".join(repr(kind) for kind in SOURCE_PUBLISHED_AT_KINDS)

#: A run's stages in the order its workflow runs them; a stage write never moves back.
DATASET_PIPELINE_STAGES = (
    "queued",
    "prepare",
    "convert",
    "curate",
    "classify",
    "publish",
    "verify",
    "replay",
    "cleanup",
    "complete",
)


class DatasetPipelineDefinition(Base):
    """One logical catalog row, independent of a worker's checkout path."""

    __tablename__ = "dataset_pipeline_definitions"
    __table_args__ = (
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
            "length(task_index_path) > 0", name="task_index_path_nonempty"
        ),
        sa.CheckConstraint(
            "admission_path IS NULL OR length(admission_path) > 0",
            name="admission_path_nonempty",
        ),
        sa.CheckConstraint(
            "admission_decision IS NULL OR admission_decision IN ('pass','blocked')",
            name="admission_decision_closed",
        ),
        sa.CheckConstraint(
            "(admission_path IS NULL AND admission_digest IS NULL "
            "AND admission_decision IS NULL) OR "
            "(admission_path IS NOT NULL AND admission_digest IS NOT NULL "
            "AND admission_decision IS NOT NULL)",
            name="admission_identity_complete",
        ),
        sa.CheckConstraint(
            "length(catalog_dataset_id) > 0 AND length(dataset_root) > 0 "
            "AND length(tasks_path) > 0 AND length(manifest_path) > 0 "
            "AND length(source_id) > 0 AND length(source_revision) > 0 "
            "AND length(adapter_name) > 0 AND length(adapter_version) > 0",
            name="definition_text_nonempty",
        ),
        digest_check("catalog_digest"),
        digest_check("mapping_digest"),
        digest_check("admission_digest"),
    )

    definition_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, default=uuid4
    )
    catalog_dataset_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    dataset_root: Mapped[str] = mapped_column(sa.Text, nullable=False)
    tasks_path: Mapped[str] = mapped_column(sa.Text, nullable=False)
    manifest_path: Mapped[str] = mapped_column(sa.Text, nullable=False)
    task_index_path: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_revision: Mapped[str] = mapped_column(sa.Text, nullable=False)
    family: Mapped[str] = mapped_column(sa.Text, nullable=False)
    readiness: Mapped[str] = mapped_column(sa.Text, nullable=False)
    task_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    adapter_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    adapter_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    mapping_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    admission_path: Mapped[str | None] = mapped_column(sa.Text)
    admission_digest: Mapped[str | None] = mapped_column(sa.Text)
    admission_decision: Mapped[str | None] = mapped_column(sa.Text)
    catalog_commit: Mapped[str | None] = mapped_column(sa.Text)
    catalog_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    plugin_commit: Mapped[str | None] = mapped_column(sa.Text)
    blocked_reasons: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    active: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.true()
    )
    observed_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )


class DatasetPipelineRun(Base):
    """Application projection of a Temporal publication workflow."""

    __tablename__ = "dataset_pipeline_runs"
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('dispatching','queued','running','succeeded','failed',"
            "'cancel_requested','cancelled')",
            name="status_closed",
        ),
        sa.CheckConstraint(
            f"stage IN ({','.join(repr(stage) for stage in DATASET_PIPELINE_STAGES)})",
            name="stage_closed",
        ),
        sa.UniqueConstraint("resume_of", name="uq_dataset_run_resume_of"),
        digest_check("definition_digest"),
        digest_check("conversion_identity"),
        digest_check("manifest_digest"),
        digest_check("reuse_base_manifest_digest"),
        sa.CheckConstraint(
            "(reuse_base_dataset_id IS NULL AND reuse_base_manifest_digest IS NULL) OR "
            "(reuse_base_decided AND reuse_base_dataset_id IS NOT NULL "
            "AND reuse_base_manifest_digest IS NOT NULL)",
            name="reuse_base_complete",
        ),
        digest_check("admission_report_digest"),
        digest_check("admission_report_body_digest"),
        digest_check("taxonomy_report_digest"),
        sa.CheckConstraint(
            "(admission_report IS NULL AND admission_report_digest IS NULL "
            "AND admission_report_body_digest IS NULL) OR "
            "(admission_report IS NOT NULL AND admission_report_digest IS NOT NULL "
            "AND admission_report_body_digest IS NOT NULL)",
            name="admission_report_identity_complete",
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
        sa.CheckConstraint(
            "(classification_total IS NULL OR classification_total >= 0) AND "
            "(classification_unresolved_total IS NULL OR "
            "classification_unresolved_total >= 0)",
            name="classification_metrics_nonnegative",
        ),
        sa.CheckConstraint(
            "source_published_at_kind IS NULL "
            f"OR source_published_at_kind IN ({_PUBLISHED_AT_KINDS_SQL})",
            name="published_at_kind_closed",
        ),
        sa.CheckConstraint(
            "(source_published_at IS NOT NULL OR "
            "(source_published_at_kind IS NULL AND source_published_at_source IS NULL))"
            " AND (source_published_at_source IS NULL OR "
            "(source_published_at_kind IS NOT NULL AND "
            "(source_published_at_source LIKE 'https://%' "
            "OR source_published_at_source LIKE 'urn:%')))",
            name="published_at_source_coherent",
        ),
        sa.Index(
            "uq_dataset_pipeline_runs_unfinished_definition",
            "definition_id",
            unique=True,
            postgresql_where=sa.text("finished_at IS NULL"),
        ),
    )

    run_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    definition_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey(
            "dataset_pipeline_definitions.definition_id", ondelete="RESTRICT"
        ),
        nullable=False,
        index=True,
    )
    workflow_id: Mapped[str | None] = mapped_column(sa.Text, unique=True)
    status: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default="dispatching"
    )
    stage: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="queued")
    requested_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    force_add: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    resume_of: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("dataset_pipeline_runs.run_id")
    )
    envelope_run_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("dataset_pipeline_runs.run_id")
    )
    definition_digest: Mapped[str | None] = mapped_column(sa.Text)
    retry_at: Mapped[datetime | None] = mapped_column(Timestamp)
    retry_attempt: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    upload_stall: Mapped[str | None] = mapped_column(sa.Text)
    upload_progress: Mapped[dict[str, object] | None] = mapped_column(sa.JSON)
    conversion_identity: Mapped[str] = mapped_column(sa.Text, nullable=False)
    manifest_digest: Mapped[str | None] = mapped_column(sa.Text)
    #: `prepare`'s one admission validation (254-F); `_digest` is the receipt's
    #: digest, `_body_digest` is this column's own so a corrupt row is never trusted.
    admission_report: Mapped[str | None] = mapped_column(sa.Text)
    admission_report_digest: Mapped[str | None] = mapped_column(sa.Text)
    admission_report_body_digest: Mapped[str | None] = mapped_column(sa.Text)
    taxonomy_report_digest: Mapped[str | None] = mapped_column(sa.Text)
    publication_dataset_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="RESTRICT"),
    )
    reuse_base_decided: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    reuse_base_dataset_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="RESTRICT"),
    )
    reuse_base_manifest_digest: Mapped[str | None] = mapped_column(sa.Text)
    task_total: Mapped[int | None] = mapped_column(sa.Integer)
    failure_total: Mapped[int | None] = mapped_column(sa.Integer)
    classification_total: Mapped[int | None] = mapped_column(sa.Integer)
    classification_unresolved_total: Mapped[int | None] = mapped_column(sa.Integer)
    logical_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    unique_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    dedup_ratio: Mapped[float | None] = mapped_column(sa.Float)
    walk_seconds: Mapped[float | None] = mapped_column(sa.Float)
    upload_seconds: Mapped[float | None] = mapped_column(sa.Float)
    source_published_at: Mapped[datetime | None] = mapped_column(Timestamp)
    source_published_at_source: Mapped[str | None] = mapped_column(sa.Text)
    source_published_at_kind: Mapped[str | None] = mapped_column(sa.Text)
    replay_verified: Mapped[bool | None] = mapped_column(sa.Boolean)
    error_code: Mapped[str | None] = mapped_column(sa.Text)
    error_detail: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()
    started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    finished_at: Mapped[datetime | None] = mapped_column(Timestamp)


def run_write_rule(values: Mapping[str, object]) -> sa.ColumnElement[bool] | None:
    """A run's state machine: its stage moves forward or stays, the first terminal write
    wins, and only facts land on a finished run (None: facts alone, always written)."""
    if values.keys().isdisjoint({"stage", "status", "finished_at"}):
        return None
    rule: sa.ColumnElement[bool] = DatasetPipelineRun.finished_at.is_(None)
    if "stage" in values:
        stage = DATASET_PIPELINE_STAGES.index(str(values["stage"]))
        reached = DATASET_PIPELINE_STAGES[: stage + 1]
        rule = sa.and_(rule, DatasetPipelineRun.stage.in_(reached))
    return rule


__all__ = [
    "DATASET_PIPELINE_STAGES",
    "DatasetPipelineDefinition",
    "DatasetPipelineRun",
    "run_write_rule",
]


class DatasetUploadRun(Base):
    """A run's immutable envelope and current CAS namespace."""

    __tablename__ = "dataset_upload_runs"
    __table_args__ = (digest_check("manifest_digest"),)

    run_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("dataset_pipeline_runs.run_id", ondelete="CASCADE"),
        primary_key=True,
    )
    namespace: Mapped[str] = mapped_column(sa.Text)
    manifest_digest: Mapped[str] = mapped_column(sa.Text)


class DatasetUploadObject(Base):
    """One recoverable CAS key, shared across attempts at the same manifest."""

    __tablename__ = "dataset_upload_objects"
    __table_args__ = (
        digest_check("manifest_digest"),
        digest_check("digest"),
        sa.CheckConstraint(
            "kind IN ('blob', 'layered_manifest', 'archive', 'evidence', 'diagnostic')",
            name="kind_known",
        ),
        sa.CheckConstraint("size_bytes >= 0 AND attempts >= 0", name="nonnegative"),
        sa.CheckConstraint("generation > 0", name="generation_positive"),
        sa.CheckConstraint(
            "(claim_id IS NULL) = (claim_until IS NULL)", name="claim_complete"
        ),
    )

    namespace: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    manifest_digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger)
    kind: Mapped[str] = mapped_column(sa.Text)
    attempts: Mapped[int] = mapped_column(server_default=sa.text("0"))
    generation: Mapped[int | None] = mapped_column(sa.BigInteger)
    confirmed_at: Mapped[datetime | None] = mapped_column(Timestamp)
    claim_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    claim_until: Mapped[datetime | None] = mapped_column(Timestamp)
    error_class: Mapped[str | None] = mapped_column(sa.Text)
    retry_at: Mapped[datetime | None] = mapped_column(Timestamp)
