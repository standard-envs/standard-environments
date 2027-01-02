"""Uploaded trace folders, their readers and agent lanes, and live workflow runs."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, StrEnumText, Timestamp, created_at, digest_check


class TraceSource(StrEnum):
    """The native harness represented by a trace group."""

    CLAUDE_CODE = "claude-code"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"
    CURSOR = "cursor"
    HARBOR = "harbor"
    MIXED = "mixed"


class TraceGroupStatus(StrEnum):
    """The conversion state of one uploaded trace group."""

    UPLOADED = "uploaded"
    CONVERTING = "converting"
    READY = "ready"
    FAILED = "failed"


class TraceFolder(Base):
    """An owner's named collection of uploaded trace groups. A deleted one has no owner,
    so nobody can open it, and is kept until its removal (ADR-0096). One more is the
    app's own: the sessions collected of everybody's refinement jobs (ADR-0099)."""

    __tablename__ = "trace_folders"
    __table_args__ = (
        sa.UniqueConstraint("owner_id", "name"),
        # The app's own is nobody's, so no check that asks for an owner lets it through.
        sa.CheckConstraint(
            "num_nonnulls(owner_id, former_owner_id) = "
            "CASE WHEN keeps_refinement THEN 0 ELSE 1 END",
            name="one_owner",
        ),
        sa.Index(
            "ix_trace_folders_former_owner_id",
            "former_owner_id",
            postgresql_where=sa.text("former_owner_id IS NOT NULL"),
        ),
        # One row at most.
        sa.Index(
            "uq_trace_folders_keeps_refinement",
            "keeps_refinement",
            unique=True,
            postgresql_where=sa.text("keeps_refinement"),
        ),
    )

    folder_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE")
    )
    #: Whose it was, once it is deleted or its owner's account closed.
    former_owner_id: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Whether it is the app's own, which only admins open.
    keeps_refinement: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    #: Whether the app's own takes new sessions now; an admin turns that on and off.
    collecting: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    created_at: Mapped[datetime] = created_at()

    @hybrid_property
    def files_owner(self) -> str | None:
        """Under whose name its files are stored: its owner's, or `app` for the app's
        own. None for a deleted one, which takes no more."""
        return "app" if self.keeps_refinement else self.owner_id

    @files_owner.inplace.expression
    @classmethod
    def _files_owner(cls) -> sa.ColumnElement[str | None]:
        """The same in SQL."""
        return sa.case((cls.keeps_refinement, "app"), else_=cls.owner_id)


class TraceFolderShare(Base):
    """A reader's access to all groups within a trace folder."""

    __tablename__ = "trace_folder_shares"
    __table_args__ = (
        sa.Index("ix_trace_folder_shares_user_id_folder_id", "user_id", "folder_id"),
    )

    folder_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )


#: Every part of a linked folder has a name; the empty path is the whole repository.
_FOLDER_INSIDE_REPOSITORY = r"folder = '' OR folder !~ '(^|/)\.{0,2}(/|$)'"


class WorkflowRepository(Base):
    """The connected repository and folder a workflow is linked to (ADR-0088)."""

    __tablename__ = "workflow_repositories"
    __table_args__ = (
        sa.CheckConstraint(
            _FOLDER_INSIDE_REPOSITORY,
            name="folder_inside_repository",
        ),
        sa.Index("ix_workflow_repositories_source_id", "source_id"),
    )

    workflow_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
        primary_key=True,
    )
    source_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("repo_sources.source_id", ondelete="CASCADE"),
        nullable=False,
    )
    folder: Mapped[str] = mapped_column(sa.Text, nullable=False)
    linked_at: Mapped[datetime] = created_at()


class WorkflowLaneRepository(Base):
    """The repository and folder one lane is explicitly linked to (ADR-0088)."""

    __tablename__ = "workflow_lane_repositories"
    __table_args__ = (
        sa.CheckConstraint("lane <> ''", name="lane_not_empty"),
        sa.CheckConstraint(
            _FOLDER_INSIDE_REPOSITORY,
            name="folder_inside_repository",
        ),
        sa.Index("ix_workflow_lane_repositories_source_id", "source_id"),
    )

    workflow_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
        primary_key=True,
    )
    lane: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    source_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("repo_sources.source_id", ondelete="CASCADE"),
        nullable=False,
    )
    folder: Mapped[str] = mapped_column(sa.Text, nullable=False)
    linked_at: Mapped[datetime] = created_at()


class TraceGroup(Base):
    """One upload and its conversion outcome; lanes may be added after upload."""

    __tablename__ = "trace_groups"
    __table_args__ = (
        sa.CheckConstraint(
            sa.column("source").in_(tuple(TraceSource)), name="source_allowed"
        ),
        sa.CheckConstraint(
            sa.column("status").in_(tuple(TraceGroupStatus)), name="status_allowed"
        ),
        sa.CheckConstraint("byte_count >= 0", name="byte_count_nonnegative"),
        sa.CheckConstraint("lane_count >= 0", name="lane_count_nonnegative"),
        digest_check("upload_manifest_digest"),
        sa.Index("ix_trace_groups_folder_id_uploaded_at", "folder_id", "uploaded_at"),
        sa.Index(
            "ix_trace_groups_look_at",
            "look_at",
            postgresql_where=sa.text("look_at IS NOT NULL"),
        ),
        sa.Index(
            "ix_trace_groups_active",
            "deployment",
            "status",
            postgresql_where=sa.text("status IN ('uploaded', 'converting')"),
        ),
    )

    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    folder_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
        nullable=False,
    )
    label: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source: Mapped[TraceSource] = mapped_column(
        StrEnumText(TraceSource), nullable=False
    )
    status: Mapped[TraceGroupStatus] = mapped_column(
        StrEnumText(TraceGroupStatus),
        nullable=False,
        server_default=TraceGroupStatus.UPLOADED.value,
    )
    failure: Mapped[str | None] = mapped_column(sa.Text)
    upload_manifest_digest: Mapped[str | None] = mapped_column(sa.Text)
    lead_path: Mapped[str | None] = mapped_column(sa.Text)
    uploaded_at: Mapped[datetime] = created_at()
    byte_count: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default=sa.text("0")
    )
    lane_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("0")
    )
    #: Stack deployment owning conversion; NULL until claimed by a worker pass.
    deployment: Mapped[str | None] = mapped_column(sa.Text)
    #: Cloud Run execution name running conversion; matched by `RUN_EVENTS`.
    execution: Mapped[str | None] = mapped_column(sa.Text)
    #: Next wake timestamp written by provider events and drained by the dispatcher.
    look_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: The folder owner's organization the upload was admitted under, which its
    #: conversion is charged to; NULL for groups from before the launch gate.
    organization_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT"),
        nullable=True,
    )


class TraceLane(Base):
    """One agent's native trace and its optional converted ATIF in a group tree."""

    __tablename__ = "trace_lanes"
    __table_args__ = (
        sa.UniqueConstraint("group_id", "lane_id"),
        sa.ForeignKeyConstraint(
            ["group_id", "parent_lane_id"],
            ["trace_lanes.group_id", "trace_lanes.lane_id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "parent_lane_id IS NULL OR parent_lane_id <> lane_id",
            name="parent_not_self",
        ),
        sa.CheckConstraint("depth >= 0", name="depth_nonnegative"),
        # Trace conversion (STA-283) checks ancestry and derives depth.
        # This row check enforces the lead or child shape.
        sa.CheckConstraint(
            "(parent_lane_id IS NULL AND depth = 0) OR "
            "(parent_lane_id IS NOT NULL AND depth > 0)",
            name="parent_depth_matches",
        ),
        sa.CheckConstraint("event_count >= 0", name="event_count_nonnegative"),
        sa.CheckConstraint(
            "started_at IS NULL OR ended_at IS NULL OR ended_at >= started_at",
            name="timestamps_ordered",
        ),
        digest_check("native_digest"),
        digest_check("atif_digest"),
        digest_check("atif_v2_manifest_digest"),
        sa.Index(
            "uq_trace_lanes_group_lead",
            "group_id",
            unique=True,
            postgresql_where=sa.text("parent_lane_id IS NULL"),
        ),
    )

    lane_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_groups.group_id", ondelete="CASCADE"),
        nullable=False,
    )
    parent_lane_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    agent_id: Mapped[str | None] = mapped_column(sa.Text)
    harness: Mapped[str] = mapped_column(sa.Text, nullable=False)
    native_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    atif_digest: Mapped[str | None] = mapped_column(sa.Text)
    atif_v2_manifest_digest: Mapped[str | None] = mapped_column(sa.Text)
    event_count: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default=sa.text("0")
    )
    started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    ended_at: Mapped[datetime | None] = mapped_column(Timestamp)
    depth: Mapped[int] = mapped_column(sa.Integer, nullable=False)


#: What a run's `source_url` must match; `trace_ingest` checks it first.
SOURCE_URL_PATTERN = "^https?://"


class TraceRun(Base):
    """One named run of a workflow, which is a trace folder, as its agents send it."""

    __tablename__ = "trace_runs"
    __table_args__ = (
        sa.UniqueConstraint("workflow_id", "lane", "name"),
        sa.UniqueConstraint("workflow_id", "lane", "folder"),
        sa.CheckConstraint(
            f"source_url ~ '{SOURCE_URL_PATTERN}'", name="source_url_is_web_link"
        ),
        sa.Index(
            "ix_trace_runs_workflow_id_started_at",
            "workflow_id",
            sa.text("started_at DESC"),
            "run_id",
        ),
        sa.Index(
            "ix_trace_runs_source_workflow_id",
            "source_workflow_id",
            postgresql_where=sa.text("source_workflow_id IS NOT NULL"),
        ),
        sa.Index(
            "uq_trace_runs_source_job_id",
            "source_job_id",
            unique=True,
            postgresql_where=sa.text("source_job_id IS NOT NULL"),
        ),
    )

    run_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    workflow_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
        nullable=False,
    )
    #: One path segment, as is `folder`: the run's files are at `<lane>/<folder>/`.
    lane: Mapped[str] = mapped_column(sa.Text, nullable=False)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    folder: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The page that started the run, shown as a link when supplied on creation.
    source_url: Mapped[str | None] = mapped_column(sa.Text)
    #: The workflow whose refinement or eval the run is, which takes the run with it
    #: when it is removed, and the job; NULL for a run of a workflow's own agents.
    source_workflow_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE")
    )
    source_job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    outcomes: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    #: Verified historical eval inputs explicitly bound to this ended run (ADR-0092).
    eval_inputs: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    started_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    last_event_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(Timestamp)


class TraceSession(Base):
    """One CLI session or subagent in a run, and how far its batches have come."""

    __tablename__ = "trace_sessions"
    __table_args__ = (
        sa.UniqueConstraint("run_id", "cli", "cli_session_id"),
        sa.CheckConstraint("last_batch >= 0", name="last_batch_nonnegative"),
        sa.CheckConstraint("step_count >= 0", name="step_count_nonnegative"),
        sa.CheckConstraint("total_tokens >= 0", name="total_tokens_nonnegative"),
        sa.CheckConstraint("byte_count >= 0", name="byte_count_nonnegative"),
        sa.CheckConstraint(
            "metered_bytes BETWEEN 0 AND byte_count", name="metered_bytes_were_received"
        ),
        sa.CheckConstraint(
            "estimated_cost_usd >= 0", name="estimated_cost_usd_nonnegative"
        ),
        sa.CheckConstraint(
            "estimated_cost_usd NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="estimated_cost_usd_finite",
        ),
        sa.Index(
            "ix_trace_sessions_trace_group_id",
            "trace_group_id",
            postgresql_where=sa.text("trace_group_id IS NOT NULL"),
        ),
    )

    session_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_runs.run_id", ondelete="CASCADE"),
        nullable=False,
    )
    cli: Mapped[str] = mapped_column(sa.Text, nullable=False)
    cli_session_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    stream_format: Mapped[str | None] = mapped_column(sa.Text)
    #: By name, not by key: a subagent's first batch can arrive before its parent's.
    parent_cli_session_id: Mapped[str | None] = mapped_column(sa.Text)
    seat: Mapped[str | None] = mapped_column(sa.Text)
    #: Public prefix of the SE key that opened the session, which `gateway_key_runs`
    #: files the same session's gateway calls under; NULL when no key did.
    se_key_prefix: Mapped[str | None] = mapped_column(sa.Text)
    last_batch: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("0")
    )
    #: Also the last step id, since ids run from 1 with no gap.
    step_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("0")
    )
    total_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    estimated_cost_usd: Mapped[float | None] = mapped_column(sa.Double)
    model_name: Mapped[str | None] = mapped_column(sa.Text)
    byte_count: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default=sa.text("0")
    )
    #: The part of `byte_count` its ends have recorded as upload volume so far.
    metered_bytes: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default=sa.text("0")
    )
    #: Running totals that `live_metrics.fold` adds each batch to; NULL when a batch
    #: went uncounted, so no partial figure reads as the session's.
    metrics: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    #: The finished session saved as an ordinary trace.
    trace_group_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("trace_groups.group_id", ondelete="SET NULL")
    )
    started_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    last_event_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(Timestamp)


class WorkflowRunEvent(Base):
    """The one event a workflow's owner sends when a run has ended, and its delivery to
    the refinement service (ADR-0093)."""

    __tablename__ = "workflow_run_events"
    __table_args__ = (
        sa.UniqueConstraint("run_id"),
        sa.CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        sa.CheckConstraint(
            "last_error IN ('no_answer', 'try_later', 'not_allowed', 'not_found', "
            "'error', 'facts_changed', 'not_understood')",
            name="last_error_known",
        ),
        sa.CheckConstraint(
            "refused_at IS NULL OR (delivered_at IS NULL AND last_error IS NOT NULL)",
            name="refused_with_a_reason",
        ),
        sa.Index(
            "ix_workflow_run_events_workflow_id_at",
            "workflow_id",
            sa.text("at DESC"),
            sa.text("event_id DESC"),
        ),
        sa.Index(
            "ix_workflow_run_events_to_send",
            "at",
            "event_id",
            postgresql_where=sa.text("delivered_at IS NULL AND refused_at IS NULL"),
        ),
    )

    event_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    workflow_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_runs.run_id", ondelete="CASCADE"),
        nullable=False,
    )
    #: When the app took the event, which can be after the run's own end.
    at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    #: The run's end when the event came. A reopened run ends again later but keeps this
    #: one event, which must say the same each time it is sent.
    ended_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    #: The SE key that sent it; NULL for the owner signed in.
    se_key_prefix: Mapped[str | None] = mapped_column(sa.Text)
    attempts: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    #: NULL is new: due now, and no call has known of it. The others share one wait.
    next_attempt_at: Mapped[datetime | None] = mapped_column(Timestamp)
    last_error: Mapped[str | None] = mapped_column(sa.Text)
    delivered_at: Mapped[datetime | None] = mapped_column(Timestamp)
    refused_at: Mapped[datetime | None] = mapped_column(Timestamp)


class WorkflowRunEventCall(Base):
    """One call that sent a run-ended event with the workflow's own key, taken or
    refused; nothing the caller wrote is kept (ADR-0093)."""

    __tablename__ = "workflow_run_event_calls"
    __table_args__ = (
        sa.CheckConstraint(
            "outcome IN ('accepted', 'repeated', 'wrong_type', 'wrong_version', "
            "'no_run', 'bad_field', 'not_json', 'unknown_run')",
            name="outcome_known",
        ),
        sa.Index(
            "ix_workflow_run_event_calls_workflow_id_at",
            "workflow_id",
            sa.text("at DESC"),
            sa.text("call_id DESC"),
        ),
        sa.Index("ix_workflow_run_event_calls_run_id", "run_id"),
    )

    call_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    workflow_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
        nullable=False,
    )
    at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    outcome: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: NULL when the call named no run of this workflow.
    run_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("trace_runs.run_id", ondelete="CASCADE")
    )
