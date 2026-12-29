"""Category B -- the durable job record (SPEC 8.7 item 1).

`jobs` in SPEC 7.1's category A list is Harbor's `JobResult`: what came back.
This table is the other half, and it is entirely ours: what we promised to run,
who asked for it, what it cost them to be allowed to, and where the running
process can be found again after we restart.

Those are two different records that share one word, and merging them would put
mutable operational state into a table whose whole justification is that it
never changes.

**Why the job state is a table.** One Temporal `JobWorkflow` drives each row, but
the row is the state machine: a lost workflow is recovered by a new chain from it.

**Why the config is jsonb.** `harbor_job_config` is a Harbor `JobConfig` we pass
through untouched (`JobSpec.harbor_job_config` is typed as a plain dict for the
same reason). No query ever reads into it; it is handed to Harbor verbatim.
That is category A reasoning applied to a document that happens to travel
outbound, and it is the one deliberate exception in this half of the schema --
not a settings blob, because nothing here is a setting anyone toggles.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ge_api.db.base import (
    Base,
    Timestamp,
    created_at,
    current_deployment,
    digest_check,
    pg_enum,
)
from ge_api.db.job_env_sql import render_exact_selector_check
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE
from ge_core.models.credential import CredentialRole
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus

if TYPE_CHECKING:
    from ge_api.db.tables.gateway_routes import JobGatewayRoute
    from ge_api.db.tables.model_routes import JobModelRoute


class JobEnv(Base):
    """One reviewed environment selector for one job (tickets 101 and 022).

    `REWARDKIT_JUDGE=codex` selects *which* judge runs -- a selector, not a
    secret -- and there was no per-job channel for it at all: the runner's
    `extra_env` existed and nothing populated it from the queue, so a job could
    carry a judge credential and still not say what to use it for.

    The database CHECK admits only the shared registry's exact selector
    name/value pairs.  A deferred database trigger separately validates the
    complete mapping (each ``REWARDKIT_MODEL`` value pairs only with the judge
    backend it was reviewed for; effort selectors pair only with their named
    CLI backend, and AGY remains required per measured slug), while the
    application and runner repeat both rules before process
    launch.  The CHECK expression is derived from the registry so this table
    cannot drift from the application surface; the migration keeps its own
    frozen snapshot, and widening the registry without a matching migration
    fails at row-insert time rather than silently.
    """

    __tablename__ = "job_env"
    __table_args__ = (
        # Rendered from the provider table — one source for ORM, migrations,
        # and the mapping trigger (138.A; see db/job_env_sql.py).
        sa.CheckConstraint(render_exact_selector_check(), name="exact_selector"),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    value: Mapped[str] = mapped_column(sa.Text, nullable=False)

    job: Mapped[JobSubmission] = relationship(back_populates="env")


class JobLogRedactionContext(Base):
    """One immutable capture's scrub inputs, stored only in the secret store."""

    __tablename__ = "job_log_redaction_contexts"

    context_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    secret_ref: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = created_at()
    invalidated_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    purged_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    purge_attempted_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )


class JobLogRedactionCredential(Base):
    """Credential identities remain attached to every inherited material copy."""

    __tablename__ = "job_log_redaction_credentials"

    association_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, default=uuid4
    )

    context_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_log_redaction_contexts.context_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )


class JobCredential(Base):
    """One credential bound to one job, in one role (ticket 101).

    Primary-keyed on `(job_id, role)`, so a job holds at most one credential
    per role. That is the honest cardinality of a Harbor trial -- one harness,
    one judge -- rather than a limit being imposed: the constraint is what
    makes "which credential drove the agent?" answerable with a lookup instead
    of a convention about ordering.
    """

    __tablename__ = "job_credentials"

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    role: Mapped[CredentialRole] = mapped_column(
        pg_enum(CredentialRole, "credential_role"), primary_key=True
    )
    #: CASCADE here and only here. `cost_attribution` keeps its own nullable
    #: reference so a finished trial's provenance survives its credential
    #: (D14); losing this link on a *queued* job costs a re-submit, and
    #: blocking a user erasure to preserve it would be the wrong trade.
    credential_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = created_at()

    job: Mapped[JobSubmission] = relationship(back_populates="credentials")


class JobTeamLineup(Base):
    """Frozen effective team lineup snapshot attached to one team-harness job."""

    __tablename__ = "job_team_lineups"
    __table_args__ = (
        digest_check("lineup_digest"),
        digest_check("source_task_digest"),
        sa.CheckConstraint("n_seats >= 1", name="n_seats_positive"),
        sa.CheckConstraint(
            "jsonb_typeof(effective_team) = 'object'",
            name="effective_team_is_object",
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    lineup_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_task_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Secret-free resolved `metadata.team` snapshot frozen at submission.
    effective_team: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    n_seats: Mapped[int] = mapped_column(sa.Integer, nullable=False)


class JobTeamSeat(Base):
    """One frozen resolved seat configuration within a team-harness job."""

    __tablename__ = "job_team_seats"
    __table_args__ = (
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

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_team_lineups.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    seat_name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    role: Mapped[str | None] = mapped_column(sa.Text)
    labels: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    cli: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model: Mapped[str | None] = mapped_column(sa.Text)
    reasoning: Mapped[str | None] = mapped_column(sa.Text)
    harness_version: Mapped[str | None] = mapped_column(sa.Text)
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
    #: What the seat runs on, for a reader that loads it in its own query.
    grant: Mapped[JobSeatCredential | None] = relationship(viewonly=True, lazy="raise")


class JobSeatCredential(Base):
    """What one model seat of a team-harness job runs on: its key and binding."""

    __tablename__ = "job_seat_credentials"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("job_id", "seat_name"),
            ("job_team_seats.job_id", "job_team_seats.seat_name"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("length(btrim(seat_name)) > 0", name="seat_name_nonempty"),
        sa.CheckConstraint(
            "binding IS NULL OR jsonb_typeof(binding) = 'object'",
            name="binding_is_object",
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    seat_name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: What the seat was admitted to run on this key (STA-1073); never a secret.
    binding: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    #: NULL when the platform's gateway serves the seat with no saved key.
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="CASCADE"),
        index=True,
    )
    created_at: Mapped[datetime] = created_at()


class JobSandboxImage(Base):
    """One local image name a job's task uses, and the registry digest a
    remote VM pulls for it (121). Resolved at submit from `environment_images`."""

    __tablename__ = "job_sandbox_images"

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    reference: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    registry_reference: Mapped[str] = mapped_column(sa.Text, nullable=False)

    job: Mapped[JobSubmission] = relationship(back_populates="sandbox_images")


class JobLaunchNeed(Base):
    """What a gcpbatch run-group child's VM needs per trial, derived once from its tasks
    so its group's placement sums every sibling; no row: not derived yet."""

    __tablename__ = "job_launch_needs"
    __table_args__ = (
        sa.CheckConstraint(
            "cpus >= 0 AND memory_mib >= 0 AND boot_disk_gb >= 0",
            name="sizes_non_negative",
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: The agent phase's vCPU and MiB need; zero for a GPU agent or none declared.
    cpus: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    memory_mib: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    #: All the trials the job runs, fixed once admitted; a pick applies the row's
    #: current stamp to them for the trials sharing one VM.
    trials: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    declared: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    reserve: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    #: The CPU type the job named, which its need never sizes below; null sizes the
    #: need on each type its group places on.
    floor: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    boot_disk_gb: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    #: The group's type the job launched on, set by its launch; null before then.
    submitted_on: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    #: The type its agent starts on: a GPU job's first shape, else its CPU base; null
    #: for a need kept before this column, which counts at the candidate's type.
    own_type: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    #: The GPU types its request allows, comma-joined in order ("" for any); null for
    #: a CPU job or a need kept before this column.
    own_gpu_types: Mapped[str | None] = mapped_column(sa.Text, nullable=True)


class JobSandboxGpu(Base):
    """The GPUs one phase of a gcpbatch job's task declares; no row: none."""

    __tablename__ = "job_sandbox_gpus"

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    phase: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    #: Acceptable types in the task's preference order; empty: any.
    gpu_types: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )

    job: Mapped[JobSubmission] = relationship(back_populates="sandbox_gpus")

    @classmethod
    def rows(cls, gpus: dict[str, Any] | None) -> list[JobSandboxGpu]:
        """Rows for the `gpus` sandbox kwarg admission wrote (phase -> request)."""
        return [
            cls(phase=phase, count=int(r["count"]), gpu_types=list(r.get("types", ())))
            for phase, r in (gpus or {}).items()
        ]

    @classmethod
    def copies(cls, rows: list[JobSandboxGpu]) -> list[JobSandboxGpu]:
        """Fresh rows for a retry, equal to `rows`."""
        return cls.rows(cls.kwarg(rows))

    @staticmethod
    def kwarg(rows: list[JobSandboxGpu]) -> dict[str, Any]:
        """The `gpus` sandbox kwarg these rows hold; empty for a CPU job."""
        return {r.phase: {"count": r.count, "types": list(r.gpu_types)} for r in rows}


class RunnerHandle(Base):
    """A remote runner's per-job handle (SN-KTD5). It has no foreign key because an FK
    check waited on the worker's `FOR UPDATE` job lock before #1227."""

    __tablename__ = "runner_handles"

    job_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    provider: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The provider's handle document, written and read verbatim.
    handle: Mapped[str] = mapped_column(sa.Text, nullable=False)
    updated_at: Mapped[datetime] = created_at()


class JobProviderPhase(Base):
    """One remote execution phase of a job (121): what the provider reported.

    Timings are the cost basis 226 reads; `output_digest` addresses the phase's
    shipped tree in the lane's bucket.
    """

    __tablename__ = "job_provider_phases"

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    phase: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    provider: Mapped[str] = mapped_column(sa.Text, nullable=False)
    external_job_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    external_uid: Mapped[str | None] = mapped_column(sa.Text)
    state: Mapped[str | None] = mapped_column(sa.Text)
    machine_type: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime | None] = mapped_column(Timestamp)
    scheduled_at: Mapped[datetime | None] = mapped_column(Timestamp)
    running_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: When a VM was secured, distinct from `running_at`'s container boot (183).
    capacity_acquired_at: Mapped[datetime | None] = mapped_column(Timestamp)
    ended_at: Mapped[datetime | None] = mapped_column(Timestamp)
    harbor_status: Mapped[str | None] = mapped_column(sa.Text)
    harbor_exit_code: Mapped[int | None] = mapped_column(sa.Integer)
    output_digest: Mapped[str | None] = mapped_column(sa.Text)

    job: Mapped[JobSubmission] = relationship(back_populates="provider_phases")


#: `JobSubmission.kind` of a run.
HARBOR_RUN_KIND = "harbor_run"
#: `JobSubmission.grading_purpose`: a regrade replaces the counted grade; an
#: additional grading is another judge's grade kept beside it, never counted.
REPLACE_GRADING = "replace"
ADDITIONAL_GRADING = "additional"


class JobSubmission(Base):
    """One job we accepted, from queue to completion."""

    __tablename__ = "job_submissions"
    __table_args__ = (
        sa.UniqueConstraint("job_id", "task_id"),
        sa.CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        sa.CheckConstraint("max_attempts >= 1", name="max_attempts_positive"),
        sa.CheckConstraint(
            "estimated_usd IS NULL OR estimated_usd >= 0",
            name="estimated_usd_non_negative",
        ),
        sa.CheckConstraint(
            "judge_estimated_usd IS NULL OR judge_estimated_usd >= 0",
            name="judge_estimated_usd_non_negative",
        ),
        sa.CheckConstraint(
            "terminal_status IS NULL OR terminal_status IN "
            "('succeeded', 'failed', 'cancelled')",
            name="terminal_status_is_terminal",
        ),
        sa.CheckConstraint(
            "failure_stage IS NULL OR failure_stage IN ('agent', 'grader')",
            name="failure_stage_known",
        ),
        sa.CheckConstraint(
            "NOT (retry_of_job_id IS NOT NULL AND retry_of_trial_id IS NOT NULL)",
            name="one_retry_source",
        ),
        sa.CheckConstraint(
            f"grading_purpose IN ('{REPLACE_GRADING}', '{ADDITIONAL_GRADING}')",
            name="grading_purpose_known",
        ),
        sa.CheckConstraint(
            f"grading_purpose = '{REPLACE_GRADING}' OR retry_of_trial_id IS NOT NULL",
            name="additional_grading_regrades_a_trial",
        ),
        # Skill2Env was removed on 2026-11-21: no worker claims the kind any more.
        sa.CheckConstraint(
            "kind <> 'skill2env_generate' OR status NOT IN ('pending', 'running')",
            name="skill2env_retired",
        ),
        # The admission query orders by this; without it every pass scans the table.
        sa.Index(
            "ix_job_submissions_claimable",
            "kind",
            "available_at",
            postgresql_where=sa.text("status = 'pending'"),
        ),
        sa.Index(
            "ix_job_submissions_image_build_progress_pending",
            "available_at",
            "finished_at",
            "job_id",
            postgresql_where=sa.text(
                "kind = 'image_build' AND status IN "
                "('succeeded', 'failed', 'cancelled') AND output_dir IS NOT NULL "
                "AND image_build_progress_terminalized_at IS NULL"
            ),
        ),
        sa.Index("ix_job_submissions_status", "status"),
        sa.Index(
            "ix_job_submissions_usage_close_pending",
            "job_id",
            postgresql_where=sa.text("usage_close_pending IS true"),
        ),
        sa.Index(
            "ix_job_submissions_look_at",
            "look_at",
            postgresql_where=sa.text("look_at IS NOT NULL"),
        ),
        sa.Index(
            "ix_job_submissions_due_at",
            "due_at",
            postgresql_where=sa.text("due_at IS NOT NULL"),
        ),
        sa.Index(
            "ix_job_submissions_placement_held_at",
            "placement_held_at",
            postgresql_where=sa.text("placement_held_at IS NOT NULL"),
        ),
        sa.Index(
            "ix_job_submissions_runner_image_held_at",
            "runner_image_held_at",
            postgresql_where=sa.text("runner_image_held_at IS NOT NULL"),
        ),
        sa.CheckConstraint(
            "orchestration IN ('temporal', 'external')", name="orchestration_known"
        ),
        sa.CheckConstraint(
            # The dependent rollout layer (#640) maps runner_image holds in all
            # three API projections through the shared sandbox-stage helpers.
            "wait_reason IS NULL OR wait_reason IN ('image_publish', "
            "'sandbox_preflight', 'runner_image', 'capacity', 'studio_lane', "
            "'group_concurrency', "
            "'not_before')",
            name="wait_reason_known",
        ),
        # The dispatcher's start pass: live rows that have no workflow yet.
        sa.Index(
            "ix_job_submissions_needs_workflow",
            "deployment",
            "submitted_at",
            postgresql_where=sa.text(
                "orchestration = 'temporal' AND workflow_run_id IS NULL "
                "AND status IN ('pending'::run_status, 'running'::run_status)"
            ),
        ),
        sa.Index(
            "ix_job_submissions_task_recent_runs",
            "task_id",
            sa.desc("submitted_at").nulls_last(),
            sa.desc("job_id"),
            postgresql_where=sa.text("kind = 'harbor_run' AND purged_at IS NULL"),
        ),
    )

    #: Ours, made at submit time before Harbor has any id; every table keys on it.
    #: Made in Python as the insert sentinel, so one flush can insert many jobs.
    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        default=uuid4,
        server_default=sa.func.gen_random_uuid(),
        insert_sentinel=True,
    )
    #: Routing key, so adding a job kind touches the worker and nothing else.
    kind: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default=HARBOR_RUN_KIND
    )
    submitted_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL"), index=True
    )
    #: Billing organization; filled by `trg_job_submissions_fill_organization`.
    organization_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    #: The authoritative task scope for ordinary platform launches. Gate and
    #: historical rows may be NULL; new POST /jobs rows always populate it.
    task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="SET NULL"), index=True
    )
    #: Typed terminal classification. User-visible retries never parse last_error.
    failure_stage: Mapped[str | None] = mapped_column(sa.Text)
    failure_reason: Mapped[str | None] = mapped_column(sa.Text)
    failure_retryable: Mapped[bool | None] = mapped_column(sa.Boolean)
    #: A replacement is a new immutable attempt, linked to the attempt it replaces.
    retry_of_job_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="RESTRICT"),
        unique=True,
    )
    retry_of_trial_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey(
            "trials.trial_id",
            name="fk_job_submissions_retry_of_trial_id",
            ondelete="RESTRICT",
            use_alter=True,
        ),
        index=True,
    )
    #: `replace`: a regrade whose complete grade becomes the counted one. `additional`:
    #: another judge's grade, stored and shown beside the counted one, never counted.
    grading_purpose: Mapped[str] = mapped_column(
        sa.Text,
        nullable=False,
        default=REPLACE_GRADING,
        server_default=REPLACE_GRADING,
    )
    #: The original agent job whose retained output a grader-only regrade uses.
    #: Unlike Trial.job_id this survives the replacement trial upsert.
    source_agent_job_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="RESTRICT"),
        index=True,
    )
    #: Private import provenance and reported results. Platform runs leave this null.
    imported_history: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    #: The server-classified source outcome and original trial id, if known.
    source_agent_provenance: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    source_evidence_digest: Mapped[str | None] = mapped_column(sa.Text)
    #: 182: a durable digest this job retained (e.g. a completed agent phase),
    #: so a grader-stage retry can regrade it instead of re-running the agent.
    retained_output_ref: Mapped[str | None] = mapped_column(sa.Text)
    #: 422: transport launch retries spent so far, on the row so a worker
    #: handoff or restart never restarts the budget (Codex security r2).
    gateway_launch_retries: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    #: `external` rows record runs we did not launch; no workflow adopts them.
    orchestration: Mapped[str] = mapped_column(
        sa.Text, nullable=False, default="temporal", server_default="temporal"
    )
    #: The stack whose dispatcher and sweeps own this row (`Settings.deployment`).
    deployment: Mapped[str] = mapped_column(
        sa.Text, nullable=False, default=current_deployment, server_default="local"
    )
    #: Private route generation rotated on each deployment change (STA-859B).
    review_route_token: Mapped[UUID | None] = mapped_column(sa.Uuid)
    #: Launched keeping no per-run key copy: logs are scrubbed on read by pattern
    #: and vault material, never withheld for a missing copy (2026-09-29).
    log_redaction_by_pattern: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    #: The `job-<job_id>` run driving this row; NULL means it needs one started.
    workflow_run_id: Mapped[str | None] = mapped_column(sa.Text)
    #: What a PENDING job waits on, for the API.
    wait_reason: Mapped[str | None] = mapped_column(sa.Text)
    #: Composite preparation identity; Temporal calls retain the request workflow ID.
    runner_image_workflow_id: Mapped[str | None] = mapped_column(sa.Text)
    runner_image_run_id: Mapped[str | None] = mapped_column(sa.Text)
    runner_image_started_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    runner_image_digest: Mapped[str | None] = mapped_column(sa.Text)
    runner_image_error: Mapped[str | None] = mapped_column(sa.Text)
    status: Mapped[RunStatus] = mapped_column(
        pg_enum(RunStatus, "run_status"),
        nullable=False,
        default=RunStatus.PENDING,
    )
    #: Terminal status and late-attempt writes mark usage recovery on this job.
    usage_close_pending: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    #: Harbor's `--env` provider: "docker" locally, "gke" in cloud (D12).
    environment: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default="docker"
    )
    #: Per-job provider selection (121), names only: the estate a `gcpbatch`
    #: job runs in. NULL on the local lane. Image mappings are rows
    #: (`sandbox_images`); per-phase facts are rows (`provider_phases`).
    sandbox_project_id: Mapped[str | None] = mapped_column(sa.Text)
    sandbox_region: Mapped[str | None] = mapped_column(sa.Text)
    sandbox_machine_type: Mapped[str | None] = mapped_column(sa.Text)
    sandbox_provisioning_model: Mapped[str | None] = mapped_column(sa.Text)
    sandbox_vcpus: Mapped[int | None] = mapped_column(sa.Integer)
    sandbox_memory_mib: Mapped[int | None] = mapped_column(sa.Integer)
    sandbox_disk_gib: Mapped[int | None] = mapped_column(sa.Integer)
    #: A `[[steps]]` or shared-verifier task: the `gcpbatch` agent phase grades in
    #: place and no grader job follows; its trial regrades later as a grader phase.
    sandbox_graded_in_place: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    #: Object-storage prefix holding a remote lane's bulk output (121).
    artifact_ref: Mapped[str | None] = mapped_column(sa.Text)
    harbor_job_config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )

    # --- durability: what lets status() and collect() work after a restart --
    #: The provider's handle -- a pid locally, a GKE job name in cloud.
    #: Persisted the moment the child starts, because a job we launched and
    #: cannot find again is worse than one we never launched.
    external_ref: Mapped[str | None] = mapped_column(sa.Text)
    output_dir: Mapped[str | None] = mapped_column(sa.Text)
    image_build_progress_terminalized_at: Mapped[datetime | None] = mapped_column(
        Timestamp
    )

    # --- attempts and cancellation -------------------------------------------
    attempts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    max_attempts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="3"
    )
    #: Durable user intent, separate from terminal status. A running job stays
    #: RUNNING until the worker proves shutdown and destroys credential files,
    #: but no restart or new workflow may turn this request back into spend.
    cancel_requested_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: A group Cancel for the Batch grader, kept if a Retry reopens the group.
    batch_grader_cancel_requested_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Cancellation has begun, so the dispatcher stops waking the row to deliver it.
    cancellation_started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Durable proof that Harbor itself is done. The public status remains
    #: RUNNING while result ingestion/bookkeeping is retried, but this marker
    #: permanently removes the row from every launch and launch-recovery path.
    terminal_status: Mapped[RunStatus | None] = mapped_column(
        pg_enum(RunStatus, "run_status")
    )
    terminal_error: Mapped[str | None] = mapped_column(sa.Text)
    #: Bounded retries for collecting/ingesting any already-terminal result.
    #: Separate from launch attempts: this counter must never make completed
    #: paid work launchable again.
    terminalization_attempts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    #: Set in the future to delay a retry.
    available_at: Mapped[datetime] = created_at()
    #: When the owning workflow must next look at this row; a trigger sets it when
    #: another writer changes a column `phase_of` reads (migration 20261030_look_at).
    look_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: The owning workflow's own next due time (a backoff or retry); only it writes it.
    due_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Running but holding no provider job: since when it waits for capacity. The
    #: reconcile retries a group's oldest; one that places or ends wakes the next.
    placement_held_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Queued and waiting on a registry, Temporal or worker policy: since when. The
    #: oldest row per identity and exact digest (or unpinned group) is retried.
    runner_image_held_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: When this held head may next probe its runner image, even after wake delivery.
    runner_image_retry_at: Mapped[datetime | None] = mapped_column(Timestamp)

    # --- metering (SPEC 5.5): refused before starting, not reconciled after -
    estimated_usd: Mapped[float | None] = mapped_column(sa.Float)
    #: `_launch_estimate_usd`'s judge share of `estimated_usd`, 0.0 with no paid judge
    #: and NULL when none was stored; the retry ceiling counts a paid judge at no less.
    judge_estimated_usd: Mapped[float | None] = mapped_column(sa.Float)
    #: The per-run virtual key model traffic was routed through (D10).
    litellm_key: Mapped[str | None] = mapped_column(sa.Text)
    #: Immutable snapshot of the credential tier selected at launch.
    credential_source: Mapped[CredentialSource | None] = mapped_column(
        pg_enum(CredentialSource, "credential_source")
    )
    #: Reviewed per-job environment selectors (tickets 101 and 022).
    #:
    #: Rows rather than a jsonb column, and the rule caught the first draft:
    #: `world_settings` was a jsonb god-object that arrived one convenient
    #: column at a time, and a per-job `extra_env` blob is that first column.
    #: Real rows also make the safety property a CHECK rather than a promise.
    env: Mapped[list[JobEnv]] = relationship(
        back_populates="job", cascade="all, delete-orphan", lazy="selectin"
    )

    #: The credentials this run authenticates with, one per role.
    #:
    #: A relationship rather than a column because a trial needs two: the agent
    #: drives the harness and the verifier's judge authenticates separately,
    #: usually to a different provider (R24). `selectin` so the worker's launch
    #: path costs one extra query per job rather than one per role.
    credentials: Mapped[list[JobCredential]] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    model_route: Mapped[JobModelRoute | None] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
        lazy="selectin",
        uselist=False,
    )
    gateway_route: Mapped[JobGatewayRoute | None] = relationship(
        back_populates="job", lazy="selectin", uselist=False
    )
    sandbox_images: Mapped[list[JobSandboxImage]] = relationship(
        back_populates="job", cascade="all, delete-orphan", lazy="selectin"
    )
    sandbox_gpus: Mapped[list[JobSandboxGpu]] = relationship(
        back_populates="job", cascade="all, delete-orphan", lazy="selectin"
    )
    provider_phases: Mapped[list[JobProviderPhase]] = relationship(
        back_populates="job", cascade="all, delete-orphan", lazy="selectin"
    )

    @property
    def environment_kwargs(self) -> dict[str, Any]:
        """The provider selection as the runner port carries it (121)."""
        if self.environment == "docker":
            kwargs: dict[str, Any] = {}
            source_images = (
                ((self.harbor_job_config or {}).get("environment") or {}).get("kwargs")
                or {}
            ).get("source_build_images")
            if source_images is not None:
                kwargs["source_build_images"] = source_images
            if self.sandbox_images:
                kwargs["images"] = {
                    row.reference: row.registry_reference for row in self.sandbox_images
                }
            return kwargs
        # A GCP row names its estate; a row without one keeps only the shape it froze.
        kwargs = {}
        if self.sandbox_project_id is not None or self.sandbox_region is not None:
            kwargs["project_id"] = self.sandbox_project_id
            kwargs["region"] = self.sandbox_region
        if self.sandbox_machine_type:
            kwargs["machine_type"] = self.sandbox_machine_type
        if self.sandbox_provisioning_model:
            kwargs["provisioning_model"] = self.sandbox_provisioning_model
        if self.sandbox_disk_gib:
            kwargs["disk_gb"] = self.sandbox_disk_gib
        if self.sandbox_gpus:
            kwargs["gpus"] = JobSandboxGpu.kwarg(self.sandbox_gpus)
        if self.sandbox_graded_in_place:
            kwargs[GRADED_IN_PLACE] = True
        if self.sandbox_images:
            kwargs["images"] = {
                row.reference: row.registry_reference for row in self.sandbox_images
            }
        return kwargs

    @hybrid_property
    def replaces_grade(self) -> bool:
        """Whether this job, once complete, becomes the counted grade of the trial it
        regrades; a hybrid so queries and aliases share the one rule."""
        return self.grading_purpose == REPLACE_GRADING

    @hybrid_property
    def adds_grade(self) -> bool:
        """Whether this job is another judge's grade, shown beside the counted one."""
        return self.grading_purpose == ADDITIONAL_GRADING

    def credential_for(self, role: CredentialRole) -> UUID | None:
        """The credential id bound to *role*, or None.

        A method rather than two properties so adding a role stays an enum
        member and a row -- which is the whole reason this is modelled as a
        role instead of a pair of nullable columns.
        """
        for binding in self.credentials:
            if binding.role is role:
                return binding.credential_id
        return None

    last_error: Mapped[str | None] = mapped_column(sa.Text)
    submitted_at: Mapped[datetime] = created_at()
    started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    finished_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: 455: an admin purged this run's files; the row stays for spend and lineage.
    purged_at: Mapped[datetime | None] = mapped_column(Timestamp)

    @property
    def is_exhausted(self) -> bool:
        return self.attempts >= self.max_attempts
