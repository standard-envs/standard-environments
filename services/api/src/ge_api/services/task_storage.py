"""Task-store reads on a request path: an outage is a 503 to retry, never a 500."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from ge_core.ports.storage import ObjectStorage


class TaskStorageUnreachable(RuntimeError):
    """The task store did not answer while a request read it; a retry may succeed."""

    def __init__(self) -> None:
        """The message the 503 shows."""
        super().__init__("Can't reach task storage right now; retry in a moment.")


@contextmanager
def task_storage_reachable(storage: ObjectStorage) -> Iterator[None]:
    """Raise `TaskStorageUnreachable` for a failure *storage* calls transient, once its
    own retries are spent; every other error passes through unchanged."""
    try:
        yield
    except Exception as exc:
        if storage.is_transient(exc):
            raise TaskStorageUnreachable() from exc
        raise
