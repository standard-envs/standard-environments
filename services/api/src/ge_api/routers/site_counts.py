"""The public site's catalog counts, read by the landing Worker via the blog bridge."""

from fastapi import APIRouter, Response

from ge_api.deps import DbSession
from ge_api.services.site_counts import SiteCountsOut, read_site_counts

router = APIRouter(prefix="/blog", tags=["blog"])


@router.get("/site-counts")
async def get_site_counts(session: DbSession, response: Response) -> SiteCountsOut:
    """One row read; the database recounts at commit whenever the catalog changes."""
    response.headers["Cache-Control"] = "no-store"
    return await read_site_counts(session)
