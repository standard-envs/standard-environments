"""Blog draft review rounds: reviewers, links, pinned text, comments, export."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from uuid import UUID

import jwt
import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    BlogDraftFile,
    BlogDraftVersion,
    BlogReviewComment,
    BlogReviewer,
    BlogReviewRound,
    BlogReviewRoundBlock,
    BlogReviewRoundMember,
)
from ge_api.services import signed_tokens
from ge_api.services.blog_drafts import TOKEN_AUDIENCE as DRAFT_AUDIENCE
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal

REVIEW_AUDIENCE = "ge-blog-review"
#: Draft hrefs as `toPost` (landing/src/lib/posts.ts) builds them; `_` names are routes.
DRAFT_PATH = re.compile(r"^/blog/drafts/(?:notes/)?[^/_][^/]*/$")
EMAIL_SHAPE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
#: A build commit as Post.astro writes `ge-build-commit` (git rev-parse HEAD).
COMMIT_HEX = re.compile(r"^[0-9a-f]{7,40}$")
#: A build's `/_astro/` file name as Vite writes it, one path segment.
FILE_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")


def draft_path(value: str) -> str:
    """The draft path, or 400 when it is not a draft page's href."""
    if not DRAFT_PATH.match(value):
        raise HTTPException(400, "post_path must be a /blog/drafts/ page path")
    return value


def review_key(settings: ApiSettings) -> str:
    """The draft secret, which also signs review links; 503 when unset or short."""
    unconfigured = "blog reviews are not configured"
    return signed_tokens.signing_key(
        settings.blog_draft_signing_secret, unset=unconfigured, short=unconfigured
    )


def link_token(reviewer: BlogReviewer, key: str) -> str:
    """A fresh link token for the reviewer; every one minted for them works alike."""
    # Review finding (revived links): no expiry or version by design (Q5); reviewer_for
    # checks revoked_at and the post on every reviewer call, so a revoke stops the link
    # at once (test_a_revoked_link_is_refused_on_every_reviewer_call).
    return signed_tokens.mint_without_expiry(
        str(reviewer.id), REVIEW_AUDIENCE, key, {"post": reviewer.post_path}
    )


def presents_draft_token(token: str) -> bool:
    """Whether the bearer claims the draft audience; it is fully verified afterwards."""
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return False
    return claims.get("aud") == DRAFT_AUDIENCE


def _verified(token: str, key: str, audience: str, required: list[str]) -> dict:
    """The claims of a token this API signed for `audience`, or 401."""
    try:
        return signed_tokens.verified(token, key, audience, required)
    except jwt.PyJWTError as exc:
        raise HTTPException(401, "invalid blog review credential") from exc


def draft_subject(token: str, settings: ApiSettings) -> str:
    """The user id of a valid, unexpired draft token, or 401."""
    claims = _verified(
        token, review_key(settings), DRAFT_AUDIENCE, ["sub", "exp", "iat", "jti"]
    )
    subject = claims["sub"]
    if not isinstance(subject, str) or not subject:
        raise HTTPException(401, "invalid blog review credential")
    return subject


async def reviewer_for(
    session: AsyncSession, token: str, settings: ApiSettings
) -> BlogReviewer:
    """The active reviewer a link token names; 401 when revoked, deleted or forged."""
    claims = _verified(
        token, review_key(settings), REVIEW_AUDIENCE, ["sub", "post", "iat", "jti"]
    )
    try:
        reviewer_id = UUID(str(claims["sub"]))
    except ValueError as exc:
        raise HTTPException(401, "invalid blog review credential") from exc
    reviewer = await session.get(BlogReviewer, reviewer_id)
    if reviewer is None or reviewer.revoked_at is not None:
        raise HTTPException(401, "this review link has been turned off")
    if reviewer.post_path != claims["post"]:
        raise HTTPException(401, "invalid blog review credential")
    return reviewer


class BlockIn(BaseModel):
    """One commentable block as the draft page renders it."""

    id: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    text: str


class ReviewerIn(BaseModel):
    """A reviewer added by address; the address is stored lower-cased."""

    email: str
    name: str | None = None

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        """Trim and lower-case the address, refusing one with no name, @ or domain."""
        value = value.strip().lower()
        if not EMAIL_SHAPE.match(value):
            raise ValueError("needs a name, an @ and a domain")
        return value

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        """A trimmed name, or None when blank."""
        return (value or "").strip() or None


class MemberIn(ReviewerIn):
    """A reviewer added to the open round, with the version the Worker kept for them."""

    version_id: UUID | None = None


class FileNamesIn(BaseModel):
    """A build's `/_astro/` file names, to learn which are not stored yet."""

    names: list[str]

    @field_validator("names")
    @classmethod
    def _names(cls, value: list[str]) -> list[str]:
        """Each name one path segment, as Vite writes it."""
        if not all(FILE_NAME.match(name) for name in value):
            raise ValueError("each name must be one /_astro/ file name")
        return value


class MissingFilesOut(BaseModel):
    """The names no stored file has yet."""

    missing: list[str]


class VersionOut(BaseModel):
    """A shared build of a draft: its number on the post and its commit."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    number: int
    build_commit: str
    created_at: datetime


class ResolveIn(BaseModel):
    """An author's resolution of a comment, with an optional note."""

    resolution: str | None = None

    @field_validator("resolution")
    @classmethod
    def _resolution(cls, value: str | None) -> str | None:
        """A trimmed note, or None when blank."""
        return (value or "").strip() or None


class RoundIn(BaseModel):
    """A new round: the page's pinned text and who joins it."""

    post_path: str
    post_title: str = Field(min_length=1)
    source_sha256: str = Field(pattern=SHA256_HEX.pattern)
    build_commit: str = Field(min_length=1)
    blocks: list[BlockIn] = Field(min_length=1)
    reviewer_ids: list[UUID] = Field(default_factory=list)
    add: list[ReviewerIn] = Field(default_factory=list)
    #: The version the Worker kept for this share; every member reads it.
    version_id: UUID | None = None


class CommentIn(BaseModel):
    """A reviewer's comment on one block, with the text and source hash they saw."""

    block_id: str = Field(min_length=1)
    block_kind: str = Field(min_length=1)
    block_order: int = Field(ge=0)
    block_text: str
    source_sha256: str = Field(pattern=SHA256_HEX.pattern)
    body: str

    @field_validator("body")
    @classmethod
    def _body(cls, value: str) -> str:
        """The trimmed comment, refusing an empty one."""
        value = value.strip()
        if not value:
            raise ValueError("add a comment")
        return value


class ReviewCommentOut(BaseModel):
    """One stored comment, as every author and export view reads it."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    round_id: UUID
    reviewer_id: UUID
    block_id: str
    block_kind: str
    block_order: int
    block_text: str
    source_sha256: str
    body: str
    created_at: datetime
    resolved_at: datetime | None
    resolution: str | None


class OwnCommentOut(ReviewCommentOut):
    """A reviewer's own comment, labelled with its round's number."""

    round_number: int


class RoundOut(BaseModel):
    """One round with its pin, its members and how many comments it holds."""

    id: UUID
    number: int
    post_title: str
    source_sha256: str
    build_commit: str
    created_by: str
    created_at: datetime
    closed_at: datetime | None
    reviewer_ids: list[UUID]
    comment_count: int


class ReviewerOut(BaseModel):
    """A reviewer with the rounds they joined and, while active, a link token."""

    id: UUID
    email: str
    name: str | None
    created_at: datetime
    revoked_at: datetime | None
    rounds: list[int]
    comment_count: int
    token: str | None
    #: The version number they read, from their latest round; None reads the live draft.
    version: int | None


class PostReviewOut(BaseModel):
    """Everything the author view of one draft shows."""

    post_path: str
    rounds: list[RoundOut]
    reviewers: list[ReviewerOut]
    comments: list[ReviewCommentOut]


class BlockOut(BaseModel):
    """One block of a round's pinned text."""

    model_config = ConfigDict(from_attributes=True)

    position: int
    block_id: str
    block_kind: str
    text: str


class RoundDetailOut(BaseModel):
    """One round by id: its pin, pinned text, reviewers and comments."""

    post_path: str
    round: RoundOut
    blocks: list[BlockOut]
    reviewers: list[ReviewerOut]
    comments: list[ReviewCommentOut]


class ReviewedPostOut(BaseModel):
    """A post that has review rounds, for the drafts list's reviews index."""

    post_path: str
    post_title: str
    rounds: int
    comments: int
    last_round_at: datetime


class ReviewerSessionOut(BaseModel):
    """What a reviewer's page needs: who they are and whether they may comment."""

    reviewer_id: UUID
    email: str
    name: str | None
    post_path: str
    open_round: int | None
    can_comment: bool
    #: The version number this reviewer reads, from their latest round; None is live.
    version: int | None


async def _rounds(
    session: AsyncSession, where: sa.ColumnElement[bool]
) -> list[RoundOut]:
    """Rounds matching `where`, oldest first, with member ids and comment counts."""
    rows = (
        await session.scalars(
            sa.select(BlogReviewRound).where(where).order_by(BlogReviewRound.number)
        )
    ).all()
    ids = [row.id for row in rows]
    members: dict[UUID, list[UUID]] = {i: [] for i in ids}
    for round_id, reviewer_id in await session.execute(
        sa.select(BlogReviewRoundMember.round_id, BlogReviewRoundMember.reviewer_id)
        .where(BlogReviewRoundMember.round_id.in_(ids))
        .order_by(BlogReviewRoundMember.added_at)
    ):
        members[round_id].append(reviewer_id)
    counts: dict[UUID, int] = {
        key: n
        for key, n in await session.execute(
            sa.select(BlogReviewComment.round_id, sa.func.count())
            .where(BlogReviewComment.round_id.in_(ids))
            .group_by(BlogReviewComment.round_id)
        )
    }
    return [
        RoundOut(
            id=row.id,
            number=row.number,
            post_title=row.post_title,
            source_sha256=row.source_sha256,
            build_commit=row.build_commit,
            created_by=row.created_by,
            created_at=row.created_at,
            closed_at=row.closed_at,
            reviewer_ids=members[row.id],
            comment_count=counts.get(row.id, 0),
        )
        for row in rows
    ]


async def _reviewers(
    session: AsyncSession, where: sa.ColumnElement[bool], key: str
) -> list[ReviewerOut]:
    """Reviewers matching `where`, oldest first, with their rounds and counts."""
    rows = (
        await session.scalars(
            sa.select(BlogReviewer).where(where).order_by(BlogReviewer.created_at)
        )
    ).all()
    ids = [row.id for row in rows]
    rounds: dict[UUID, list[int]] = {i: [] for i in ids}
    for reviewer_id, number in await session.execute(
        sa.select(BlogReviewRoundMember.reviewer_id, BlogReviewRound.number)
        .join(BlogReviewRound, BlogReviewRound.id == BlogReviewRoundMember.round_id)
        .where(BlogReviewRoundMember.reviewer_id.in_(ids))
        .order_by(BlogReviewRound.number)
    ):
        rounds[reviewer_id].append(number)
    versions = {
        reviewer_id: number
        for reviewer_id, number in await session.execute(
            sa.select(BlogReviewRoundMember.reviewer_id, BlogDraftVersion.number)
            .join(BlogReviewRound, BlogReviewRound.id == BlogReviewRoundMember.round_id)
            .outerjoin(
                BlogDraftVersion,
                BlogDraftVersion.id == BlogReviewRoundMember.version_id,
            )
            .where(BlogReviewRoundMember.reviewer_id.in_(ids))
            .order_by(BlogReviewRound.number)
        )
    }
    counts: dict[UUID, int] = {
        key: n
        for key, n in await session.execute(
            sa.select(BlogReviewComment.reviewer_id, sa.func.count())
            .where(BlogReviewComment.reviewer_id.in_(ids))
            .group_by(BlogReviewComment.reviewer_id)
        )
    }
    return [
        ReviewerOut(
            id=row.id,
            email=row.email,
            name=row.name,
            created_at=row.created_at,
            revoked_at=row.revoked_at,
            rounds=rounds[row.id],
            comment_count=counts.get(row.id, 0),
            token=None if row.revoked_at else link_token(row, key),
            version=versions.get(row.id),
        )
        for row in rows
    ]


async def _comments(
    session: AsyncSession, where: sa.ColumnElement[bool]
) -> list[ReviewCommentOut]:
    """Comments matching `where`, in page order then time."""
    rows = await session.scalars(
        sa.select(BlogReviewComment)
        .where(where)
        .order_by(BlogReviewComment.block_order, BlogReviewComment.created_at)
    )
    return [ReviewCommentOut.model_validate(row) for row in rows]


async def post_review(
    session: AsyncSession, post_path: str, settings: ApiSettings
) -> PostReviewOut:
    """The author view of one draft: every round, reviewer and comment."""
    path = draft_path(post_path)
    key = review_key(settings)
    round_ids = sa.select(BlogReviewRound.id).where(BlogReviewRound.post_path == path)
    return PostReviewOut(
        post_path=path,
        rounds=await _rounds(session, BlogReviewRound.post_path == path),
        reviewers=await _reviewers(session, BlogReviewer.post_path == path, key),
        comments=await _comments(session, BlogReviewComment.round_id.in_(round_ids)),
    )


async def reviewed_posts(session: AsyncSession) -> list[ReviewedPostOut]:
    """Every post with review rounds, most recently sent first."""
    latest = (
        sa.select(
            BlogReviewRound.post_path,
            sa.func.count(BlogReviewRound.id).label("rounds"),
            sa.func.max(BlogReviewRound.number).label("last"),
            sa.func.max(BlogReviewRound.created_at).label("last_round_at"),
        )
        .group_by(BlogReviewRound.post_path)
        .subquery()
    )
    comments = (
        sa.select(
            BlogReviewRound.post_path, sa.func.count(BlogReviewComment.id).label("n")
        )
        .join(BlogReviewComment, BlogReviewComment.round_id == BlogReviewRound.id)
        .group_by(BlogReviewRound.post_path)
        .subquery()
    )
    rows = await session.execute(
        sa.select(
            latest.c.post_path,
            BlogReviewRound.post_title,
            latest.c.rounds,
            sa.func.coalesce(comments.c.n, 0),
            latest.c.last_round_at,
        )
        .join(
            BlogReviewRound,
            (BlogReviewRound.post_path == latest.c.post_path)
            & (BlogReviewRound.number == latest.c.last),
        )
        .outerjoin(comments, comments.c.post_path == latest.c.post_path)
        .order_by(latest.c.last_round_at.desc())
    )
    return [
        ReviewedPostOut(
            post_path=path, post_title=title, rounds=n, comments=c, last_round_at=at
        )
        for path, title, n, c, at in rows
    ]


async def _upsert_reviewer(
    session: AsyncSession, principal: Principal, post_path: str, person: ReviewerIn
) -> BlogReviewer:
    """The post's reviewer for this address, created or turned back on."""
    reviewer = await session.scalar(
        sa.select(BlogReviewer).where(
            BlogReviewer.post_path == post_path, BlogReviewer.email == person.email
        )
    )
    if reviewer is None:
        reviewer = BlogReviewer(
            post_path=post_path,
            email=person.email,
            name=person.name,
            created_by=principal.user_id,
        )
        session.add(reviewer)
        try:
            await session.flush()
        except IntegrityError as exc:
            raise HTTPException(
                409, "this address was just added by another request; reload"
            ) from exc
        return reviewer
    reviewer.revoked_at = None
    if person.name:
        reviewer.name = person.name
    return reviewer


async def _open_round(session: AsyncSession, post_path: str) -> BlogReviewRound | None:
    """The post's open round, locked for the caller's transaction."""
    return await session.scalar(
        sa.select(BlogReviewRound)
        .where(
            BlogReviewRound.post_path == post_path, BlogReviewRound.closed_at.is_(None)
        )
        .with_for_update()
    )


async def start_round(
    session: AsyncSession, principal: Principal, body: RoundIn, settings: ApiSettings
) -> PostReviewOut:
    """Close the open round, pin a new one to the posted text, and add its reviewers."""
    path = draft_path(body.post_path)
    review_key(settings)
    previous = await _open_round(session, path)
    last = await session.scalar(
        sa.select(sa.func.max(BlogReviewRound.number)).where(
            BlogReviewRound.post_path == path
        )
    )
    if previous is not None:
        previous.closed_at = datetime.now(UTC)
        await session.flush()
    chosen = (
        await session.scalars(
            sa.select(BlogReviewer).where(BlogReviewer.id.in_(body.reviewer_ids))
        )
    ).all()
    if len(chosen) != len(set(body.reviewer_ids)) or any(
        r.post_path != path or r.revoked_at for r in chosen
    ):
        raise HTTPException(400, "reviewer_ids must be active reviewers of this post")
    added = [await _upsert_reviewer(session, principal, path, p) for p in body.add]
    members = {r.id: r for r in [*chosen, *added]}
    if not members:
        raise HTTPException(400, "a round needs at least one reviewer")
    await _version_of(session, path, body.version_id)
    review_round = BlogReviewRound(
        post_path=path,
        post_title=body.post_title,
        number=(last or 0) + 1,
        source_sha256=body.source_sha256,
        build_commit=body.build_commit,
        created_by=principal.user_id,
    )
    session.add(review_round)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(
            409, "another round started at the same time; reload"
        ) from exc
    session.add_all(
        BlogReviewRoundBlock(
            round_id=review_round.id,
            position=position,
            block_id=block.id,
            block_kind=block.kind,
            text=block.text,
        )
        for position, block in enumerate(body.blocks)
    )
    session.add_all(
        BlogReviewRoundMember(
            round_id=review_round.id,
            reviewer_id=rid,
            added_by=principal.user_id,
            version_id=body.version_id,
        )
        for rid in members
    )
    await session.flush()
    return await post_review(session, path, settings)


async def add_member(
    session: AsyncSession,
    principal: Principal,
    round_id: UUID,
    person: MemberIn,
    settings: ApiSettings,
) -> PostReviewOut:
    """Add a reviewer by address to an open round, pinned to the version kept for them;
    someone already in the round keeps their pin. 409 when the round has closed."""
    review_key(settings)
    review_round = await session.get(BlogReviewRound, round_id, with_for_update=True)
    if review_round is None:
        raise HTTPException(404, "no such review round")
    if review_round.closed_at is not None:
        raise HTTPException(409, "this round has closed; start a new one")
    await _version_of(session, review_round.post_path, person.version_id)
    reviewer = await _upsert_reviewer(
        session, principal, review_round.post_path, person
    )
    if await session.get(BlogReviewRoundMember, (round_id, reviewer.id)) is None:
        session.add(
            BlogReviewRoundMember(
                round_id=round_id,
                reviewer_id=reviewer.id,
                added_by=principal.user_id,
                version_id=person.version_id,
            )
        )
    await session.flush()
    return await post_review(session, review_round.post_path, settings)


async def _version_of(
    session: AsyncSession, post_path: str, version_id: UUID | None
) -> BlogDraftVersion | None:
    """The version, or None for none; 400 when it is not one of this post's."""
    if version_id is None:
        return None
    version = await session.get(BlogDraftVersion, version_id)
    if version is None or version.post_path != post_path:
        raise HTTPException(400, "version_id must be a version of this post")
    return version


async def find_version(
    session: AsyncSession, post_path: str, build_commit: str
) -> VersionOut:
    """The post's version built from `build_commit`, or 404."""
    version = await session.scalar(
        sa.select(BlogDraftVersion).where(
            BlogDraftVersion.post_path == draft_path(post_path),
            BlogDraftVersion.build_commit == build_commit,
        )
    )
    if version is None:
        raise HTTPException(404, "no version of this post from that build")
    return VersionOut.model_validate(version)


async def missing_files(session: AsyncSession, body: FileNamesIn) -> MissingFilesOut:
    """The listed names with no stored file, in the order given."""
    stored = set(
        (
            await session.scalars(
                sa.select(BlogDraftFile.name).where(BlogDraftFile.name.in_(body.names))
            )
        ).all()
    )
    return MissingFilesOut(missing=[n for n in body.names if n not in stored])


async def store_file(
    session: AsyncSession, name: str, content_type: str, body: bytes
) -> None:
    """Keep a build file under its hashed name; one already stored is left as it is."""
    # Review finding (unbounded uploads): no cap without a measured reason; the web
    # bridge already limits each body to 1 MiB (API_KEY_BODY_BYTES), only authors
    # write, and a hashed name names one content, so the first copy stays.
    if not FILE_NAME.match(name):
        raise HTTPException(400, "name must be one /_astro/ file name")
    await session.execute(
        pg_insert(BlogDraftFile)
        .values(name=name, content_type=content_type, body=body)
        .on_conflict_do_nothing(index_elements=["name"])
    )


async def store_version(
    session: AsyncSession,
    principal: Principal,
    post_path: str,
    build_commit: str,
    page_html: str,
) -> VersionOut:
    """The post's version for this build, numbered next on the post when new."""
    path = draft_path(post_path)
    if not COMMIT_HEX.match(build_commit):
        raise HTTPException(400, "build_commit must be a git commit")
    existing = await session.scalar(
        sa.select(BlogDraftVersion).where(
            BlogDraftVersion.post_path == path,
            BlogDraftVersion.build_commit == build_commit,
        )
    )
    if existing is not None:
        return VersionOut.model_validate(existing)
    last = await session.scalar(
        sa.select(sa.func.max(BlogDraftVersion.number)).where(
            BlogDraftVersion.post_path == path
        )
    )
    version = BlogDraftVersion(
        post_path=path,
        number=(last or 0) + 1,
        build_commit=build_commit,
        page_html=page_html,
        created_by=principal.user_id,
    )
    session.add(version)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(409, "shared twice at once; try again") from exc
    return VersionOut.model_validate(version)


async def _pinned_version(
    session: AsyncSession, reviewer: BlogReviewer
) -> BlogDraftVersion | None:
    """The version of the latest round the reviewer joined, or None to read live."""
    latest = await session.scalar(
        sa.select(BlogReviewRoundMember.version_id)
        .join(BlogReviewRound, BlogReviewRound.id == BlogReviewRoundMember.round_id)
        .where(BlogReviewRoundMember.reviewer_id == reviewer.id)
        .order_by(BlogReviewRound.number.desc())
        .limit(1)
    )
    return None if latest is None else await session.get(BlogDraftVersion, latest)


async def reviewer_page(session: AsyncSession, reviewer: BlogReviewer) -> str:
    """The page of the version this reviewer reads; 404 when they read it live."""
    # Review finding (read after publish): as with comments, the API is not told a post
    # was published, so a raw link still reads the draft it was invited to review.
    version = await _pinned_version(session, reviewer)
    if version is None:
        raise HTTPException(404, "this link reads the live draft")
    return version.page_html


async def draft_file(session: AsyncSession, name: str) -> BlogDraftFile:
    """A stored build file by name, or 404."""
    # Review finding (files not scoped to a draft): the live site serves every /_astro/
    # file to anyone by name; a kept copy also needs an active review link.
    stored = await session.get(BlogDraftFile, name)
    if stored is None:
        raise HTTPException(404, "no such file")
    return stored


async def _reviewer(session: AsyncSession, reviewer_id: UUID) -> BlogReviewer:
    """The reviewer row, or 404."""
    reviewer = await session.get(BlogReviewer, reviewer_id)
    if reviewer is None:
        raise HTTPException(404, "no such reviewer")
    return reviewer


async def revoke(
    session: AsyncSession, reviewer_id: UUID, settings: ApiSettings
) -> PostReviewOut:
    """Turn the reviewer's link off; their comments stay."""
    reviewer = await _reviewer(session, reviewer_id)
    reviewer.revoked_at = reviewer.revoked_at or datetime.now(UTC)
    await session.flush()
    return await post_review(session, reviewer.post_path, settings)


async def delete_reviewer(
    session: AsyncSession, reviewer_id: UUID, settings: ApiSettings
) -> PostReviewOut:
    """Delete the reviewer with their comments and memberships in every round."""
    reviewer = await _reviewer(session, reviewer_id)
    path = reviewer.post_path
    await session.delete(reviewer)
    await session.flush()
    return await post_review(session, path, settings)


async def _post_comment(session: AsyncSession, comment_id: UUID) -> BlogReviewComment:
    """The comment row, or 404."""
    comment = await session.get(BlogReviewComment, comment_id)
    if comment is None:
        raise HTTPException(404, "no such comment")
    return comment


async def resolve_comment(
    session: AsyncSession,
    principal: Principal,
    comment_id: UUID,
    body: ResolveIn,
    settings: ApiSettings,
) -> PostReviewOut:
    """Mark a comment resolved with the author's note; resolving again replaces it."""
    comment = await _post_comment(session, comment_id)
    comment.resolved_at = datetime.now(UTC)
    comment.resolved_by = principal.user_id
    comment.resolution = body.resolution
    await session.flush()
    review_round = await session.get(BlogReviewRound, comment.round_id)
    assert review_round is not None
    return await post_review(session, review_round.post_path, settings)


async def reopen_comment(
    session: AsyncSession, comment_id: UUID, settings: ApiSettings
) -> PostReviewOut:
    """Clear a comment's resolution so it reads as open again."""
    comment = await _post_comment(session, comment_id)
    comment.resolved_at = comment.resolved_by = comment.resolution = None
    await session.flush()
    review_round = await session.get(BlogReviewRound, comment.round_id)
    assert review_round is not None
    return await post_review(session, review_round.post_path, settings)


async def round_detail(
    session: AsyncSession, round_id: UUID, settings: ApiSettings
) -> RoundDetailOut:
    """One round by id: its pin, pinned text, members and comments."""
    review_round = await session.get(BlogReviewRound, round_id)
    if review_round is None:
        raise HTTPException(404, "no such review round")
    member_ids = sa.select(BlogReviewRoundMember.reviewer_id).where(
        BlogReviewRoundMember.round_id == round_id
    )
    blocks = await session.scalars(
        sa.select(BlogReviewRoundBlock)
        .where(BlogReviewRoundBlock.round_id == round_id)
        .order_by(BlogReviewRoundBlock.position)
    )
    [summary] = await _rounds(session, BlogReviewRound.id == round_id)
    return RoundDetailOut(
        post_path=review_round.post_path,
        round=summary,
        blocks=[BlockOut.model_validate(b) for b in blocks],
        reviewers=await _reviewers(
            session, BlogReviewer.id.in_(member_ids), review_key(settings)
        ),
        comments=await _comments(session, BlogReviewComment.round_id == round_id),
    )


EXPORT_COLUMNS = (
    "round_id",
    "round_number",
    "post_path",
    "reviewer_id",
    "reviewer_email",
    "reviewer_name",
    "block_id",
    "block_kind",
    "block_order",
    "block_text",
    "body",
    "comment_source_sha256",
    "round_source_sha256",
    "on_round_text",
    "created_at",
    "resolved_at",
    "resolution",
)


async def export_rows(
    session: AsyncSession,
    post_path: str | None,
    round_id: UUID | None,
    reviewer_id: UUID | None,
) -> list[dict[str, object]]:
    """One row per comment matching every filter given, in round then page order."""
    query = (
        sa.select(BlogReviewComment, BlogReviewRound, BlogReviewer)
        .join(BlogReviewRound, BlogReviewRound.id == BlogReviewComment.round_id)
        .join(BlogReviewer, BlogReviewer.id == BlogReviewComment.reviewer_id)
        .order_by(
            BlogReviewRound.post_path,
            BlogReviewRound.number,
            BlogReviewComment.block_order,
            BlogReviewComment.created_at,
        )
    )
    if post_path is not None:
        query = query.where(BlogReviewRound.post_path == draft_path(post_path))
    if round_id is not None:
        query = query.where(BlogReviewComment.round_id == round_id)
    if reviewer_id is not None:
        query = query.where(BlogReviewComment.reviewer_id == reviewer_id)
    return [
        {
            "round_id": str(r.id),
            "round_number": r.number,
            "post_path": r.post_path,
            "reviewer_id": str(p.id),
            "reviewer_email": p.email,
            "reviewer_name": p.name or "",
            "block_id": c.block_id,
            "block_kind": c.block_kind,
            "block_order": c.block_order,
            "block_text": c.block_text,
            "body": c.body,
            "comment_source_sha256": c.source_sha256,
            "round_source_sha256": r.source_sha256,
            "on_round_text": c.source_sha256 == r.source_sha256,
            "created_at": c.created_at.isoformat(),
            "resolved_at": c.resolved_at.isoformat() if c.resolved_at else "",
            "resolution": c.resolution or "",
        }
        for c, r, p in await session.execute(query)
    ]


#: Leading characters a spreadsheet reads as the start of a formula.
FORMULA_LEADS = ("=", "+", "-", "@", "\t", "\r", "\n")


def _cell(value: object) -> object:
    """A text cell a spreadsheet would run as a formula, quoted so it reads as text."""
    return (
        f"'{value}"
        if isinstance(value, str) and value.startswith(FORMULA_LEADS)
        else value
    )


def csv_lines(rows: Sequence[dict[str, object]]) -> Iterator[str]:
    """The export as CSV, one line at a time, header first, formulas defused."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=EXPORT_COLUMNS)
    writer.writeheader()
    for row in rows:
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate()
        writer.writerow({key: _cell(value) for key, value in row.items()})
    yield buffer.getvalue()


async def reviewer_session(
    session: AsyncSession, reviewer: BlogReviewer
) -> ReviewerSessionOut:
    """The reviewer's identity and whether they belong to the post's open round."""
    open_round = await session.scalar(
        sa.select(BlogReviewRound).where(
            BlogReviewRound.post_path == reviewer.post_path,
            BlogReviewRound.closed_at.is_(None),
        )
    )
    member = open_round is not None and (
        await session.get(BlogReviewRoundMember, (open_round.id, reviewer.id))
        is not None
    )
    pin = await _pinned_version(session, reviewer)
    return ReviewerSessionOut(
        reviewer_id=reviewer.id,
        email=reviewer.email,
        name=reviewer.name,
        post_path=reviewer.post_path,
        open_round=open_round.number if open_round is not None else None,
        can_comment=member,
        version=pin.number if pin is not None else None,
    )


async def own_comments(
    session: AsyncSession, reviewer: BlogReviewer
) -> list[OwnCommentOut]:
    """The reviewer's own comments from every round of their post."""
    rows = await session.execute(
        sa.select(BlogReviewComment, BlogReviewRound.number)
        .join(BlogReviewRound, BlogReviewRound.id == BlogReviewComment.round_id)
        .where(BlogReviewComment.reviewer_id == reviewer.id)
        .order_by(
            BlogReviewRound.number,
            BlogReviewComment.block_order,
            BlogReviewComment.created_at,
        )
    )
    return [
        OwnCommentOut(
            **ReviewCommentOut.model_validate(c).model_dump(), round_number=number
        )
        for c, number in rows
    ]


async def add_comment(
    session: AsyncSession, reviewer: BlogReviewer, body: CommentIn
) -> OwnCommentOut:
    """Store a comment in the open round; 403 for a reviewer outside it."""
    # Review finding (open round read without a lock): by design. A comment racing a new
    # round lands in the round its reviewer read and belonged to, where it belongs;
    # refusing it would lose their words, as Q3 keeps later-version comments too.
    open_round = await session.scalar(
        sa.select(BlogReviewRound).where(
            BlogReviewRound.post_path == reviewer.post_path,
            BlogReviewRound.closed_at.is_(None),
        )
    )
    if open_round is None:
        raise HTTPException(409, "this review has no open round")
    if await session.get(BlogReviewRoundMember, (open_round.id, reviewer.id)) is None:
        raise HTTPException(403, "this review round has closed for you")
    comment = BlogReviewComment(
        round_id=open_round.id, reviewer_id=reviewer.id, **body.model_dump()
    )
    session.add(comment)
    await session.flush()
    await session.refresh(comment)
    return OwnCommentOut(
        **ReviewCommentOut.model_validate(comment).model_dump(),
        round_number=open_round.number,
    )
