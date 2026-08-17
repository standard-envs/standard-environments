"""Job queue port.

`harbor run` is a process: if it dies, the job dies. The queue is half of the
durability we wrap around it (SPEC 8.7 item 1) -- submit, queue, worker, status,
resume -- so a lab's 5,000-trial job survives a deploy. The other half is the
JobRunner's persisted handle; neither works without the other.

That requirement shapes the protocol. Dequeue *leases* rather than removes: a
worker that dies mid-job must not take the job with it, so an unacked lease
expires and the job becomes visible again. Ack and nack are therefore mandatory
and explicit -- a queue you can only pop from cannot recover from a crash.

    InMemoryQueue     -> process-local, POC only   (see the adapter's caveat)
    CloudTasksQueue   -> durable, survives restart (P1)
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, Field


class QueuedJobState(StrEnum):
    PENDING = "pending"
    LEASED = "leased"
    DONE = "done"
    FAILED = "failed"


class QueuedJob(BaseModel):
    """One unit of deferred work.

    `payload` is a dict rather than a typed union because the queue must not
    know what kinds of work exist -- adding a job kind should touch the worker
    and nothing else. `kind` is the routing key; workers claim what they
    understand. This is the one place a loose dict is correct: the queue is a
    transport, not a record we own (contrast SPEC 7.1 category B).
    """

    job_id: UUID
    kind: str
    payload: dict[str, Any] = Field(default_factory=dict)
    state: QueuedJobState = QueuedJobState.PENDING
    submitted_by: str | None = None
    enqueued_at: datetime | None = None
    available_at: datetime | None = None  # set in the future to delay a retry
    attempts: int = 0
    max_attempts: int = 3
    lease_token: str | None = None  # proves the acker is the current lessee
    lease_expires_at: datetime | None = None
    last_error: str | None = None

    @property
    def is_exhausted(self) -> bool:
        return self.attempts >= self.max_attempts


@runtime_checkable
class JobQueue(Protocol):
    """At-least-once work distribution with recoverable leases.

    Implementations must guarantee that a job leased by a worker that never
    acks becomes available again once its lease expires. Workers must therefore
    be idempotent -- at-least-once is the only delivery guarantee that survives
    a hard kill, and pretending otherwise loses jobs.
    """

    async def enqueue(self, job: QueuedJob) -> QueuedJob: ...

    async def dequeue(
        self, *, kinds: list[str] | None = None, lease_seconds: int = 300
    ) -> QueuedJob | None:
        """Lease the next available job, or None if there is nothing to do.

        `kinds` filters by routing key. The returned job carries a lease_token
        that ack/nack must present.
        """
        ...

    async def ack(self, job: QueuedJob) -> None:
        """Mark leased work complete. A stale lease_token must be rejected."""
        ...

    async def nack(
        self, job: QueuedJob, *, error: str | None = None, retry_in_seconds: int = 0
    ) -> None:
        """Return work to the queue, or fail it once attempts are exhausted."""
        ...

    async def get(self, job_id: UUID) -> QueuedJob | None:
        """Read a job's current state -- the status half of submit/status/resume."""
        ...

    async def pending_count(self, *, kinds: list[str] | None = None) -> int: ...
