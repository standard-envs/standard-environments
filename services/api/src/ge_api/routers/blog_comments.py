"""Public comments on published blog posts, reached through the public site's Worker."""

from collections.abc import Callable, Coroutine
from typing import Annotated, Any
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.routing import APIRoute

from ge_api.deps import ApiConfig, DbSession, DraftAuthor
from ge_api.services import blog_comments as comments
from ge_api.services.blog_comments import PublicCommentIn, PublicCommentOut


class CommentRoute(APIRoute):
    """Bound public comment bodies before FastAPI buffers and parses their JSON."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Keep reviewer and author upload limits unchanged."""
        handler = super().get_route_handler()

        async def bounded(request: Request) -> Response:
            """Count streamed bytes even without an honest Content-Length."""
            if request.method == "POST":
                declared = request.headers.get("content-length", "")
                significant = declared.lstrip("0") if declared.isdecimal() else ""
                maximum = str(comments.COMMENT_REQUEST_BYTES)
                if len(significant) > len(maximum) or (
                    len(significant) == len(maximum) and significant > maximum
                ):
                    raise HTTPException(413, "Comment requests must be at most 64 KiB.")
                chunks: list[bytes] = []
                size = 0
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > comments.COMMENT_REQUEST_BYTES:
                        raise HTTPException(
                            413, "Comment requests must be at most 64 KiB."
                        )
                    chunks.append(chunk)
                request._body = b"".join(chunks)
            return await handler(request)

        return bounded


router = APIRouter(prefix="/blog", tags=["blog"], route_class=CommentRoute)


@router.get("/comments")
async def list_post_comments(
    post: Annotated[str, Query(max_length=512)],
    session: DbSession,
    response: Response,
    limit: Annotated[int | None, Query(ge=1, le=comments.COMMENT_PAGE_MAX)] = None,
    cursor: Annotated[str | None, Query(max_length=128)] = None,
) -> list[PublicCommentOut]:
    """Read oldest-first pages; bounded legacy callers may still read a full array."""
    response.headers["Cache-Control"] = "no-store"
    legacy = limit is None and cursor is None
    first_page = "?" + urlencode({"post": post, "limit": comments.COMMENT_PAGE_SIZE})
    if legacy:
        page = await comments.legacy_comments(session, post)
        if page is not None:
            return page
        raise HTTPException(
            409,
            "This comment thread needs pagination. Reload the post, "
            "or request limit=50 and follow X-Next-Cursor or Link.",
            headers={
                "Link": f'<{first_page}>; rel="first"',
                "Cache-Control": "no-store",
            },
        )
    page, next_cursor = await comments.list_comments(
        session,
        post,
        limit or comments.COMMENT_PAGE_SIZE,
        cursor,
    )
    if next_cursor:
        response.headers["X-Next-Cursor"] = next_cursor
        next_page = "?" + urlencode(
            {
                "post": post,
                "limit": limit or comments.COMMENT_PAGE_SIZE,
                "cursor": next_cursor,
            }
        )
        response.headers["Link"] = f'<{next_page}>; rel="next"'
    return page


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
