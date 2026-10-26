"""Public comments on published blog posts: anyone may post, admins and devs delete."""

from __future__ import annotations

import re
from datetime import datetime
from uuid import UUID

import jwt
import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import BlogPostComment
from ge_api.services import signed_tokens
from ge_api.settings import ApiSettings

#: The public-site Worker signs each comment it passes on for this audience.
COMMENT_AUDIENCE = "ge-blog-comment"
WORKER_ISSUER = "ge-blog-worker"
#: Published post hrefs as `toPost` (landing/src/lib/posts.ts) builds them: no dot
#: segment, escape, backslash or control character, so a post has one spelling.
POST_PATH = re.compile(
    r"/blog/(?:notes/)?(?!drafts/|notes/|topics/)"
    r"[^/_.%\\\x00-\x20\x7f][^/%\\\x00-\x20\x7f]*/"
)


def post_path(value: str) -> str:
    """The published post path, or 400 when it is not a post page's href."""
    # Review finding (planted comments): only the Worker knows which posts are built and
    # published, so it signs each comment for its post (signed_post); this pattern keeps
    # the key well formed (test_a_comment_without_the_sites_signature_is_refused).
    if not POST_PATH.fullmatch(value):
        raise HTTPException(400, "post must be a published /blog/ post path")
    return value


def signed_post(authorization: str, settings: ApiSettings) -> str:
    """The post the public-site Worker signed this comment for; 401 without its token.

    503 when the draft secret, which the Worker signs with, is unset or short."""
    key = signed_tokens.signing_key(
        settings.blog_draft_signing_secret,
        unset="blog comments are not configured",
        short="blog comments are not configured",
    )
    scheme, _, token = authorization.partition(" ")
    try:
        if scheme.lower() != "bearer":
            raise jwt.InvalidTokenError("no bearer")
        claims = jwt.decode(
            token.strip(),
            key,
            algorithms=["HS256"],
            audience=COMMENT_AUDIENCE,
            issuer=WORKER_ISSUER,
            options={"require": ["post", "iat", "exp"]},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(401, "comments are posted from the post's page") from exc
    post = claims["post"]
    if not isinstance(post, str):
        raise HTTPException(401, "comments are posted from the post's page")
    return post


class PublicCommentIn(BaseModel):
    """A visitor's comment; the name is optional and shows as Anonymous when blank."""

    # Review finding (no length cap, no paging): by design. The principal adds no cap
    # without a measured reason and Q7 was taken as no rate or length limit; abuse is
    # handled by delete.
    post: str
    name: str | None = None
    body: str

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        """A trimmed name, or None when blank."""
        return (value or "").strip() or None

    @field_validator("body")
    @classmethod
    def _body(cls, value: str) -> str:
        """The trimmed comment, refusing an empty one."""
        value = value.strip()
        if not value:
            raise ValueError("add a comment")
        return value


class PublicCommentOut(BaseModel):
    """One public comment as the post page shows it."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    post_path: str
    name: str | None
    body: str
    created_at: datetime


async def list_comments(session: AsyncSession, post: str) -> list[PublicCommentOut]:
    """A post's public comments, oldest first."""
    rows = await session.scalars(
        sa.select(BlogPostComment)
        .where(BlogPostComment.post_path == post_path(post))
        .order_by(BlogPostComment.created_at, BlogPostComment.id)
    )
    return [PublicCommentOut.model_validate(row) for row in rows]


async def add_comment(
    session: AsyncSession, body: PublicCommentIn, signed: str
) -> PublicCommentOut:
    """Store a visitor's comment on the published post the Worker `signed` it for."""
    if signed != body.post:
        raise HTTPException(403, "this comment was signed for another post")
    comment = BlogPostComment(
        post_path=post_path(body.post), name=body.name, body=body.body
    )
    session.add(comment)
    await session.flush()
    await session.refresh(comment)
    return PublicCommentOut.model_validate(comment)


async def delete_comment(session: AsyncSession, comment_id: UUID) -> None:
    """Delete one public comment for good; 404 when it is not there."""
    comment = await session.get(BlogPostComment, comment_id)
    if comment is None:
        raise HTTPException(404, "no such comment")
    await session.delete(comment)
    await session.flush()
