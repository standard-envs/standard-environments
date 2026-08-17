"""In-memory job queue.

Honest caveat first: this satisfies the `JobQueue` protocol but *not* its
durability contract. State is process-local, so a restart loses every pending
job. It is correct for tests and for a single-process laptop loop, and it is
wrong for anything else -- the durable adapter (Cloud Tasks or a Postgres job
table) is what P1 needs before a real job can be trusted to survive a deploy
(SPEC 8.7 item 1).

What it does implement faithfully is the *lease* model, because that is the
part application code must be written against from the start. A worker that
assumes dequeue-removes will be broken by the durable backend; a worker written
against leases here works unchanged.

Leases are checked lazily, on dequeue, rather than by a sweeper task. A queue
that needs a background thread to be correct is a queue that silently stops
being correct when the thread dies.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from ge_core.ports.queue import QueuedJob, QueuedJobState


class InMemoryQueue:
    """Process-local `JobQueue` with expiring leases."""

    def __init__(self, *, lease_seconds: int = 300, max_attempts: int = 3) -> None:
        self._jobs: dict[UUID, QueuedJob] = {}
        self._order: list[UUID] = []  # FIFO; enqueue order is the only priority
        self._lease_seconds = lease_seconds
        self._max_attempts = max_attempts
        self._lock = asyncio.Lock()

    async def enqueue(self, job: QueuedJob) -> QueuedJob:
        async with self._lock:
            stored = job.model_copy(
                update={
                    "state": QueuedJobState.PENDING,
                    "enqueued_at": job.enqueued_at or _now(),
                    "max_attempts": job.max_attempts or self._max_attempts,
                }
            )
            if stored.job_id not in self._jobs:
                self._order.append(stored.job_id)
            self._jobs[stored.job_id] = stored
            return stored

    async def dequeue(
        self, *, kinds: list[str] | None = None, lease_seconds: int | None = None
    ) -> QueuedJob | None:
        lease = lease_seconds or self._lease_seconds
        async with self._lock:
            now = _now()
            self._reclaim_expired(now)
            for job_id in self._order:
                job = self._jobs[job_id]
                if job.state is not QueuedJobState.PENDING:
                    continue
                if kinds is not None and job.kind not in kinds:
                    continue
                if job.available_at is not None and job.available_at > now:
                    continue  # delayed retry not yet due
                leased = job.model_copy(
                    update={
                        "state": QueuedJobState.LEASED,
                        "attempts": job.attempts + 1,
                        "lease_token": uuid4().hex,
                        "lease_expires_at": now + timedelta(seconds=lease),
                    }
                )
                self._jobs[job_id] = leased
                return leased
            return None

    async def ack(self, job: QueuedJob) -> None:
        async with self._lock:
            current = self._require(job)
            if current.lease_token != job.lease_token:
                # A worker whose lease already expired must not mark complete
                # work that someone else has since picked up.
                raise StaleLease(job.job_id)
            self._jobs[job.job_id] = current.model_copy(
                update={"state": QueuedJobState.DONE, "lease_token": None}
            )

    async def nack(
        self, job: QueuedJob, *, error: str | None = None, retry_in_seconds: int = 0
    ) -> None:
        async with self._lock:
            current = self._require(job)
            if current.lease_token != job.lease_token:
                raise StaleLease(job.job_id)
            exhausted = current.attempts >= current.max_attempts
            self._jobs[job.job_id] = current.model_copy(
                update={
                    "state": QueuedJobState.FAILED
                    if exhausted
                    else QueuedJobState.PENDING,
                    "lease_token": None,
                    "lease_expires_at": None,
                    "available_at": _now() + timedelta(seconds=retry_in_seconds)
                    if retry_in_seconds
                    else None,
                    "last_error": error,
                }
            )

    async def get(self, job_id: UUID) -> QueuedJob | None:
        async with self._lock:
            return self._jobs.get(job_id)

    async def pending_count(self, *, kinds: list[str] | None = None) -> int:
        async with self._lock:
            self._reclaim_expired(_now())
            return sum(
                1
                for job in self._jobs.values()
                if job.state is QueuedJobState.PENDING
                and (kinds is None or job.kind in kinds)
            )

    # -- internals -------------------------------------------------------

    def _require(self, job: QueuedJob) -> QueuedJob:
        current = self._jobs.get(job.job_id)
        if current is None:
            raise KeyError(f"unknown job {job.job_id}")
        return current

    def _reclaim_expired(self, now: datetime) -> None:
        """Return jobs whose worker died mid-lease.

        Attempts are not decremented: a job that keeps killing its worker is a
        job that should eventually stop being retried, and a crash is evidence
        against it just as an exception would be.
        """
        for job_id, job in self._jobs.items():
            if (
                job.state is QueuedJobState.LEASED
                and job.lease_expires_at is not None
                and job.lease_expires_at <= now
            ):
                exhausted = job.attempts >= job.max_attempts
                self._jobs[job_id] = job.model_copy(
                    update={
                        "state": QueuedJobState.FAILED
                        if exhausted
                        else QueuedJobState.PENDING,
                        "lease_token": None,
                        "lease_expires_at": None,
                        "last_error": job.last_error or "lease expired",
                    }
                )


class StaleLease(Exception):
    """Raised when ack/nack presents a lease token that is no longer current."""

    def __init__(self, job_id: UUID) -> None:
        super().__init__(f"stale lease for job {job_id}")
        self.job_id = job_id


def _now() -> datetime:
    return datetime.now(UTC)
