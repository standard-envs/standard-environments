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
from ge_api.deps import CurrentUser
from ge_api.routers.task_qa_sessions import BATCH_SECONDS
from ge_api.services.live_changes import live_wakes, readable_subjects

router = APIRouter(prefix="/live", tags=["live"])


@router.get("/stream")
async def stream(
    request: Request,
    principal: CurrentUser,
    s: Annotated[list[str] | None, Query()] = None,
) -> StreamingResponse:
    """Send each batch of changed subjects, and `resync` after notices may be lost."""
    # Review note: no per-user stream cap. A tab opens one stream and closes it while
    # hidden, and no socket or task exhaustion has been measured; a cap needs that reason.
    factory = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    # Review note: access is checked once, at subscribe, by the approved plan's rule; a
    # frame carries only a subject name the viewer already held, and every re-read
    # goes through REST, so a viewer who loses access gets the REST refusal next read.
    async with factory() as db:
        subjects = await readable_subjects(db, principal, s or ())

    async def frames() -> AsyncIterator[str]:
        """Clear each wake before reading changes, so a notice mid-frame is kept;
        after a frame, hold `BATCH_SECONDS`, so a burst costs one re-read a second."""
        with live_wakes.subscribe(subjects) as live:
            yield f"event: ready\ndata: {json.dumps(sorted(subjects))}\n\n"
            while not await request.is_disconnected():
                await live.wake.wait()
                live.wake.clear()
                changed, resync = live.take()
                if resync:
                    yield "event: resync\ndata: {}\n\n"
                elif changed:
                    yield f"data: {json.dumps(changed)}\n\n"
                    await asyncio.sleep(BATCH_SECONDS)
                else:
                    yield ": heartbeat\n\n"

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"},
    )
