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
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ge_api.db.base import Base, Timestamp, created_at, pg_enum
from ge_core.models.credential import CredentialRole
from ge_core.models.job_env import (
    CODEX_JUDGE_MODEL_PATTERN,
    JOB_ENV_SELECTOR_VALUES,
    OPENROUTER_JUDGE_ROUTE_PATTERN,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus

if TYPE_CHECKING:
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
    backend it was reviewed for; ``AGY_MODEL_EFFORT`` pairs per measured agy
    slug), while the application and runner repeat both rules before process
    launch.  The CHECK expression is derived from the registry so this table
    cannot drift from the application surface; the migration keeps its own
    frozen snapshot, and widening the registry without a matching migration
    fails at row-insert time rather than silently.
    """

    __tablename__ = "job_env"
    __table_args__ = (
        sa.CheckConstraint(
            " OR ".join(
                (
                    *(
                        "(name = '{name}' AND value IN ({values}))".format(
                            name=name,
                            values=", ".join(f"'{value}'" for value in sorted(values)),
                        )
                        for name, values in sorted(JOB_ENV_SELECTOR_VALUES.items())
                    ),
                    # The provider LLM-judge route, admitted by the same shape
                    # the registry reviews (litellm routing, not a subprocess).
                    "(name = 'REWARDKIT_JUDGE'"
                    f" AND value ~ '{OPENROUTER_JUDGE_ROUTE_PATTERN}'"
                    " AND value NOT LIKE '%%sk-%%')",
                    # Codex judge models by shape (migration 128): omitting
                    # this here made a metadata-built schema refuse what the
                    # migrated schema admits (Devin, PR 99).
                    "(name = 'REWARDKIT_MODEL'"
                    f" AND value ~ '{CODEX_JUDGE_MODEL_PATTERN}'"
                    " AND value NOT LIKE '%%sk-%%')",
                )
            ),
            name="exact_selector",
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    value: Mapped[str] = mapped_column(sa.Text, nullable=False)

    job: Mapped[JobSubmission] = relationship(back_populates="env")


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


class JobSubmission(Base):
    """One job we accepted, from queue to completion."""

    __tablename__ = "job_submissions"
    __table_args__ = (
        sa.CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        sa.CheckConstraint("max_attempts >= 1", name="max_attempts_positive"),
        sa.CheckConstraint(
            "estimated_usd IS NULL OR estimated_usd >= 0",
            name="estimated_usd_non_negative",
        ),
        sa.CheckConstraint(
            "terminal_status IS NULL OR terminal_status IN "
            "('succeeded', 'failed', 'cancelled')",
            name="terminal_status_is_terminal",
        ),
        # The claim query orders by this; without the index every poll scans
        # the whole table, and the poll runs every second forever.
        sa.Index(
            "ix_job_submissions_claimable",
            "kind",
            "available_at",
            postgresql_where=sa.text("status = 'pending'"),
        ),
        sa.Index("ix_job_submissions_status", "status"),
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
    status: Mapped[RunStatus] = mapped_column(
        pg_enum(RunStatus, "run_status"),
        nullable=False,
        default=RunStatus.PENDING,
    )
    #: Harbor's `--env` provider: "docker" locally, "gke" in cloud (D12).
    environment: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default="docker"
    )
    harbor_job_config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )

    # --- durability: what lets status() and collect() work after a restart --
    #: The provider's handle -- a pid locally, a GKE job name in cloud.
    #: Persisted the moment the child starts, because a job we launched and
    #: cannot find again is worse than one we never launched.
    external_ref: Mapped[str | None] = mapped_column(sa.Text)
    output_dir: Mapped[str | None] = mapped_column(sa.Text)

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

    @property
    def is_exhausted(self) -> bool:
        return self.attempts >= self.max_attempts
