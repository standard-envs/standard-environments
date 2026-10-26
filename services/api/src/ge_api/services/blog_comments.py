"""Public comments on published blog posts: anyone may post, admins and devs delete."""

from __future__ import annotations

import re
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import BlogPostComment

#: Published post hrefs as `toPost` (landing/src/lib/posts.ts) builds them.
POST_PATH = re.compile(r"^/blog/(?:notes/)?(?!drafts/|notes/|topics/)[^/_][^/]*/$")


def post_path(value: str) -> str:
    """The published post path, or 400 when it is not a post page's href."""
    if not POST_PATH.match(value):
        raise HTTPException(400, "post must be a published /blog/ post path")
    return value


class PublicCommentIn(BaseModel):
    """A visitor's comment; the name is optional and shows as Anonymous when blank."""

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


async def add_comment(session: AsyncSession, body: PublicCommentIn) -> PublicCommentOut:
    """Store a visitor's comment on a published post."""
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
