"""Per-process admission for source archive reads and file reads."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from threading import BoundedSemaphore

from fastapi import HTTPException

from ge_api.deps import CurrentUser

_SOURCE_SLOTS = BoundedSemaphore(2)
_FILE_SLOTS = BoundedSemaphore(2)
_SOURCE_USERS: set[str] = set()
_FILE_USERS: set[str] = set()


@contextmanager
def _admit(slots: BoundedSemaphore, users: set[str], user_id: str) -> Iterator[None]:
    """Admit one operation per principal without queuing or idle identity state."""
    if user_id in users or not slots.acquire(blocking=False):
        raise HTTPException(
            429, "Source service is busy; retry shortly", headers={"Retry-After": "30"}
        )
    users.add(user_id)
    try:
        yield
    finally:
        users.remove(user_id)
        slots.release()


async def source_slot(principal: CurrentUser) -> AsyncIterator[None]:
    """Bound archive reads and repository imports."""
    with _admit(_SOURCE_SLOTS, _SOURCE_USERS, principal.user_id):
        yield


async def public_file_slot(principal: CurrentUser) -> AsyncIterator[None]:
    """Bound package reads and upstream file connections independently of archives."""
    with _admit(_FILE_SLOTS, _FILE_USERS, principal.user_id):
        yield
