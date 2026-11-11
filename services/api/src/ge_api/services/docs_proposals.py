"""Documentation proposals and operator decisions."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.docs import DocPage, DocProposal, DocPublication, DocRevision
from ge_api.services.docs_collections import bounded_ids, json_text_bytes
from ge_api.services.docs_comments import (
    check_contribution_view,
    revision_for_collaboration,
)
from ge_api.services.docs_content import (
    AcceptIn,
    PageIn,
    ProposalIn,
    RejectIn,
    View,
    block_map,
    media_digest,
)
from ge_api.services.docs_pages import (
    append_revision,
    check_view,
    envelope,
    expect,
    operator,
    page_out,
    page_revision,
    published_media_digests,
    validate_images,
    walk_blocks,
    write_lock,
)
from ge_core.ports.identity import Principal

MAX_PENDING_PER_AUTHOR = 20
MAX_DAILY_PER_AUTHOR = 10


async def admit_proposal(session: AsyncSession, principal: Principal) -> None:
    """Bound one contributor's pending backlog and rolling 24-hour write rate."""
    for condition, maximum, detail in (
        (
            DocProposal.status == "pending",
            MAX_PENDING_PER_AUTHOR,
            "You have too many pending documentation suggestions; wait for review.",
        ),
        (
            DocProposal.created_at >= sa.func.now() - timedelta(days=1),
            MAX_DAILY_PER_AUTHOR,
            "Too many documentation suggestions; try again later.",
        ),
    ):
        bounded = (
            sa.select(DocProposal.id)
            .where(DocProposal.author_id == principal.user_id, condition)
            .limit(maximum)
            .subquery()
        )
        count = (
            await session.scalar(sa.select(sa.func.count()).select_from(bounded)) or 0
        )
        if count >= maximum:
            raise HTTPException(429, detail)


def proposal_out(proposal: DocProposal) -> dict[str, Any]:
    """Render a proposal without private source references or accepted draft content."""
    return {
        "id": proposal.id,
        "page_id": proposal.page_id,
        "base_revision_id": proposal.base_revision_id,
        "kind": proposal.kind,
        "target_block_id": proposal.target_block_id,
        "blocks": json.loads(proposal.blocks),
        "title": proposal.title,
        "slug": proposal.slug,
        "parent_id": proposal.parent_id,
        "position": proposal.position,
        "status": proposal.status,
        "author_id": proposal.author_id,
        "author_name": proposal.author_name,
        "created_at": proposal.created_at,
        "accepted_revision_id": proposal.accepted_revision_id,
        "decision_note": proposal.decision_note,
        "decided_by": proposal.decided_by,
        "decided_by_name": proposal.decided_by_name,
        "decided_at": proposal.decided_at,
    }


async def proposals(
    session: AsyncSession,
    principal: Principal,
    page_id: UUID | None,
    status: str | None,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    """List vetted users' public suggestions and include private proposals for
    operators."""
    statement = sa.select(DocProposal)
    if page_id is not None:
        await page_revision(
            session, page_id, "draft" if principal.is_admin else "published"
        )
        statement = statement.where(DocProposal.page_id == page_id)
    if status is not None:
        statement = statement.where(DocProposal.status == status)
    if not principal.is_admin:
        statement = statement.where(DocProposal.public.is_(True))
    total = (
        await session.scalar(
            sa.select(sa.func.count()).select_from(statement.subquery())
        )
        or 0
    )
    order = (DocProposal.created_at.desc(), DocProposal.id)
    candidates = await session.execute(
        statement.with_only_columns(
            DocProposal.id,
            sa.func.octet_length(DocProposal.blocks)
            + json_text_bytes(
                DocProposal.title,
                DocProposal.slug,
                DocProposal.kind,
                DocProposal.status,
                DocProposal.author_id,
                DocProposal.author_name,
                DocProposal.decision_note,
                DocProposal.decided_by,
                DocProposal.decided_by_name,
            ),
        )
        .order_by(*order)
        .limit(limit)
        .offset(offset)
    )
    ids = bounded_ids(candidates.tuples())
    items: list[dict[str, Any]] = []
    if ids:
        rows = await session.scalars(
            statement.where(DocProposal.id.in_(ids)).order_by(*order)
        )
        items = [proposal_out(row) for row in rows]
    if not principal.is_admin:
        for item in items:
            item["accepted_revision_id"] = None
    return envelope(items, total, limit, offset)


async def add_proposal(
    session: AsyncSession,
    principal: Principal,
    body: ProposalIn,
    view: View | None = None,
) -> dict[str, Any]:
    """Store a suggestion with its base, without editing or publishing any page."""
    if view is not None:
        check_view(principal, view)
    await write_lock(session)
    await admit_proposal(session, principal)
    if body.kind == "new_page":
        owners = [sa.exists().where(DocPublication.revision_id == DocRevision.id)]
        # Rejecting private collisions for readers reveals draft existence.
        # Acceptance rechecks ownership before creating any proposed draft.
        if principal.is_admin:
            owners.append(sa.exists().where(DocPage.revision_id == DocRevision.id))
        owned_slug = await session.scalar(
            sa.select(DocRevision.id)
            .where(
                DocRevision.slug == body.slug,
                sa.or_(*owners),
            )
            .limit(1)
        )
        if owned_slug is not None:
            raise HTTPException(409, "this documentation slug is already in use")
    public = not principal.is_admin
    if body.page_id and body.base_revision_id:
        page, revision = await revision_for_collaboration(
            session, principal, body.page_id, body.base_revision_id
        )
        check_contribution_view(page, revision, view)
        public = view != "draft" and revision.id == page.published_revision_id
        base_blocks = json.loads(revision.blocks)
        if body.target_block_id is None or body.target_block_id not in block_map(
            base_blocks
        ):
            raise HTTPException(422, "proposal target is not in the base revision")
        try:
            block_proposal_snapshot(
                revision, body.target_block_id, body.blocks, body.kind
            )
        except ValueError as exc:
            raise HTTPException(
                422,
                "proposal conflicts with base blocks or contextual targets",
            ) from exc
    if body.parent_id:
        await page_revision(
            session,
            body.parent_id,
            "published" if view == "published" or not principal.is_admin else "draft",
        )
    await validate_images(session, body.blocks)
    values = body.model_dump(exclude={"blocks"})
    if body.kind == "new_page" and principal.is_admin:
        parent = await session.get(DocPage, body.parent_id) if body.parent_id else None
        public = view != "draft" and (
            parent is None or parent.published_revision_id is not None
        )
    if public:
        images = {
            sha for block in walk_blocks(body.blocks) if (sha := media_digest(block))
        }
        if images - await published_media_digests(session, images):
            raise HTTPException(
                422, "public suggestions may use only published images and videos"
            )
    row = DocProposal(
        **values,
        public=public,
        blocks=json.dumps(body.blocks),
        author_id=principal.user_id,
        author_name=principal.display_name,
    )
    session.add(row)
    await session.commit()
    return proposal_out(row)


def apply_blocks(
    blocks: list[dict[str, Any]],
    target: str,
    replacement: list[dict[str, Any]],
    kind: str,
) -> list[dict[str, Any]]:
    """Apply one already validated insertion or replacement at the target's nesting
    level."""
    result = []
    for block in blocks:
        if block["id"] == target:
            applied = (
                replacement
                if kind == "insert"
                else [replacement[0] | {"id": target}, *replacement[1:]]
            )
            result.extend(([block] if kind == "insert" else []) + applied)
        else:
            result.append(
                block
                | {
                    "children": apply_blocks(
                        block.get("children", []), target, replacement, kind
                    )
                }
            )
    return result


def block_proposal_snapshot(
    revision: DocRevision,
    target: str,
    replacement: list[dict[str, Any]],
    kind: str,
) -> PageIn:
    """Apply a suggestion and validate the complete snapshot and its retained links."""
    return PageIn(
        slug=revision.slug,
        title=revision.title,
        parent_id=revision.parent_id,
        position=revision.position,
        blocks=apply_blocks(json.loads(revision.blocks), target, replacement, kind),
        targets=json.loads(revision.targets),
        source_refs=json.loads(revision.source_refs),
    )


async def accept_proposal(
    session: AsyncSession, principal: Principal, proposal_id: UUID, body: AcceptIn
) -> dict[str, Any]:
    """Accept once into a private draft, refusing stale bases and duplicate block
    IDs."""
    operator(principal)
    await write_lock(session)
    proposal = await session.get(DocProposal, proposal_id)
    if proposal is None:
        raise HTTPException(404, "documentation proposal not found")
    if proposal.status != "pending":
        raise HTTPException(409, "this proposal has already been handled")
    if proposal.kind == "new_page":
        assert proposal.slug is not None and proposal.title is not None
        if body.expected_revision_id is not None:
            raise HTTPException(422, "new page proposals have no draft base")
        page = DocPage()
        session.add(page)
        await session.flush()
        snapshot = PageIn(
            slug=proposal.slug,
            title=proposal.title,
            parent_id=proposal.parent_id,
            position=proposal.position,
            blocks=json.loads(proposal.blocks),
        )
    else:
        assert proposal.page_id is not None and proposal.target_block_id is not None
        page, previous = await page_revision(session, proposal.page_id, "draft")
        if body.expected_revision_id is None:
            raise HTTPException(422, "expected_revision_id is required")
        expect(page, body.expected_revision_id)
        if proposal.base_revision_id != page.revision_id:
            raise HTTPException(
                409, "proposal is based on earlier text; submit a new proposal"
            )
        try:
            snapshot = block_proposal_snapshot(
                previous,
                proposal.target_block_id,
                json.loads(proposal.blocks),
                proposal.kind,
            )
        except ValueError as exc:
            raise HTTPException(
                409, "proposal conflicts with current block IDs or contextual targets"
            ) from exc
    revision = await append_revision(session, page, snapshot, principal)
    proposal.status = "accepted"
    proposal.accepted_revision_id = revision.id
    proposal.decided_by = principal.user_id
    proposal.decided_by_name = principal.display_name
    proposal.decided_at = datetime.now(UTC)
    await session.commit()
    return page_out(page, revision, "draft") | {
        "decided_by": proposal.decided_by,
        "decided_by_name": proposal.decided_by_name,
        "decided_at": proposal.decided_at,
    }


async def reject_proposal(
    session: AsyncSession, principal: Principal, proposal_id: UUID, body: RejectIn
) -> dict[str, Any]:
    """Reject a pending suggestion without changing document content."""
    operator(principal)
    await write_lock(session)
    proposal = await session.get(DocProposal, proposal_id)
    if proposal is None:
        raise HTTPException(404, "documentation proposal not found")
    if proposal.status != "pending":
        raise HTTPException(409, "this proposal has already been handled")
    if not body.reason.strip():
        raise HTTPException(422, "a rejection needs an explanation")
    proposal.status = "rejected"
    proposal.decision_note = body.reason.strip()
    proposal.decided_by = principal.user_id
    proposal.decided_by_name = principal.display_name
    proposal.decided_at = datetime.now(UTC)
    await session.commit()
    return proposal_out(proposal)
