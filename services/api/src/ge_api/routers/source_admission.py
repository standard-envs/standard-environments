"""Per-process admission for source archive work, upload bodies and file reads."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from threading import BoundedSemaphore

from fastapi import HTTPException, Request

from ge_api.deps import CurrentUser
from ge_core.harness_package import MAX_ARCHIVE

# Each archive worker materializes at most 128 MiB; ingress holds at most 32 MiB.
_SOURCE_SLOTS = BoundedSemaphore(2)
_UPLOAD_SLOTS = BoundedSemaphore(2)
_FILE_SLOTS = BoundedSemaphore(2)
_SOURCE_USERS: set[str] = set()
_UPLOAD_USERS: set[str] = set()
_FILE_USERS: set[str] = set()
UPLOAD_BODY_SECONDS = 60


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
    """Bound archive work independently of clients still sending their upload bodies."""
    with _admit(_SOURCE_SLOTS, _SOURCE_USERS, principal.user_id):
        yield


async def public_file_slot(principal: CurrentUser) -> AsyncIterator[None]:
    """Bound package reads and upstream file connections independently of archives."""
    with _admit(_FILE_SLOTS, _FILE_USERS, principal.user_id):
        yield


@asynccontextmanager
async def uploaded_archive(request: Request, user_id: str) -> AsyncIterator[bytes]:
    """Receive at most 32 MiB within the body deadline under an upload slot, then hold
    an archive slot too while the caller works on the bytes."""
    with _admit(_UPLOAD_SLOTS, _UPLOAD_USERS, user_id):
        content = bytearray()
        try:
            async with asyncio.timeout(UPLOAD_BODY_SECONDS):
                async for chunk in request.stream():
                    if len(content) + len(chunk) > MAX_ARCHIVE:
                        raise HTTPException(413, "Harness archive exceeds 32 MiB")
                    content.extend(chunk)
        except TimeoutError as exc:
            raise HTTPException(
                408, "Harness upload exceeded the 60 second body deadline"
            ) from exc
        with _admit(_SOURCE_SLOTS, _SOURCE_USERS, user_id):
            yield bytes(content)
