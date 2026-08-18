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
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, pg_enum
from ge_core.ports.runner import RunStatus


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
    #: Set in the future to delay a retry.
    available_at: Mapped[datetime] = created_at()

    # --- metering (SPEC 5.5): refused before starting, not reconciled after -
    estimated_usd: Mapped[float | None] = mapped_column(sa.Float)
    #: The per-run virtual key model traffic was routed through (D10).
    litellm_key: Mapped[str | None] = mapped_column(sa.Text)
    #: Which vault credential this run should authenticate with (ticket 101).
    #: NULL means platform-metered, and `litellm_key` is what pays.
    #:
    #: **A reference, resolved at launch rather than at enqueue.** Storing the
    #: materialised environment on the queue row would put an OAuth token in a
    #: `jsonb` column that survives in `pg_dump`, in a replica, and in whatever
    #: read the queue for debugging -- for as long as the job sat waiting. The
    #: id costs one lookup in the worker and keeps the plaintext's lifetime the
    #: length of a subprocess launch.
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL"),
    )

    last_error: Mapped[str | None] = mapped_column(sa.Text)
    submitted_at: Mapped[datetime] = created_at()
    started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    finished_at: Mapped[datetime | None] = mapped_column(Timestamp)

    @property
    def is_exhausted(self) -> bool:
        return self.attempts >= self.max_attempts
