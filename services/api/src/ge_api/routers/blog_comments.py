"""Public comments on published blog posts, reached through the public site's Worker."""

from uuid import UUID

from fastapi import APIRouter, Request, Response

from ge_api.deps import ApiConfig, DbSession, DraftAuthor
from ge_api.services import blog_comments as comments
from ge_api.services.blog_comments import PublicCommentIn, PublicCommentOut

router = APIRouter(prefix="/blog", tags=["blog"])


@router.get("/comments")
async def list_post_comments(
    post: str, session: DbSession, response: Response
) -> list[PublicCommentOut]:
    """A published post's comments, oldest first; anyone may read them."""
    response.headers["Cache-Control"] = "no-store"
    return await comments.list_comments(session, post)


@router.post("/comments")
async def add_post_comment(
    body: PublicCommentIn,
    request: Request,
    settings: ApiConfig,
    session: DbSession,
    response: Response,
) -> PublicCommentOut:
    """Post a comment on a published post as its page sends it; no sign-in needed."""
    response.headers["Cache-Control"] = "no-store"
    signed = comments.signed_post(request.headers.get("authorization", ""), settings)
    return await comments.add_comment(session, body, signed)


@router.delete("/comments/{comment_id}")
async def delete_post_comment(
    comment_id: UUID, _: DraftAuthor, session: DbSession
) -> dict[str, str]:
    """Delete a public comment for good; admins and devs only."""
    await comments.delete_comment(session, comment_id)
    return {"deleted": str(comment_id)}
