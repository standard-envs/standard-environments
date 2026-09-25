"""Category B -- the durable job record (SPEC 8.7 item 1).

`jobs` in SPEC 7.1's category A list is Harbor's `JobResult`: what came back.
This table is the other half, and it is entirely ours: what we promised to run,
who asked for it, what it cost them to be allowed to, and where the running
process can be found again after we restart.

Those are two different records that share one word, and merging them would put
mutable operational state into a table whose whole justification is that it
never changes.

**Why the queue is a table.** `harbor run` is a process; if it dies, the job
dies. `ge_core`'s `InMemoryQueue` documents itself as process-local and not
durable, so a lab's 5,000-trial job would not survive a deploy. The lease
columns here implement the same protocol the `JobQueue` port describes --
lease rather than remove, explicit ack and nack, an expired lease becoming
visible again -- against Postgres, where `SELECT ... FOR UPDATE SKIP LOCKED`
makes it correct across many workers. Moving to Cloud Tasks later replaces the
claim query, not the record.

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
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ge_api.db.base import Base, Timestamp, created_at, pg_enum
from ge_api.db.job_env_sql import render_exact_selector_check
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


class JobSubmission(Base):
    """One job we accepted, from queue to completion."""

    __tablename__ = "job_submissions"
    __table_args__ = (
        sa.UniqueConstraint("job_id", "task_id"),
        sa.CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        sa.CheckConstraint("max_attempts >= 1", name="max_attempts_positive"),
        sa.CheckConstraint(
            "environment <> 'awsbatch' OR (sandbox_vcpus IS NOT NULL "
            "AND sandbox_vcpus > 0 "
            "AND sandbox_memory_mib IS NOT NULL AND sandbox_memory_mib >= 512 "
            "AND sandbox_disk_gib IS NOT NULL AND sandbox_disk_gib >= 100)",
            name="aws_resources_complete",
        ),
        sa.CheckConstraint(
            "estimated_usd IS NULL OR estimated_usd >= 0",
            name="estimated_usd_non_negative",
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
        # The claim query orders by this; without the index every poll scans
        # the whole table, and the poll runs every second forever.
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
        sa.CheckConstraint(
            "orchestration IN ('temporal', 'external')", name="orchestration_known"
        ),
        sa.CheckConstraint(
            "wait_reason IS NULL OR wait_reason IN ('image_publish', "
            "'sandbox_preflight', 'capacity', 'studio_lane', 'group_concurrency', "
            "'not_before')",
            name="wait_reason_known",
        ),
        # The dispatcher's start pass: live rows that have no workflow yet.
        sa.Index(
            "ix_job_submissions_needs_workflow",
            "submitted_at",
            postgresql_where=sa.text(
                "orchestration = 'temporal' AND workflow_run_id IS NULL "
                "AND terminal_status IS NULL "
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

    #: Ours, generated at submit time -- before Harbor has produced anything to
    #: have an id of. This is the id that indexes every other table.
    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    #: Routing key, so adding a job kind touches the worker and nothing else.
    kind: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default="harbor_run"
    )
    submitted_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL"), index=True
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
    #: The original agent job whose retained output a grader-only regrade uses.
    #: Unlike Trial.job_id this survives the replacement trial upsert.
    source_agent_job_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="RESTRICT"),
        index=True,
    )
    source_evidence_digest: Mapped[str | None] = mapped_column(sa.Text)
    #: 182: a durable digest this job retained (e.g. a completed agent phase),
    #: so a grader-stage retry can regrade it instead of re-running the agent.
    retained_output_ref: Mapped[str | None] = mapped_column(sa.Text)
    #: 422: transport launch retries spent so far, on the row so a worker
    #: handoff or restart never restarts the budget (Codex security r2).
    gateway_launch_retries: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    #: 422: set only while a `resolve_sandbox` local-only-image refusal is held
    #: on the publish it started; the worker clears all three once it launches.
    pending_image_publish_workflow_id: Mapped[str | None] = mapped_column(sa.Text)
    pending_image_publish_run_id: Mapped[str | None] = mapped_column(sa.Text)
    pending_image_publish_dataset: Mapped[str | None] = mapped_column(sa.Text)
    pending_image_publish_deadline_at: Mapped[datetime | None] = mapped_column(
        Timestamp
    )
    #: 427: submit deferred this gcpbatch job's registry liveness probe; the
    #: worker clears it once the images are verified at claim.
    sandbox_preflight_pending_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: `external` rows record runs we did not launch; no workflow adopts them.
    orchestration: Mapped[str] = mapped_column(
        sa.Text, nullable=False, default="temporal", server_default="temporal"
    )
    #: The `job-<job_id>` run driving this row; NULL means it needs one started.
    workflow_run_id: Mapped[str | None] = mapped_column(sa.Text)
    #: What a PENDING job waits on, for the API.
    wait_reason: Mapped[str | None] = mapped_column(sa.Text)
    status: Mapped[RunStatus] = mapped_column(
        pg_enum(RunStatus, "run_status"),
        nullable=False,
        default=RunStatus.PENDING,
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

    # --- lease protocol (mirrors the JobQueue port) -----------------------
    attempts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    max_attempts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="3"
    )
    #: Proves the acker is the current lessee. A worker that comes back from a
    #: long GC pause must not be able to ack work someone else has taken over.
    lease_token: Mapped[UUID | None] = mapped_column(sa.Uuid)
    lease_expires_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Durable user intent, separate from terminal status. A running job stays
    #: RUNNING until the worker proves shutdown and destroys credential files,
    #: but a lease expiry must never turn this request back into spend.
    cancel_requested_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Marks a lease as cancellation-owned rather than a pre-launch capacity
    #: reservation. Such leases are safely adoptable on subsequent ticks.
    cancellation_started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Durable proof that Harbor itself is done. The public status remains
    #: RUNNING while result ingestion/bookkeeping is retried, but this marker
    #: permanently removes the row from every launch/reclaim path.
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

    # --- metering (SPEC 5.5): refused before starting, not reconciled after -
    estimated_usd: Mapped[float | None] = mapped_column(sa.Float)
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
    provider_phases: Mapped[list[JobProviderPhase]] = relationship(
        back_populates="job", cascade="all, delete-orphan", lazy="selectin"
    )

    @property
    def environment_kwargs(self) -> dict[str, Any]:
        """The provider selection as the runner port carries it (121)."""
        if self.environment == "docker":
            if not self.sandbox_images:
                return {}
            return {
                "images": {
                    row.reference: row.registry_reference for row in self.sandbox_images
                }
            }
        if self.environment == "awsbatch":
            return {
                "resources": {
                    "vcpus": self.sandbox_vcpus,
                    "memory_mib": self.sandbox_memory_mib,
                    "disk_gib": self.sandbox_disk_gib,
                    "architecture": "x86_64",
                },
                "images": {
                    row.reference: row.registry_reference for row in self.sandbox_images
                },
            }
        if self.sandbox_project_id is None and self.sandbox_region is None:
            return {}
        kwargs: dict[str, Any] = {
            "project_id": self.sandbox_project_id,
            "region": self.sandbox_region,
        }
        if self.sandbox_machine_type:
            kwargs["machine_type"] = self.sandbox_machine_type
        if self.sandbox_provisioning_model:
            kwargs["provisioning_model"] = self.sandbox_provisioning_model
        if self.sandbox_disk_gib:
            kwargs["disk_gb"] = self.sandbox_disk_gib
        if self.sandbox_images:
            kwargs["images"] = {
                row.reference: row.registry_reference for row in self.sandbox_images
            }
        return kwargs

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
