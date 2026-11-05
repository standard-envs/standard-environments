"""One live stream per tab: subject names only, never data; every re-read goes
through REST and its own read rule."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from ge_api.db.session import get_sessionmaker
from ge_api.deps import CurrentUser, get_services
from ge_api.services.live_changes import (
    BATCH_SECONDS,
    live_wakes,
    readable_subjects,
    refresh_privileged_subjects,
)
from ge_core.ports.identity import Principal

router = APIRouter(prefix="/live", tags=["live"])


@router.get("/stream")
async def stream_changes(
    request: Request,
    principal: CurrentUser,
    s: Annotated[list[str] | None, Query()] = None,
) -> StreamingResponse:
    """Send each batch of changed subjects, and `resync` after notices may be lost."""
    # Review note: no per-user stream cap. A tab opens one stream and closes it while
    # hidden, and no socket or task exhaustion was measured; a cap needs that reason.
    factory = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    headers = dict(request.headers)
    # Resource access is admitted at subscribe; operator and owner subjects also revalidate
    # before ready or changed frames, and every content re-read goes through REST.
    async with factory() as db:
        subjects = await readable_subjects(db, principal, s or ())

    async def current_principal(user_id: str) -> Principal | None:
        """Reauthenticate the presented credential for the original account."""
        current = await get_services(request).identity.authenticate(headers)
        return current if current is not None and current.user_id == user_id else None

    async def frames() -> AsyncIterator[str]:
        """Clear each wake before reading changes, so a notice mid-frame is kept;
        after a frame, hold `BATCH_SECONDS`, so a burst costs one re-read a second."""
        with live_wakes.subscribe(subjects) as live:
            async with factory() as db:
                current = await refresh_privileged_subjects(
                    db, principal, live.subjects, current_principal
                )
            revoked = current is None or (bool(subjects) and not current)
            live_wakes.restrict(live, current or frozenset())
            yield f"event: ready\ndata: {json.dumps(sorted(live.subjects))}\n\n"
            while not await request.is_disconnected():
                await live.wake.wait()
                live.wake.clear()
                changed, resync, heartbeat = live.take()
                if changed or resync:
                    if not revoked:
                        async with factory() as db:
                            current = await refresh_privileged_subjects(
                                db, principal, live.subjects, current_principal
                            )
                        revoked = current is None or (bool(subjects) and not current)
                        live_wakes.restrict(live, current or frozenset())
                    changed = [
                        subject for subject in changed if subject in live.subjects
                    ]
                if resync and not revoked:
                    yield "event: resync\ndata: {}\n\n"
                elif changed:
                    yield f"data: {json.dumps(changed)}\n\n"
                    await asyncio.sleep(BATCH_SECONDS)
                elif heartbeat:
                    # A stale private wake is not a heartbeat; only the shared timer
                    # requests one, even when it arrived during an account lookup.
                    yield "event: heartbeat\ndata: {}\n\n"

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"},
    )
