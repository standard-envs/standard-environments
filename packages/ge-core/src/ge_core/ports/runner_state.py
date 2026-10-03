"""Runner state port (SN-KTD5): the handle a remote runner writes before every
provider call lives in the database, never on the host the runner runs on."""

from __future__ import annotations

from typing import Protocol, runtime_checkable
from uuid import UUID


@runtime_checkable
class HandleStore(Protocol):
    """Where a remote runner keeps its per-job handle."""

    async def load(self, job_id: UUID) -> str | None:
        """The job's handle JSON, or None when none was saved."""
        ...

    async def save(self, job_id: UUID, provider: str, handle: str) -> None:
        """Replace the job's handle; committed before this returns."""
        ...


class HandleStoreUnavailable(RuntimeError):
    """This process was built without a database to keep runner state in."""


class UnconfiguredHandleStore:
    """The store of a process built without a database; every call refuses."""

    async def load(self, job_id: UUID) -> str | None:
        """Refuse: there is nowhere to read runner state from."""
        raise HandleStoreUnavailable(f"no handle store for job {job_id}")

    async def save(self, job_id: UUID, provider: str, handle: str) -> None:
        """Refuse: there is nowhere to keep runner state."""
        raise HandleStoreUnavailable(f"no handle store for job {job_id}")
