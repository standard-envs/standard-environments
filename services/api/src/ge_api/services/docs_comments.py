"""Revision-bound documentation discussions."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.docs import DocComment, DocPage, DocPublication, DocRevision
from ge_api.services.docs_content import CommentIn, ResolveIn, View, block_map
from ge_api.services.docs_pages import (
    check_view,
    envelope,
    operator,
    page_revision,
    write_lock,
)
from ge_core.ports.identity import Principal


def normalized(text: str | None) -> str:
    """Compare complete block text conservatively while ignoring whitespace changes."""
    return " ".join((text or "").split())


def comment_out(comment: DocComment, current: DocRevision) -> dict[str, Any]:
    """Keep changed or removed anchors explicitly attached to their earlier text."""
    blocks = block_map(json.loads(current.blocks))
    same = (
        comment.block_id is None
        or comment.block_id in blocks
        and normalized(blocks[comment.block_id]) == normalized(comment.original_text)
    )
    return {
        "id": comment.id,
        "page_id": comment.page_id,
        "revision_id": comment.revision_id,
        "block_id": comment.block_id,
        "quote": comment.quote,
        "start": comment.start,
        "end": comment.end,
        "original_text": comment.original_text,
        "body": comment.body,
        "parent_id": comment.parent_id,
        "resolved": comment.resolved,
        "public": comment.public,
        "author_id": comment.author_id,
        "author_name": comment.author_name,
        "created_at": comment.created_at,
        "anchor_status": "current" if same else "earlier",
    }


async def comments(
    session: AsyncSession,
    principal: Principal,
    page_id: UUID | None,
    resolved: bool | None,
    limit: int,
    offset: int,
    view: View = "published",
) -> dict[str, Any]:
    """Read page discussions or an operator queue without exposing draft threads."""
    check_view(principal, view)
    if page_id is None:
        operator(principal)
    else:
        await page_revision(session, page_id, view)
    pointer = DocPage.revision_id if view == "draft" else DocPage.published_revision_id
    statement = (
        sa.select(DocComment, DocRevision)
        .join(DocPage, DocPage.id == DocComment.page_id)
        .join(DocRevision, DocRevision.id == pointer)
    )
    if page_id is not None:
        statement = statement.where(DocComment.page_id == page_id)
    if resolved is not None:
        statement = statement.where(DocComment.resolved == resolved)
    if view == "published":
        statement = statement.where(
            DocComment.public.is_(True),
            sa.exists().where(DocPublication.revision_id == DocComment.revision_id),
        )
    total = (
        await session.scalar(
            sa.select(sa.func.count()).select_from(statement.subquery())
        )
        or 0
    )
    rows = await session.execute(
        statement.order_by(DocComment.created_at, DocComment.id)
        .limit(limit)
        .offset(offset)
    )
    return envelope([comment_out(c, r) for c, r in rows], total, limit, offset)


async def revision_for_collaboration(
    session: AsyncSession, principal: Principal, page_id: UUID, revision_id: UUID
) -> tuple[DocPage, DocRevision]:
    """Allow contributions to the current published revision or an operator's draft."""
    page, current = await page_revision(
        session, page_id, "draft" if principal.is_admin else "published"
    )
    if revision_id not in {current.id, page.published_revision_id}:
        raise HTTPException(
            409, "the documentation changed; reload before contributing"
        )
    revision = await session.get(DocRevision, revision_id)
    if revision is None or revision.page_id != page.id:
        raise HTTPException(404, "documentation revision not found")
    return page, revision


async def add_comment(
    session: AsyncSession, principal: Principal, page_id: UUID, body: CommentIn
) -> dict[str, Any]:
    """Create a thread or a reply with validated revision and original-text anchors."""
    await write_lock(session)
    if body.parent_id:
        await page_revision(
            session, page_id, "draft" if principal.is_admin else "published"
        )
        parent = await session.get(DocComment, body.parent_id)
        if parent is None or parent.page_id != page_id or parent.parent_id is not None:
            raise HTTPException(422, "reply must belong to a root thread on this page")
        if not principal.is_admin and not parent.public:
            raise HTTPException(404, "documentation thread not found")
        revision = await session.get(DocRevision, parent.revision_id)
        if revision is None:
            raise HTTPException(404, "documentation revision not found")
    else:
        page, revision = await revision_for_collaboration(
            session, principal, page_id, body.revision_id
        )
    values = body.model_dump()
    if not body.body.strip():
        raise HTTPException(422, "comment body cannot be empty")
    if body.parent_id:
        # The first lookup retains parent, so the identity map serves this get without
        # another SELECT, as test_reply_parent_lookup_uses_identity_map measures.
        parent = await session.get(DocComment, body.parent_id)
        if parent is None or parent.page_id != page_id or parent.parent_id is not None:
            raise HTTPException(
                422, "replies must belong to a root thread on this page"
            )
        if parent.revision_id != body.revision_id:
            raise HTTPException(409, "reply must retain its thread's original revision")
        public = parent.public
        values.update(
            resolved=parent.resolved,
            block_id=parent.block_id,
            quote=parent.quote,
            start=parent.start,
            end=parent.end,
        )
    else:
        public = revision.id == page.published_revision_id
    original = block_map(json.loads(revision.blocks)).get(values["block_id"])
    if values["block_id"] is not None and original is None:
        raise HTTPException(422, "comment block is not in this revision")
    start, end, quote = values["start"], values["end"], values["quote"]
    if (
        (start is None) != (end is None)
        or start is not None
        and (
            original is None
            or end <= start
            or end > len(original)
            or quote != original[start:end]
        )
    ):
        raise HTTPException(422, "selection offsets must exactly match the quoted text")
    if quote and (original is None or quote not in original):
        raise HTTPException(422, "selected text must belong to the anchored block")
    comment = DocComment(
        **values,
        public=public,
        page_id=page_id,
        original_text=original,
        author_id=principal.user_id,
        author_name=principal.display_name,
    )
    comment.body = comment.body.strip()
    session.add(comment)
    await session.commit()
    return comment_out(comment, revision)


async def resolve_comment(
    session: AsyncSession, principal: Principal, comment_id: UUID, body: ResolveIn
) -> dict[str, Any]:
    """Operators resolve or reopen a complete thread, including its replies."""
    operator(principal)
    await write_lock(session)
    comment = await session.get(DocComment, comment_id)
    if comment is None or comment.parent_id is not None:
        raise HTTPException(404, "documentation thread not found")
    await session.execute(
        sa.update(DocComment)
        .where(sa.or_(DocComment.id == comment.id, DocComment.parent_id == comment.id))
        .values(resolved=body.resolved)
    )
    _, revision = await page_revision(session, comment.page_id, "draft")
    await session.commit()
    return comment_out(comment, revision)
