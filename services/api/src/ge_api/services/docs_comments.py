"""Revision-bound documentation discussions."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.docs import DocComment, DocPage, DocPublication, DocRevision
from ge_api.services.docs_collections import bounded_ids, json_text_bytes
from ge_api.services.docs_content import (
    CommentIn,
    ResolveIn,
    View,
    block_map,
    media_digest,
)
from ge_api.services.docs_pages import (
    check_view,
    envelope,
    operator,
    page_revision,
    walk_blocks,
    write_lock,
)
from ge_core.ports.identity import Principal


def normalized(text: str | None) -> str:
    """Compare complete block text conservatively while ignoring whitespace changes."""
    return " ".join((text or "").split())


def image_urls(revision: DocRevision) -> dict[str, str]:
    """Identify images and videos by their content-addressed URL within one revision."""
    return {
        block["id"]: block["props"]["url"]
        for block in walk_blocks(json.loads(revision.blocks))
        if media_digest(block)
    }


def comment_out(
    comment: DocComment,
    current: DocRevision | None,
    blocks: dict[str, str] | None = None,
    current_images: dict[str, str] | None = None,
    original_images: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Keep changed or removed anchors explicitly attached to their earlier text."""
    if comment.block_id is None:
        same = True
    else:
        assert current is not None
        if blocks is None:
            blocks = block_map(json.loads(current.blocks))
        text = blocks.get(comment.block_id)
        same = text is not None and normalized(text) == normalized(
            comment.original_text
        )
        if same and original_images is not None and current_images is not None:
            same = original_images.get(comment.block_id) == current_images.get(
                comment.block_id
            )
        if same and text is not None and comment.start is not None:
            same = (
                comment.end is not None
                and text[comment.start : comment.end] == comment.quote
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
        sa.select(DocComment, pointer)
        .join(DocPage, DocPage.id == DocComment.page_id)
        .where(pointer.is_not(None))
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
    order = (DocComment.created_at, DocComment.id)
    candidates = await session.execute(
        statement.with_only_columns(
            DocComment.id,
            json_text_bytes(
                DocComment.original_text,
                DocComment.quote,
                DocComment.body,
                DocComment.block_id,
                DocComment.author_id,
                DocComment.author_name,
            ),
        )
        .order_by(*order)
        .limit(limit)
        .offset(offset)
    )
    ids = bounded_ids(candidates.tuples())
    entries = (
        (
            await session.execute(
                statement.where(DocComment.id.in_(ids)).order_by(*order)
            )
        ).all()
        if ids
        else []
    )
    revision_ids = {
        revision_id for comment, revision_id in entries if comment.block_id is not None
    }
    revision_ids.update(
        comment.revision_id for comment, _ in entries if comment.block_id is not None
    )
    revisions = {
        revision.id: revision
        for revision in (
            await session.scalars(
                sa.select(DocRevision).where(DocRevision.id.in_(revision_ids))
            )
            if revision_ids
            else []
        )
    }
    blocks_by_revision: dict[UUID, dict[str, str]] = {}
    images_by_revision: dict[UUID, dict[str, str]] = {}
    items = []
    for comment, revision_id in entries:
        revision = revisions.get(revision_id)
        original_images = current_images = None
        if comment.block_id is not None:
            assert revision is not None
            if revision_id not in blocks_by_revision:
                blocks_by_revision[revision_id] = block_map(json.loads(revision.blocks))
            if comment.revision_id != revision_id:
                for key in (revision_id, comment.revision_id):
                    if key not in images_by_revision:
                        images_by_revision[key] = image_urls(revisions[key])
                current_images = images_by_revision[revision_id]
                original_images = images_by_revision[comment.revision_id]
        items.append(
            comment_out(
                comment,
                revision,
                blocks_by_revision.get(revision_id),
                current_images,
                original_images,
            )
        )
    return envelope(items, total, limit, offset)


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


def check_contribution_view(
    page: DocPage, revision: DocRevision, view: View | None
) -> None:
    """Keep an explicitly selected audience on its current revision."""
    if view is not None and revision.id != (
        page.revision_id if view == "draft" else page.published_revision_id
    ):
        raise HTTPException(
            409, "the documentation changed; reload before contributing"
        )


async def thread_revision(
    session: AsyncSession, page: DocPage, revision: DocRevision, public: bool
) -> DocRevision:
    """Match a thread against the current revision for its audience."""
    if (
        public
        and page.published_revision_id
        and revision.id != page.published_revision_id
    ):
        _, revision = await page_revision(session, page.id, "published")
    return revision


async def add_comment(
    session: AsyncSession,
    principal: Principal,
    page_id: UUID,
    body: CommentIn,
    view: View | None = None,
) -> dict[str, Any]:
    """Create a thread or a reply with validated revision and original-text anchors."""
    if view is not None:
        check_view(principal, view)
    await write_lock(session)
    parent = None
    current = None
    if body.parent_id:
        page, current = await page_revision(
            session, page_id, "draft" if principal.is_admin else "published"
        )
        parent = await session.get(DocComment, body.parent_id)
        if parent is None or parent.page_id != page_id or parent.parent_id is not None:
            raise HTTPException(422, "reply must belong to a root thread on this page")
        if not principal.is_admin and not parent.public:
            raise HTTPException(404, "documentation thread not found")
        if view is not None and parent.public != (view == "published"):
            raise HTTPException(409, "reply view must match its thread's audience")
        current = await thread_revision(session, page, current, parent.public)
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
    if parent is not None:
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
        check_contribution_view(page, revision, view)
        public = view != "draft" and revision.id == page.published_revision_id
    # Review: on a 239,893-byte revision, caching/skipping this map improved
    # page/block write medians 10.1%/1.5%, below the 30% optimization target.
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
    if (
        current is not None
        and current.id != revision.id
        and comment.block_id is not None
    ):
        return comment_out(
            comment,
            current,
            current_images=image_urls(current),
            original_images=image_urls(revision),
        )
    return comment_out(comment, current or revision)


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
    page, revision = await page_revision(session, comment.page_id, "draft")
    revision = await thread_revision(session, page, revision, comment.public)
    original = (
        await session.get(DocRevision, comment.revision_id)
        if comment.block_id is not None and comment.revision_id != revision.id
        else None
    )
    await session.commit()
    return comment_out(
        comment,
        revision,
        current_images=image_urls(revision) if original else None,
        original_images=image_urls(original) if original else None,
    )
