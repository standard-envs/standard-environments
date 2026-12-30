"""Normalized durable run-group intent and child-job membership (Ticket 154)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import (
    Base,
    created_at,
    current_deployment,
    digest_check,
    pg_enum,
)
from ge_api.db.job_env_sql import render_exact_selector_check
from ge_cli_core.human_review import MachineResultRole
from ge_core.retry_policy import OPERATOR_RETRYABLE_SYSTEM_ERRORS, SystemErrorKind


class BenchmarkMembershipSnapshot(Base):
    """One immutable full membership document per benchmark and content digest."""

    __tablename__ = "benchmark_membership_snapshots"
    __table_args__ = (digest_check("digest"),)

    benchmark_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    members: Mapped[list[dict[str, str]]] = mapped_column(JSONB, nullable=False)
    comparison_source_group_ids: Mapped[list[UUID] | None] = mapped_column(
        ARRAY(sa.Uuid)
    )
    independent_comparison: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    size_bytes: Mapped[int] = mapped_column(
        sa.Integer, sa.Computed("octet_length(members::text)", persisted=True)
    )


class RunGroup(Base):
    """One immutable benchmark selection and launch intent."""

    __tablename__ = "run_groups"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["custom_benchmark_id", "benchmark_snapshot_digest"],
            [
                "benchmark_membership_snapshots.benchmark_id",
                "benchmark_membership_snapshots.digest",
            ],
            name="fk_run_groups_benchmark_snapshot",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("submitted_by", "idempotency_key"),
        sa.UniqueConstraint("group_id", "n_attempts"),
        sa.Index(
            "ix_run_groups_campaign_id",
            "campaign_id",
            postgresql_where=sa.text("campaign_id IS NOT NULL"),
        ),
        digest_check("dataset_manifest_digest"),
        digest_check("task_set_digest"),
        digest_check("request_digest"),
        sa.CheckConstraint("length(btrim(idempotency_key)) > 0", name="key_nonempty"),
        sa.CheckConstraint("n_attempts >= 1", name="attempts_positive"),
        sa.CheckConstraint(
            "max_concurrency IS NULL OR max_concurrency >= 1",
            name="max_concurrency_positive",
        ),
        sa.CheckConstraint(
            "(dataset_id IS NULL) <> (custom_benchmark_id IS NULL)",
            name="one_task_source",
        ),
        sa.CheckConstraint("selected_task_count >= 1", name="tasks_positive"),
        sa.CheckConstraint(
            "total_task_count IS NULL OR total_task_count >= selected_task_count",
            name="total_covers_selected",
        ),
        sa.CheckConstraint("target_count >= 1", name="targets_positive"),
        sa.CheckConstraint(
            "retry_max_retries >= 0", name="retry_max_retries_nonnegative"
        ),
        sa.CheckConstraint(
            "retry_spend_ceiling_usd >= 0", name="retry_spend_ceiling_nonnegative"
        ),
        sa.CheckConstraint("planned_trial_count >= 1", name="trials_positive"),
        sa.CheckConstraint(
            "planned_trial_count = selected_task_count * target_count * n_attempts",
            name="planned_trials_exact",
        ),
        sa.CheckConstraint(
            "gateway IS NULL OR gateway = 'litellm'", name="gateway_supported"
        ),
        sa.CheckConstraint(
            "(comparison_fingerprint_version IS NULL) = "
            "(comparison_fingerprint_digest IS NULL)",
            name="comparison_fingerprint_complete",
        ),
        digest_check("comparison_fingerprint_digest"),
        sa.Index(
            "ix_run_groups_comparison_fingerprint",
            "comparison_fingerprint_version",
            "comparison_fingerprint_digest",
        ),
    )

    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    #: Exactly one task source: a canonical publication or a custom benchmark.
    dataset_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="RESTRICT"),
        index=True,
    )
    custom_benchmark_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="RESTRICT"),
        index=True,
    )
    benchmark_snapshot_digest: Mapped[str | None] = mapped_column(sa.Text)
    dataset_manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    submitted_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    #: Billing organization; filled on insert by `trg_run_groups_fill_organization`.
    organization_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    idempotency_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    request_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    task_set_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    comparison_fingerprint_version: Mapped[str | None] = mapped_column(sa.Text)
    comparison_fingerprint_digest: Mapped[str | None] = mapped_column(sa.Text)
    n_attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    #: User-set cap on concurrent trials for a run riding a subscription CLI's
    #: rate limiter (429); every lane honours it.
    max_concurrency: Mapped[int | None] = mapped_column(sa.Integer)
    #: Shared by sibling groups launched together to compare harness versions.
    comparison_id: Mapped[UUID | None] = mapped_column(sa.Uuid, index=True)
    #: The campaign this launch joined; set by the server, never read from a request.
    campaign_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("campaigns.campaign_id", ondelete="SET NULL")
    )
    #: Set once by a group cancel: queued trials stop, in-flight ones finish and
    #: grade, and no failure after it is retried.
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    #: Set while the group is paused: queued trials and retries wait, launched
    #: ones finish and grade; cleared by resume.
    paused_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: When a retry last reopened the cancelled group; a slot its cancel stopped
    #: before then stays retryable, so a capped reopen strands nothing.
    reopened_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    selected_task_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    total_task_count: Mapped[int | None] = mapped_column(sa.Integer)
    target_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    retry_max_retries: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    retry_spend_ceiling_usd: Mapped[Decimal] = mapped_column(
        sa.Numeric(), nullable=False
    )
    planned_trial_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    gateway: Mapped[str | None] = mapped_column(sa.Text)
    agent_credential_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    judge_credential_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    environment: Mapped[str] = mapped_column(sa.Text, nullable=False)
    sandbox_project_id: Mapped[str | None] = mapped_column(sa.Text)
    sandbox_region: Mapped[str | None] = mapped_column(sa.Text)
    sandbox_machine_type: Mapped[str | None] = mapped_column(sa.Text)
    sandbox_provisioning_model: Mapped[str | None] = mapped_column(sa.Text)
    owner_only: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    #: The `run` part of the submit request, replayed by Run again; null before it.
    launch_request: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: The stack that launched the group; unlike its jobs' rows, a retag never moves it.
    #: NULL from an API older than the column; `launch_deployment` reads its jobs' then.
    deployment: Mapped[str | None] = mapped_column(
        sa.Text, nullable=True, default=current_deployment
    )
    created_at: Mapped[datetime] = created_at()


class RunGroupSummary(Base):
    """One group's calculated read: `summary` can be published, `detail` stays on REST.
    Written off the job's commit; its source columns let a list filter, no join."""

    __tablename__ = "run_group_summaries"

    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        primary_key=True,
    )
    dataset_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    custom_benchmark_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    submitted_by: Mapped[str] = mapped_column(sa.Text, nullable=False)
    owner_only: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    summary: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    trial_data_visible: Mapped[bool | None] = mapped_column(sa.Boolean)
    #: Moves only when the numbers do, so a pass that changes nothing writes nothing.
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The read model this row was written for; worker start refills any other.
    shape: Mapped[str] = mapped_column(sa.Text, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


class RunGroupActivity(Base):
    """A custom benchmark group's submitter and whether its trials still run, NULL when
    unknown. Only a trigger on the summary writes it, in the summary's own commit."""

    __tablename__ = "run_group_activity"

    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_group_summaries.group_id", ondelete="CASCADE"),
        primary_key=True,
    )
    submitted_by: Mapped[str | None] = mapped_column(sa.Text)
    active: Mapped[bool | None] = mapped_column(sa.Boolean)


class RunGroupKey(Base):
    """One key a run group carries: its submitter, the operator audience, or a benchmark
    share; an account lists the group when its stored permission list holds one."""

    __tablename__ = "run_group_keys"
    __table_args__ = (sa.Index("ix_run_group_keys_key", "key", "group_id"),)

    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        primary_key=True,
    )
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)


class RunGroupSummaryAsk(Base):
    """One request to recalculate a group, appended by triggers in the writing commit.
    Append-only with no foreign key, so concurrent job ends never wait on each other."""

    __tablename__ = "run_group_summary_asks"

    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)


class RunGroupReviewEvent(Base):
    """A change counter open review pages watch; the first bump creates its row."""

    __tablename__ = "run_group_review_events"
    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        primary_key=True,
    )
    revision: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default="0"
    )


class RunGroupPlacementDecision(Base):
    """The one placement candidate every sibling of a group starts at (164 KTD3)."""

    __tablename__ = "run_group_placement_decisions"
    __table_args__ = (
        sa.CheckConstraint("candidate_index >= 0", name="candidate_nonnegative"),
        sa.CheckConstraint(
            "(quota_paced_group_size IS NULL) = (quota_paced_wave_size IS NULL) "
            "AND (quota_paced_group_size IS NULL) "
            "= (quota_paced_headroom IS NULL) "
            "AND (quota_paced_group_size IS NULL) = (quota_paced_limit IS NULL)",
            name="quota_paced_complete",
        ),
        sa.CheckConstraint(
            "quota_paced_wave_size IS NULL OR quota_paced_wave_size >= 0",
            name="quota_paced_wave_nonneg",
        ),
        sa.CheckConstraint(
            "quota_paced_group_size IS NULL OR quota_paced_group_size >= 1",
            name="quota_paced_group_positive",
        ),
    )

    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        primary_key=True,
    )
    candidate_index: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    region: Mapped[str] = mapped_column(sa.Text, nullable=False)
    zone: Mapped[str | None] = mapped_column(sa.Text)
    #: The machine type the group's headroom was sized on (Macroscope r2).
    machine_type: Mapped[str | None] = mapped_column(sa.Text)
    #: Wave-pacing fields (180), typed not JSONB (category B). `metric` may be
    #: null on a full fit or a zero wave; `headroom`/`limit` use `metric`'s unit.
    quota_paced_metric: Mapped[str | None] = mapped_column(sa.Text)
    quota_paced_headroom: Mapped[float | None] = mapped_column(sa.Float)
    quota_paced_limit: Mapped[float | None] = mapped_column(sa.Float)
    quota_paced_wave_size: Mapped[int | None] = mapped_column(sa.Integer)
    quota_paced_group_size: Mapped[int | None] = mapped_column(sa.Integer)
    decided_by_job_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("job_submissions.job_id", ondelete="SET NULL")
    )
    decided_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


class GcpZoneStockout(Base):
    """The latest failed reservation insert per zone and shape, shared by every job;
    placement ranks a candidate behind others while its marks are recent."""

    __tablename__ = "gcp_zone_stockouts"

    zone: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    machine_type: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    observed_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    #: Compute's answer, for example `ZONE_RESOURCE_POOL_EXHAUSTED`.
    reason_code: Mapped[str] = mapped_column(sa.Text, nullable=False)
    observed_by_job_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("job_submissions.job_id", ondelete="SET NULL")
    )


class RunGroupTask(Base):
    """One ordered, digest-pinned task selected into a group."""

    __tablename__ = "run_group_tasks"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("task_id", "task_digest"),
            ("tasks.task_id", "tasks.digest"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("group_id", "task_id"),
        digest_check("task_digest"),
        digest_check("archive_digest"),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        # The review repair sweep reads only these rows (24 of 16,507, 2026-12-12).
        sa.Index(
            "ix_run_group_tasks_reviewed",
            "task_id",
            postgresql_where=sa.text("review_snapshot IS NOT NULL"),
        ),
    )

    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    archive_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The exact effective contract and source context selected for this iteration.
    review_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    #: Repair selection advances even when preparation cannot create a collection.
    review_last_attempted_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    #: Finishes up to here are settled: a preparation committed, or a refusal only a
    #: new finish can change was recorded.
    review_prepared_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    #: Private per-attempt claim token for atomic review credit/reset (STA-859B).
    review_claim_token: Mapped[UUID | None] = mapped_column(sa.Uuid)
    machine_result_role: Mapped[MachineResultRole] = mapped_column(
        sa.Text, nullable=False, server_default="task_score", default="task_score"
    )


class RunGroupTaskRevision(Base):
    """A draft revision that runs in one member's slot of a group, in place of its
    committed version; the slot keeps the member's task id."""

    __tablename__ = "run_group_task_revisions"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("group_id", "task_id"),
            ("run_group_tasks.group_id", "run_group_tasks.task_id"),
            name="fk_run_group_task_revisions_slot",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("revision_id", "revision_digest"),
            ("draft_revisions.revision_id", "draft_revisions.harbor_digest"),
            name="fk_run_group_task_revisions_revision_digest",
            ondelete="RESTRICT",
        ),
        digest_check("revision_digest"),
        digest_check("manifest_digest"),
    )

    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    draft_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    revision_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    revision_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)


class RunGroupTarget(Base):
    """One normalized harness/model entry shared by every child job."""

    __tablename__ = "run_group_targets"
    __table_args__ = (
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        sa.CheckConstraint("length(btrim(harness)) > 0", name="harness_nonempty"),
        sa.CheckConstraint(
            "harness_version IS NULL OR length(harness_version) BETWEEN 1 AND 64",
            name="harness_version_bounded",
        ),
        digest_check("lineup_digest"),
    )

    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    harness: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model_name: Mapped[str | None] = mapped_column(sa.Text)
    #: The harness CLI release frozen at launch; None when it ran unpinned.
    harness_version: Mapped[str | None] = mapped_column(sa.Text)
    #: Frozen canonical team lineup digest; None for non-team targets.
    lineup_digest: Mapped[str | None] = mapped_column(sa.Text)
    #: Optional human-readable team lineup label; None for non-team targets.
    lineup_label: Mapped[str | None] = mapped_column(sa.Text)


class RunGroupTeamTargetSeat(Base):
    """One frozen resolved seat configuration for a team run-group target."""

    __tablename__ = "run_group_team_target_seats"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("group_id", "target_ordinal"),
            ("run_group_targets.group_id", "run_group_targets.ordinal"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("target_ordinal >= 0", name="target_ordinal_nonnegative"),
        sa.CheckConstraint("length(btrim(seat_name)) > 0", name="seat_name_nonempty"),
        sa.CheckConstraint("length(btrim(cli)) > 0", name="cli_nonempty"),
        sa.CheckConstraint(
            "harness_version IS NULL OR length(harness_version) BETWEEN 1 AND 64",
            name="harness_version_bounded",
        ),
        sa.CheckConstraint(
            "gateway IS NULL OR gateway = 'litellm'", name="gateway_supported"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(options) = 'object'", name="options_is_object"
        ),
        sa.CheckConstraint("jsonb_typeof(labels) = 'object'", name="labels_is_object"),
    )

    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    target_ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    seat_name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    role: Mapped[str | None] = mapped_column(sa.Text)
    labels: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    cli: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model: Mapped[str | None] = mapped_column(sa.Text)
    reasoning: Mapped[str | None] = mapped_column(sa.Text)
    command_bound_model: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    command_bound_reasoning: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    harness_version: Mapped[str | None] = mapped_column(sa.Text)
    #: Nullable without FK so credential erasure never blocks historical reads.
    credential_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    gateway: Mapped[str | None] = mapped_column(sa.Text)
    options: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    is_scripted: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    is_override: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )


class RunGroupEnv(Base):
    """One reviewed environment selector frozen for a group."""

    __tablename__ = "run_group_env"
    __table_args__ = (
        sa.CheckConstraint(render_exact_selector_check(), name="exact_selector"),
    )

    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    value: Mapped[str] = mapped_column(sa.Text, nullable=False)


class RunGroupJob(Base):
    """One child job bound to exactly one selected group task."""

    __tablename__ = "run_group_jobs"
    __table_args__ = (
        sa.UniqueConstraint("group_id", "task_id", "job_id"),
        sa.ForeignKeyConstraint(
            ("group_id", "task_id"),
            ("run_group_tasks.group_id", "run_group_tasks.task_id"),
            ondelete="CASCADE",
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)


class RunGroupSampleOrdinal(Base):
    """One admitted sample ordinal under a group's frozen attempt policy."""

    __tablename__ = "run_group_sample_ordinals"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("group_id", "n_attempts"),
            ("run_groups.group_id", "run_groups.n_attempts"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("sample_ordinal >= 0", name="ordinal_nonnegative"),
        sa.CheckConstraint(
            "sample_ordinal < n_attempts", name="ordinal_below_attempt_count"
        ),
    )

    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    sample_ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    n_attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False)


class RunGroupAttemptSlot(Base):
    """One immutable logical sample coordinate within a run group."""

    __tablename__ = "run_group_attempt_slots"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("group_id", "task_id"),
            ("run_group_tasks.group_id", "run_group_tasks.task_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("group_id", "target_ordinal"),
            ("run_group_targets.group_id", "run_group_targets.ordinal"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("group_id", "sample_ordinal"),
            (
                "run_group_sample_ordinals.group_id",
                "run_group_sample_ordinals.sample_ordinal",
            ),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("group_id", "task_id", "target_ordinal", "sample_ordinal"),
        sa.UniqueConstraint("slot_id", "group_id", "task_id"),
        sa.CheckConstraint("target_ordinal >= 0", name="target_ordinal_nonnegative"),
        sa.CheckConstraint("sample_ordinal >= 0", name="sample_ordinal_nonnegative"),
    )

    # A client-made sentinel key lets a launch's slots go in as one INSERT returning
    # their rows, not one INSERT per slot (254 INSERTs for one launch on 2026-11-01).
    slot_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        default=uuid4,
        server_default=sa.func.gen_random_uuid(),
        insert_sentinel=True,
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    target_ordinal: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    sample_ordinal: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    created_at: Mapped[datetime] = created_at()


class RunGroupAttemptInitialJob(Base):
    """The exact initial child job whose batch covers one logical slot."""

    __tablename__ = "run_group_attempt_initial_jobs"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("slot_id", "group_id", "task_id"),
            (
                "run_group_attempt_slots.slot_id",
                "run_group_attempt_slots.group_id",
                "run_group_attempt_slots.task_id",
            ),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("group_id", "task_id", "job_id"),
            (
                "run_group_jobs.group_id",
                "run_group_jobs.task_id",
                "run_group_jobs.job_id",
            ),
            ondelete="CASCADE",
        ),
    )

    slot_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    job_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    created_at: Mapped[datetime] = created_at()


class RunGroupAttemptExecution(Base):
    """One physical execution retained in a logical slot's lineage."""

    __tablename__ = "run_group_attempt_executions"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("slot_id", "group_id", "task_id"),
            (
                "run_group_attempt_slots.slot_id",
                "run_group_attempt_slots.group_id",
                "run_group_attempt_slots.task_id",
            ),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("slot_id", "predecessor_attempt_number", "predecessor_job_id"),
            (
                "run_group_attempt_executions.slot_id",
                "run_group_attempt_executions.attempt_number",
                "run_group_attempt_executions.job_id",
            ),
            name="fk_run_group_attempt_executions_lineage",
            ondelete="RESTRICT",
        ),
        # A regrade on a slot may grade a newer version of the slot's task, so the job
        # alone is pinned; `task_id` stays the slot's.
        sa.ForeignKeyConstraint(
            ("job_id",), ("job_submissions.job_id",), ondelete="RESTRICT"
        ),
        sa.UniqueConstraint("slot_id", "attempt_number", "job_id"),
        sa.UniqueConstraint("slot_id", "job_id"),
        sa.CheckConstraint("attempt_number >= 0", name="attempt_nonnegative"),
        sa.CheckConstraint(
            "(attempt_number = 0 AND predecessor_attempt_number IS NULL "
            "AND predecessor_job_id IS NULL) OR "
            "(attempt_number > 0 AND predecessor_attempt_number = attempt_number - 1 "
            "AND predecessor_job_id IS NOT NULL)",
            name="predecessor_is_immediate",
        ),
        sa.CheckConstraint(
            "(automatic_retry_decision IS NULL) = "
            "(automatic_retry_evaluated_at IS NULL)",
            name="auto_retry_complete",
        ),
        sa.CheckConstraint(
            "automatic_retry_decision IS NULL OR automatic_retry_decision IN "
            "('scheduled', 'retry_count_exhausted', "
            "'spend_ceiling_exceeded', 'schedule_window_exceeded', "
            "'replacement_refused')",
            name="auto_retry_supported",
        ),
        sa.CheckConstraint(
            "(automatic_retry_decision IS NOT DISTINCT FROM "
            "'replacement_refused') = "
            "(automatic_retry_error IS NOT NULL)",
            name="auto_retry_error_exact",
        ),
        sa.Index(
            "uq_run_group_attempt_executions_replacement_job",
            "job_id",
            unique=True,
            postgresql_where=sa.text("attempt_number > 0"),
        ),
        sa.Index(
            "uq_run_group_attempt_executions_replaces_trial_id",
            "replaces_trial_id",
            unique=True,
            postgresql_where=sa.text("replaces_trial_id IS NOT NULL"),
        ),
    )

    slot_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    attempt_number: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    job_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    predecessor_attempt_number: Mapped[int | None] = mapped_column(sa.Integer)
    predecessor_job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    reason_code: Mapped[SystemErrorKind | None] = mapped_column(
        pg_enum(SystemErrorKind, "system_error_kind")
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    automatic_retry_decision: Mapped[str | None] = mapped_column(sa.Text)
    automatic_retry_evaluated_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    automatic_retry_error: Mapped[str | None] = mapped_column(sa.Text)
    #: The void or failed trial this rerun replaces; trials carry no slot of their own.
    replaces_trial_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("trials.trial_id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = created_at()


class RunGroupAttemptCurrentExecution(Base):
    """The sole execution authorized to satisfy one logical slot."""

    __tablename__ = "run_group_attempt_current_executions"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("slot_id", "attempt_number", "job_id"),
            (
                "run_group_attempt_executions.slot_id",
                "run_group_attempt_executions.attempt_number",
                "run_group_attempt_executions.job_id",
            ),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("attempt_number >= 0", name="attempt_nonnegative"),
    )

    slot_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    attempt_number: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    job_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
        onupdate=sa.func.now(),
    )


class RunGroupOperatorRetryRequest(Base):
    """One durable group-level operator retry authorization."""

    __tablename__ = "run_group_operator_retry_requests"
    __table_args__ = (
        sa.UniqueConstraint("submitted_by", "idempotency_key"),
        sa.CheckConstraint("length(btrim(idempotency_key)) > 0", name="key_nonempty"),
        sa.CheckConstraint(
            "max_replacements BETWEEN 1 AND 256", name="max_replacements_bounded"
        ),
        sa.CheckConstraint("affected_count >= 0", name="affected_nonnegative"),
        sa.CheckConstraint("created_count >= 0", name="created_nonnegative"),
        sa.CheckConstraint(
            "created_count <= max_replacements", name="created_within_authority"
        ),
        sa.CheckConstraint("skipped_count >= 0", name="skipped_nonnegative"),
        sa.CheckConstraint(
            "created_count + skipped_count = affected_count",
            name="counts_complete",
        ),
        digest_check("request_digest"),
    )

    request_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    submitted_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    request_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    max_replacements: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    affected_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    created_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    skipped_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    created_at: Mapped[datetime] = created_at()


class RunGroupOperatorRetryReason(Base):
    """One typed failure reason selected by an operator authorization."""

    __tablename__ = "run_group_operator_retry_reasons"
    __table_args__ = (
        sa.CheckConstraint(
            "reason_code IN ("
            + ", ".join(f"'{kind.value}'" for kind in OPERATOR_RETRYABLE_SYSTEM_ERRORS)
            + ")",
            name="reason_retryable",
        ),
    )

    request_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey(
            "run_group_operator_retry_requests.request_id", ondelete="CASCADE"
        ),
        primary_key=True,
    )
    reason_code: Mapped[SystemErrorKind] = mapped_column(
        pg_enum(SystemErrorKind, "system_error_kind"), primary_key=True
    )


class RunGroupAttemptRetryRequest(Base):
    """One idempotent authorization to replace a slot's current execution."""

    __tablename__ = "run_group_attempt_retry_requests"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("slot_id", "group_id", "task_id"),
            (
                "run_group_attempt_slots.slot_id",
                "run_group_attempt_slots.group_id",
                "run_group_attempt_slots.task_id",
            ),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("slot_id", "source_attempt_number", "source_job_id"),
            (
                "run_group_attempt_executions.slot_id",
                "run_group_attempt_executions.attempt_number",
                "run_group_attempt_executions.job_id",
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("slot_id", "replacement_attempt_number", "replacement_job_id"),
            (
                "run_group_attempt_executions.slot_id",
                "run_group_attempt_executions.attempt_number",
                "run_group_attempt_executions.job_id",
            ),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("submitted_by", "idempotency_key"),
        sa.UniqueConstraint("slot_id", "source_attempt_number"),
        sa.CheckConstraint("length(btrim(idempotency_key)) > 0", name="key_nonempty"),
        sa.CheckConstraint("max_retries >= 0", name="max_retries_nonnegative"),
        sa.CheckConstraint("spend_ceiling_usd >= 0", name="spend_ceiling_nonnegative"),
        sa.CheckConstraint(
            "replacement_attempt_number = source_attempt_number + 1",
            name="replacement_is_next_attempt",
        ),
        digest_check("request_digest"),
    )

    request_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    operator_request_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey(
            "run_group_operator_retry_requests.request_id", ondelete="RESTRICT"
        ),
        index=True,
    )
    slot_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    submitted_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    request_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_attempt_number: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    source_job_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    reason_code: Mapped[SystemErrorKind] = mapped_column(
        pg_enum(SystemErrorKind, "system_error_kind"), nullable=False
    )
    next_attempt_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    max_retries: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    #: The automatic scheduler's frozen ceiling; null on an operator's request.
    spend_ceiling_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric())
    replacement_attempt_number: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    replacement_job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    created_at: Mapped[datetime] = created_at()


class RunGroupAdditionalGradingRequest(Base):
    """One idempotent "Add a judge" press on a run group and what it queued."""

    __tablename__ = "run_group_additional_grading_requests"
    __table_args__ = (
        sa.UniqueConstraint("submitted_by", "idempotency_key"),
        sa.CheckConstraint("length(btrim(idempotency_key)) > 0", name="key_nonempty"),
        sa.CheckConstraint(
            "queued_count >= 0 AND skipped_count >= 0 AND refused_count >= 0",
            name="counts_nonnegative",
        ),
        sa.CheckConstraint(
            "cardinality(job_ids) = queued_count", name="job_ids_match_queued"
        ),
        digest_check("request_digest"),
    )

    request_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    submitted_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: sha256 of the group, the judge env and the judge credential.
    request_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    queued_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    skipped_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    refused_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    #: The additional gradings this press queued, replayed by a repeat of the key.
    job_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    estimated_usd: Mapped[Decimal] = mapped_column(sa.Numeric, nullable=False)
    created_at: Mapped[datetime] = created_at()
