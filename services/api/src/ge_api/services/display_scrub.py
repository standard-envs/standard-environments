"""Indexed credential generations for fail-closed prepared display reads."""

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, User


class DisplayScrubChanged(OSError):
    """Signal that a leased request needs a fresh credential-generation attempt."""


async def scrub_generation(
    session: AsyncSession, job: JobSubmission, *, lock: bool = False
) -> int:
    """Read one owner's epoch, optionally serializing reads with credential changes."""
    if job.submitted_by is None:
        return 0
    query = sa.select(User.display_scrub_generation).where(
        User.user_id == job.submitted_by
    )
    if lock:
        query = query.with_for_update(read=True)
    generation = await session.scalar(query)
    if generation is None:
        raise OSError("display_scrub_owner_unavailable")
    return generation
