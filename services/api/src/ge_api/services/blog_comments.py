"""Public comments on published blog posts: anyone may post, admins and devs delete."""

from __future__ import annotations

import hashlib
import math
import re
from datetime import datetime, timedelta
from urllib.parse import urlencode
from uuid import UUID

import jwt
import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.clock import database_now
from ge_api.db.tables import BlogCommentRate, BlogPostComment
from ge_api.services import signed_tokens
from ge_api.settings import ApiSettings

COMMENT_AUDIENCE = "ge-blog-comment-v2"
LEGACY_COMMENT_AUDIENCE = "ge-blog-comment"
WORKER_ISSUER = "ge-blog-worker"
COMMENT_REQUEST_BYTES = 64 * 1024
COMMENT_POST_LIMIT = 1000
COMMENT_PAGE_SIZE = 50
COMMENT_PAGE_MAX = 100
LEGACY_RESPONSE_BYTES = 2 * 1024 * 1024
COMMENT_PAGE_BYTES = 2 * 1024 * 1024
# Each window begins with its first accepted comment, using the database clock.
CLIENT_WINDOW_SECONDS, CLIENT_WINDOW_LIMIT = 600, 5
POST_WINDOW_SECONDS, POST_WINDOW_LIMIT = 3600, 30
RATE_CLEANUP_LIMIT = 100
POST_PATH = re.compile(
    r"/blog/(?:notes/)?(?!drafts/|notes/|topics/)"
    r"[^/_.%\\\x00-\x20\x7f][^/%\\\x00-\x20\x7f]*/"
)


def post_path(value: str) -> str:
    """The published post path, or 400 when it is not a post page's href."""
    # The Worker signs only posts it publishes, binding each comment to its post.
    if len(value) > 512 or not POST_PATH.fullmatch(value):
        raise HTTPException(400, "post must be a published /blog/ post path")
    return value


def signed_post(authorization: str, settings: ApiSettings) -> tuple[str, str]:
    """The signed post and client key, refusing absent or foreign claims."""
    key = signed_tokens.signing_key(
        settings.blog_draft_signing_secret,
        unset="blog comments are not configured",
        short="blog comments are not configured",
    )
    try:
        token = signed_tokens.bearer(authorization)
        try:
            claims = signed_tokens.verified(
                token,
                key,
                COMMENT_AUDIENCE,
                ["post", "iat", "exp"],
                issuer=WORKER_ISSUER,
            )
        except jwt.InvalidAudienceError:
            claims = signed_tokens.verified(
                token,
                key,
                LEGACY_COMMENT_AUDIENCE,
                ["post", "iat", "exp"],
                issuer=WORKER_ISSUER,
            )
        if claims["aud"] not in (COMMENT_AUDIENCE, LEGACY_COMMENT_AUDIENCE):
            raise jwt.InvalidAudienceError("a comment token has one exact audience")
    except jwt.PyJWTError as exc:
        raise HTTPException(401, "comments are posted from the post's page") from exc
    post = claims["post"]
    if not isinstance(post, str):
        raise HTTPException(401, "comments are posted from the post's page")
    if claims["aud"] == LEGACY_COMMENT_AUDIENCE:
        issued, expires = claims["iat"], claims["exp"]
        if (
            type(issued) is not int
            or type(expires) is not int
            or not 0 < expires - issued <= 60
        ):
            raise HTTPException(401, "invalid legacy comment signature lifetime")
        return post, "legacy"
    client = claims.get("client")
    if not isinstance(client, str) or not re.fullmatch(r"[0-9a-f]{64}", client):
        raise HTTPException(401, "comments are posted from the post's page")
    return post, client


class PublicCommentIn(BaseModel):
    """A visitor's bounded comment; blank names show as Anonymous."""

    post: str = Field(max_length=512)
    name: str | None = Field(default=None, max_length=80)
    body: str = Field(min_length=1, max_length=5000)

    @field_validator("name", "body", mode="before")
    @classmethod
    def _trim(cls, value: object, info: ValidationInfo) -> object:
        """Apply length limits to trimmed text while keeping non-text values invalid."""
        if isinstance(value, str):
            value = value.strip()
            return value or None if info.field_name == "name" else value
        return value


class PublicCommentOut(BaseModel):
    """One public comment as the post page shows it."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    post_path: str
    name: str | None
    body: str
    created_at: datetime


def _json_size(
    body: sa.SQLColumnExpression[str],
    name: sa.SQLColumnExpression[str | None],
    post: sa.SQLColumnExpression[str],
) -> sa.ColumnElement[int]:
    """Conservatively bound one comment's serialized UTF-8 bytes, including escaping."""
    size: sa.ColumnElement[int] = sa.literal(256)
    for column in (body, name, post):
        size = size + sa.func.coalesce(
            sa.func.octet_length(sa.cast(sa.func.to_jsonb(column), sa.Text)), 4
        )
    return size


async def legacy_comments(
    session: AsyncSession, post: str
) -> list[PublicCommentOut] | None:
    """Load a legacy array only when its count and JSON byte bounds fit one snapshot."""
    rows = (
        sa.select(BlogPostComment.body, BlogPostComment.name, BlogPostComment.post_path)
        .where(BlogPostComment.post_path == post_path(post))
        .limit(COMMENT_POST_LIMIT + 1)
        .subquery()
    )
    size = _json_size(rows.c.body, rows.c.name, rows.c.post_path)
    totals = (
        sa.select(
            sa.func.count().label("comments"),
            sa.func.coalesce(sa.func.sum(size), 0).label("bytes"),
        )
        .select_from(rows)
        .subquery()
    )
    fits = sa.and_(
        totals.c.comments <= COMMENT_POST_LIMIT,
        totals.c.bytes + 2 <= LEGACY_RESPONSE_BYTES,
    )
    result = list(
        await session.execute(
            sa.select(fits, BlogPostComment)
            .select_from(totals)
            .outerjoin(
                BlogPostComment, sa.and_(fits, BlogPostComment.post_path == post)
            )
            .order_by(BlogPostComment.created_at, BlogPostComment.id)
            .limit(COMMENT_POST_LIMIT + 1)
        )
    )
    if not result[0][0]:
        return None
    return [
        PublicCommentOut.model_validate(comment)
        for _, comment in result
        if comment is not None
    ]


async def list_comments(
    session: AsyncSession,
    post: str,
    limit: int = COMMENT_PAGE_SIZE,
    cursor: str | None = None,
) -> tuple[list[PublicCommentOut], str | None]:
    """One bounded oldest-first page; its cursor survives deleting the last row."""
    query = sa.select(BlogPostComment).where(
        BlogPostComment.post_path == post_path(post)
    )
    if cursor:
        try:
            stamp_text, identifier_text = cursor.split("|", 1)
            after = datetime.fromisoformat(stamp_text)
            if after.tzinfo is None:
                raise ValueError("cursor timestamp must include a timezone")
            after_id = UUID(identifier_text)
        except ValueError as exc:
            raise HTTPException(400, "invalid comment cursor") from exc
        query = query.where(
            sa.tuple_(BlogPostComment.created_at, BlogPostComment.id)
            > sa.tuple_(sa.literal(after), sa.literal(after_id))
        )
    metadata = list(
        await session.execute(
            query.with_only_columns(
                BlogPostComment.id,
                BlogPostComment.created_at,
                _json_size(
                    BlogPostComment.body,
                    BlogPostComment.name,
                    BlogPostComment.post_path,
                ),
            )
            .order_by(BlogPostComment.created_at, BlogPostComment.id)
            .limit(limit + 1)
        )
    )
    selected: list[tuple[UUID, datetime]] = []
    size = 2
    for identifier, stamp, comment_bytes in metadata[:limit]:
        if size + comment_bytes > COMMENT_PAGE_BYTES:
            if not selected:
                oversized_cursor = f"{stamp.isoformat()}|{identifier}"
                next_page = "?" + urlencode(
                    {"post": post, "limit": limit, "cursor": oversized_cursor}
                )
                raise HTTPException(
                    413,
                    f"Stored comment {identifier} exceeds the 2 MiB display limit. "
                    "It remains stored but cannot be displayed here. "
                    "Continue to later comments below.",
                    headers={
                        "X-Next-Cursor": oversized_cursor,
                        "Link": f'<{next_page}>; rel="next"',
                    },
                )
            break
        selected.append((identifier, stamp))
        size += comment_bytes
    if not selected:
        return [], None
    # Comments are immutable except for deletion, so these body sizes cannot grow.
    rows = await session.scalars(
        query.where(
            BlogPostComment.id.in_([identifier for identifier, _ in selected])
        ).order_by(BlogPostComment.created_at, BlogPostComment.id)
    )
    page = [PublicCommentOut.model_validate(row) for row in rows]
    identifier, stamp = selected[-1]
    next_cursor = (
        f"{stamp.isoformat()}|{identifier}" if len(metadata) > len(selected) else None
    )
    return page, next_cursor


def _rate_lock(key: str) -> int:
    """Map namespaced quota keys to stable signed PostgreSQL advisory lock IDs."""
    digest = hashlib.sha256(f"ge:blog-comments:{key}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def _prune_rates(session: AsyncSession, now: datetime) -> None:
    """Reclaim a bounded expired batch without waiting on writers or another sweep."""
    if not await session.scalar(
        sa.select(sa.func.pg_try_advisory_xact_lock(_rate_lock("cleanup")))
    ):
        return
    expired = (
        sa.select(BlogCommentRate.key)
        .where(BlogCommentRate.expires_at <= now)
        .order_by(BlogCommentRate.expires_at, BlogCommentRate.key)
        .limit(RATE_CLEANUP_LIMIT)
        .with_for_update(skip_locked=True)
    )
    await session.execute(
        sa.delete(BlogCommentRate).where(BlogCommentRate.key.in_(expired))
    )


async def _admit(session: AsyncSession, post: str, client: str) -> datetime:
    """Reserve durable quotas and a thread slot in the caller's transaction."""
    quotas = (
        (f"client:{client}", CLIENT_WINDOW_SECONDS, CLIENT_WINDOW_LIMIT),
        (f"post:{post}", POST_WINDOW_SECONDS, POST_WINDOW_LIMIT),
    )
    # Sorting lock IDs also orders the rare case where distinct quota keys collide.
    for lock in sorted({_rate_lock(key) for key, _, _ in quotas}):
        await session.execute(sa.select(sa.func.pg_advisory_xact_lock(lock)))
    now = await database_now(session)
    count = await session.scalar(
        sa.select(sa.func.count()).select_from(
            sa.select(BlogPostComment.id)
            .where(BlogPostComment.post_path == post)
            .limit(COMMENT_POST_LIMIT)
            .subquery()
        )
    )
    if count is not None and count >= COMMENT_POST_LIMIT:
        raise HTTPException(
            409,
            "This post has reached its comment limit. "
            "New comments are closed until the author removes some.",
        )
    buckets: dict[str, BlogCommentRate | None] = {}
    retry = 0
    for key, _, maximum in quotas:
        bucket = await session.scalar(
            sa.select(BlogCommentRate)
            .where(BlogCommentRate.key == key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        buckets[key] = bucket
        if (
            bucket is not None
            and bucket.expires_at > now
            and bucket.accepted >= maximum
        ):
            retry = max(retry, math.ceil((bucket.expires_at - now).total_seconds()))
    if retry:
        raise HTTPException(
            429,
            "Too many comments. Please try again later.",
            headers={"Retry-After": str(retry)},
        )
    for key, seconds, _ in quotas:
        bucket = buckets[key]
        if bucket is None:
            session.add(
                BlogCommentRate(
                    key=key, accepted=1, expires_at=now + timedelta(seconds=seconds)
                )
            )
        elif bucket.expires_at <= now:
            bucket.accepted = 1
            bucket.expires_at = now + timedelta(seconds=seconds)
        else:
            bucket.accepted += 1
    return now


async def add_comment(
    session: AsyncSession, body: PublicCommentIn, signed: tuple[str, str]
) -> PublicCommentOut:
    """Store a bounded comment after atomically reserving quotas across API replicas."""
    post, client = signed
    if post != body.post:
        raise HTTPException(403, "this comment was signed for another post")
    post = post_path(body.post)
    now = await _admit(session, post, client)
    comment = BlogPostComment(
        post_path=post, name=body.name, body=body.body, created_at=now
    )
    session.add(comment)
    await session.flush()
    await session.refresh(comment)
    # Own writes are locked before cleanup; its SKIP LOCKED sweep never waits back.
    await _prune_rates(session, now)
    return PublicCommentOut.model_validate(comment)


async def delete_comment(session: AsyncSession, comment_id: UUID) -> None:
    """Delete one public comment for good without refunding its rate quotas."""
    comment = await session.get(BlogPostComment, comment_id)
    if comment is None:
        raise HTTPException(404, "no such comment")
    await session.delete(comment)
    await session.flush()
