"""Draft access for the public site, issued only to signed-in admins and devs."""

from fastapi import APIRouter, Response

from ge_api.deps import ApiConfig, CurrentUser
from ge_api.services.blog_drafts import issue_token

router = APIRouter(prefix="/blog", tags=["blog"])


# An admin or dev API key may mint this too: that key already carries the role's full
# API power, and a draft token only reads drafts, so it grants nothing the key lacks.
@router.post("/draft-access")
async def draft_access(
    principal: CurrentUser, settings: ApiConfig, response: Response
) -> dict[str, str | int]:
    """Exchange a signed-in admin or dev session for a twelve-hour draft token."""
    response.headers["Cache-Control"] = "no-store"
    return issue_token(principal, settings)
