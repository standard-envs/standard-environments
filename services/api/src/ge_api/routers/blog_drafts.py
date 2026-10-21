"""Draft access for the public site: the app's sign-in vouches for admins and devs."""

from fastapi import APIRouter, Response

from ge_api.deps import ApiConfig, CurrentUser
from ge_api.services.blog_drafts import issue_token

router = APIRouter(prefix="/blog", tags=["blog"])


@router.post("/draft-access")
async def draft_access(
    principal: CurrentUser, settings: ApiConfig, response: Response
) -> dict[str, str | int]:
    """Exchange a signed-in admin or dev session for a twelve-hour draft token."""
    response.headers["Cache-Control"] = "no-store"
    return issue_token(principal, settings)
