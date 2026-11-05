"""Settings > Activity: work in flight and plugin launches, for the owner alone."""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Query

from ge_api.deps import DbSession, Owner
from ge_api.schemas import ActivityRead
from ge_api.services.activity import read_activity

router = APIRouter(prefix="/admin/activity", tags=["admin"])

#: The window the section opens on when no `since` is given.
DEFAULT_WINDOW = timedelta(days=30)


@router.get("", response_model=ActivityRead)
async def get_activity(
    principal: Owner,
    session: DbSession,
    since: Annotated[datetime | None, Query()] = None,
) -> ActivityRead:
    """Counts only: no task, run or trajectory leaves this route (runs.py ruling)."""
    start = since or datetime.now(UTC) - DEFAULT_WINDOW
    activity = await read_activity(session, start)
    return ActivityRead.model_validate({"since": start, **asdict(activity)})
