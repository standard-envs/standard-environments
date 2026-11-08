"""Documentation page revisions, publication and private assets."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased, load_only

from ge_api.db.tables.docs import DocImage, DocPage, DocPublication, DocRevision
from ge_api.services.docs_content import (
    Expected,
    PageEdit,
    PageIn,
    RestoreIn,
    View,
    block_map,
    walk_blocks,
)
from ge_core.ports.identity import Principal

_IMAGE_CURSOR = "ge_docs_image_candidates"


def operator(principal: Principal) -> None:
    """Require the existing Admin and Dev operator boundary."""
    if not principal.is_admin:
        raise HTTPException(403, "documentation drafts require an admin or dev")


def check_view(principal: Principal, view: View) -> None:
    """Keep private draft metadata and content behind the operator boundary."""
    if view == "draft":
        operator(principal)


async def write_lock(session: AsyncSession) -> None:
    """Serialize the small documentation write domain, including hierarchy changes."""
    await session.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext('ge.docs'))"))


def revision_pointer(view: View) -> InstrumentedAttribute[UUID | None]:
    """Select the revision pointer for the requested audience."""
    return DocPage.revision_id if view == "draft" else DocPage.published_revision_id


async def page_revision(
    session: AsyncSession, page_id: UUID, view: View
) -> tuple[DocPage, DocRevision]:
    """Resolve a page's selected immutable revision, never falling back to its draft."""
    pointer = revision_pointer(view)
    row = (
        await session.execute(
            sa.select(DocPage, DocRevision)
            .join(DocRevision, DocRevision.id == pointer)
            .where(DocPage.id == page_id)
        )
    ).first()
    if row is None:
        raise HTTPException(404, "documentation page not found")
    return row[0], row[1]


def page_out(
    page: DocPage, revision: DocRevision, view: View, include_content: bool = True
) -> dict[str, Any]:
    """Render only the chosen revision and hide unpublished identifiers from readers."""
    data = {
        "id": page.id,
        "slug": revision.slug,
        "title": revision.title,
        "parent_id": revision.parent_id,
        "position": revision.position,
        "revision_id": revision.id,
        "published_revision_id": page.published_revision_id,
        "targets": json.loads(revision.targets),
        "updated_at": revision.created_at,
    }
    if include_content:
        data["blocks"] = json.loads(revision.blocks)
        if view == "draft":
            data["source_refs"] = json.loads(revision.source_refs)
    return data


def envelope(items: list[Any], total: int, limit: int, offset: int) -> dict[str, Any]:
    """Use the same bounded list response for every documentation collection."""
    return {"items": items, "total": total, "limit": limit, "offset": offset}


async def pages(
    session: AsyncSession,
    principal: Principal,
    view: View,
    limit: int,
    offset: int,
    query: str | None = None,
) -> dict[str, Any]:
    """Read a stable page window; search filters only the selected audience's
    revision."""
    check_view(principal, view)
    pointer = revision_pointer(view)
    statement = sa.select(DocPage, DocRevision).join(
        DocRevision, DocRevision.id == pointer
    )
    if query is not None:
        statement = statement.where(
            DocRevision.search_text.icontains(query, autoescape=True)
        )
    total = (
        await session.scalar(
            sa.select(sa.func.count()).select_from(statement.subquery())
        )
        or 0
    )
    statement = statement.options(
        load_only(
            DocRevision.id,
            DocRevision.page_id,
            DocRevision.slug,
            DocRevision.title,
            DocRevision.parent_id,
            DocRevision.position,
            DocRevision.targets,
            DocRevision.created_at,
        )
    )
    if query is not None:
        statement = statement.add_columns(sa.func.left(DocRevision.search_text, 300))
    rows = await session.execute(
        statement.order_by(DocRevision.position, DocRevision.slug, DocPage.id)
        .limit(limit)
        .offset(offset)
    )
    items = [
        page_out(row[0], row[1], view, include_content=False)
        | ({"excerpt": row[2]} if query is not None else {})
        for row in rows
    ]
    return envelope(items, total, limit, offset)


async def read_page(
    session: AsyncSession, principal: Principal, slug: str, view: View
) -> dict[str, Any]:
    """Look up a slug against the selected snapshot, including published rename
    history."""
    check_view(principal, view)
    pointer = revision_pointer(view)
    row = (
        await session.execute(
            sa.select(DocPage, DocRevision)
            .join(DocRevision, DocRevision.id == pointer)
            .where(DocRevision.slug == slug)
        )
    ).first()
    if row is None and view == "published":
        previous = aliased(DocRevision)
        row = (
            await session.execute(
                sa.select(DocPage, DocRevision)
                .join(DocRevision, DocRevision.id == pointer)
                .join(previous, previous.page_id == DocPage.id)
                .join(DocPublication, DocPublication.revision_id == previous.id)
                .where(previous.slug == slug)
                .limit(1)
            )
        ).first()
    if row is None:
        raise HTTPException(404, "documentation page not found")
    return page_out(row[0], row[1], view)


async def validate_snapshot(
    session: AsyncSession, page_id: UUID, body: PageIn, view: View = "draft"
) -> None:
    """Check slug uniqueness, global contextual targets, parent existence, and
    cycles."""
    pointer = revision_pointer(view)
    rows = list(
        await session.scalars(
            sa.select(DocRevision)
            .options(
                load_only(
                    DocRevision.id,
                    DocRevision.page_id,
                    DocRevision.slug,
                    DocRevision.parent_id,
                    DocRevision.targets,
                )
            )
            .join(DocPage, pointer == DocRevision.id)
            .where(DocPage.id != page_id)
        )
    )
    historical_owner = await session.scalar(
        sa.select(DocRevision.id)
        .join(DocPublication, DocPublication.revision_id == DocRevision.id)
        .where(DocRevision.page_id != page_id, DocRevision.slug == body.slug)
        .limit(1)
    )
    if historical_owner is not None or any(r.slug == body.slug for r in rows):
        raise HTTPException(409, "this documentation slug is already in use")
    target_keys = {t.key for t in body.targets}
    if any(target_keys & {t["key"] for t in json.loads(r.targets)} for r in rows):
        raise HTTPException(
            409, "a contextual help key already belongs to another page"
        )
    parents = {r.page_id: r.parent_id for r in rows}
    cursor = body.parent_id
    seen = {page_id}
    while cursor is not None:
        if cursor in seen:
            raise HTTPException(409, "documentation hierarchy cannot contain a cycle")
        if cursor not in parents:
            raise HTTPException(409, f"parent page must have a {view} revision")
        seen.add(cursor)
        cursor = parents[cursor]
    await validate_images(session, body.blocks)


async def validate_images(session: AsyncSession, blocks: list[dict[str, Any]]) -> None:
    """Require uploaded metadata for every validated document image reference."""
    digests = {
        block["props"]["url"].rsplit("/", 1)[-1]
        for block in walk_blocks(blocks)
        if block["type"] == "image"
    }
    if digests:
        uploaded = set(
            await session.scalars(
                sa.select(DocImage.sha256).where(DocImage.sha256.in_(digests))
            )
        )
        if digests - uploaded:
            raise HTTPException(422, "image has not been uploaded")


async def published_image_digests(session: AsyncSession, digests: set[str]) -> set[str]:
    """Find image digests referenced by published blocks without buffering all pages."""
    if not digests:
        return set()
    query = (
        sa.select(DocRevision.blocks)
        .join(DocPage, DocPage.published_revision_id == DocRevision.id)
        .where(sa.or_(*(DocRevision.blocks.contains(sha) for sha in sorted(digests))))
    )
    compiled = query.compile(compile_kwargs={"render_postcompile": True})
    # SQLAlchemy's asyncpg cursor fetches 50 rows even when yield_per is one.
    declare = sa.text(f"DECLARE {_IMAGE_CURSOR} NO SCROLL CURSOR FOR {compiled}")  # noqa: S608
    fetch = sa.text(f"FETCH FORWARD 8 FROM {_IMAGE_CURSOR}")  # noqa: S608
    close = sa.text(f"CLOSE {_IMAGE_CURSOR}")  # noqa: S608
    await session.execute(declare, compiled.params)
    found: set[str] = set()
    failed = False
    try:
        while True:
            rows = (await session.execute(fetch)).scalars().all()
            if not rows:
                break
            for blocks in rows:
                for block in walk_blocks(json.loads(blocks)):
                    if block["type"] == "image":
                        url = block.get("props", {}).get("url", "")
                        if not isinstance(url, str):
                            continue
                        sha = url.rsplit("/", 1)[-1]
                        if sha in digests and url == f"/api/ge/docs/images/{sha}":
                            found.add(sha)
                            if found == digests:
                                return found
                await asyncio.sleep(0)
            del rows, blocks
    except BaseException:
        failed = True
        raise
    finally:
        try:
            await session.execute(close)
        except Exception:
            if not failed:
                raise
    return found


def build_revision(page_id: UUID, body: PageIn, principal: Principal) -> DocRevision:
    """Construct an immutable revision row from a validated page snapshot."""
    return DocRevision(
        page_id=page_id,
        slug=body.slug,
        title=body.title.strip(),
        parent_id=body.parent_id,
        position=body.position,
        blocks=json.dumps(body.blocks),
        targets=json.dumps([t.model_dump() for t in body.targets]),
        source_refs=json.dumps(body.source_refs),
        search_text=body.title + "\n" + "\n".join(block_map(body.blocks).values()),
        created_by=principal.user_id,
    )


async def append_revision(
    session: AsyncSession, page: DocPage, body: PageIn, principal: Principal
) -> DocRevision:
    """Append a complete immutable revision and advance only its draft pointer."""
    await validate_snapshot(session, page.id, body)
    return await write_revision(session, page, body, principal)


async def write_revision(
    session: AsyncSession, page: DocPage, body: PageIn, principal: Principal
) -> DocRevision:
    """Store a revision and advance the draft; the caller has validated or will."""
    revision = build_revision(page.id, body, principal)
    session.add(revision)
    await session.flush()
    page.revision_id = revision.id
    page.updated_at = datetime.now(UTC)
    await session.flush()
    return revision


def expect(page: DocPage, expected: UUID) -> None:
    """Refuse overwriting a draft advanced since this editor loaded it."""
    if page.revision_id != expected:
        raise HTTPException(409, "the draft changed; reload before applying this edit")


async def create_page(
    session: AsyncSession, principal: Principal, body: PageIn
) -> dict[str, Any]:
    """Create a private draft page without publishing it."""
    operator(principal)
    await write_lock(session)
    page = DocPage()
    session.add(page)
    await session.flush()
    revision = await append_revision(session, page, body, principal)
    await session.commit()
    return page_out(page, revision, "draft")


async def edit_page(
    session: AsyncSession, principal: Principal, page_id: UUID, body: PageEdit
) -> dict[str, Any]:
    """Advance a draft atomically only when its expected revision still matches."""
    operator(principal)
    await write_lock(session)
    page, _ = await page_revision(session, page_id, "draft")
    expect(page, body.expected_revision_id)
    revision = await append_revision(
        session,
        page,
        PageIn.model_validate(body.model_dump(exclude={"expected_revision_id"})),
        principal,
    )
    await session.commit()
    return page_out(page, revision, "draft")


LEGACY_COMBINED_SLUG = "tasks-and-harnesses"
LEGACY_SPLIT_SLUGS: dict[str, set[str]] = {
    LEGACY_COMBINED_SLUG: {"tasks", "harnesses"},
    "starting-runs": {"run-agent", "run-grading", "run-execution"},
    "results": {"runs", "review"},
    "benchmarks": {"campaigns"},
    "task-qa": {"task-qa"},
}
SPLIT_KEYS = {key for keys in LEGACY_SPLIT_SLUGS.values() for key in keys}


def revision_snapshot(
    revision: DocRevision, targets: list[Any] | None = None
) -> PageIn:
    """Rebuild the complete snapshot a revision stores, optionally with new targets."""
    return PageIn(
        slug=revision.slug,
        title=revision.title,
        parent_id=revision.parent_id,
        position=revision.position,
        blocks=json.loads(revision.blocks),
        targets=json.loads(revision.targets) if targets is None else targets,
        source_refs=json.loads(revision.source_refs),
    )


def stripped_snapshot(
    revision: DocRevision, split_keys: set[str] = SPLIT_KEYS
) -> PageIn | None:
    """Return a snapshot without retired split keys when present."""
    targets = json.loads(revision.targets)
    remaining = [t for t in targets if t["key"] not in split_keys]
    if len(remaining) == len(targets):
        return None
    return revision_snapshot(revision, remaining)


async def _retire_published_legacy_split_targets(
    session: AsyncSession, principal: Principal, page_id: UUID, keys: set[str]
) -> None:
    """Transfer split target keys from published legacy starter guides."""
    split_keys = keys & SPLIT_KEYS
    legacy_slugs = {
        slug for slug, slug_keys in LEGACY_SPLIT_SLUGS.items() if split_keys & slug_keys
    }
    if not legacy_slugs:
        return
    legacy_pages = list(
        await session.scalars(
            sa.select(DocPage).where(
                DocPage.id != page_id,
                DocPage.published_revision_id.is_not(None),
                sa.exists(
                    sa.select(1)
                    .select_from(DocRevision)
                    .join(DocPublication, DocPublication.revision_id == DocRevision.id)
                    .where(
                        DocRevision.page_id == DocPage.id,
                        DocRevision.slug.in_(legacy_slugs),
                    )
                ),
            )
        )
    )
    for legacy_page in legacy_pages:
        await retire_published_targets(session, principal, legacy_page, split_keys)


async def retire_published_targets(
    session: AsyncSession, principal: Principal, page: DocPage, keys: set[str]
) -> None:
    """Publish a copy of this page's live revision without the given target keys."""
    _, live = await page_revision(session, page.id, "published")
    snapshot = stripped_snapshot(live, keys)
    if snapshot is None:
        return
    await validate_snapshot(session, page.id, snapshot, "published")
    revision = build_revision(page.id, snapshot, principal)
    session.add(revision)
    await session.flush()
    if page.revision_id == live.id:
        page.revision_id = revision.id
    page.published_revision_id = revision.id
    page.updated_at = datetime.now(UTC)
    session.add(DocPublication(revision_id=revision.id, created_by=principal.user_id))
    await session.flush()


async def publish_page(
    session: AsyncSession, principal: Principal, page_id: UUID, body: Expected
) -> dict[str, Any]:
    """Publish exactly the expected draft after checking the public hierarchy."""
    operator(principal)
    await write_lock(session)
    page, revision = await page_revision(session, page_id, "draft")
    expect(page, body.expected_revision_id)
    snapshot = revision_snapshot(revision)
    await _retire_published_legacy_split_targets(
        session, principal, page.id, {t.key for t in snapshot.targets}
    )
    await validate_snapshot(session, page.id, snapshot, "published")
    await mark_published(session, principal, page, revision)
    await session.commit()
    return page_out(page, revision, "draft")


async def mark_published(
    session: AsyncSession, principal: Principal, page: DocPage, revision: DocRevision
) -> None:
    """Point a page at a revision and record who published it, without committing."""
    page.published_revision_id = revision.id
    if await session.get(DocPublication, revision.id) is None:
        session.add(
            DocPublication(revision_id=revision.id, created_by=principal.user_id)
        )


async def history(
    session: AsyncSession, principal: Principal, page_id: UUID, limit: int, offset: int
) -> dict[str, Any]:
    """Read bounded private revision history with content and source references."""
    operator(principal)
    await page_revision(session, page_id, "draft")
    condition = DocRevision.page_id == page_id
    total = (
        await session.scalar(
            sa.select(sa.func.count()).select_from(DocRevision).where(condition)
        )
        or 0
    )
    rows = await session.scalars(
        sa.select(DocRevision)
        .where(condition)
        .order_by(DocRevision.created_at.desc(), DocRevision.id)
        .limit(limit)
        .offset(offset)
    )
    items = [
        {
            "id": r.id,
            "page_id": r.page_id,
            "slug": r.slug,
            "title": r.title,
            "parent_id": r.parent_id,
            "position": r.position,
            "blocks": json.loads(r.blocks),
            "targets": json.loads(r.targets),
            "source_refs": json.loads(r.source_refs),
            "created_by": r.created_by,
            "created_at": r.created_at,
        }
        for r in rows
    ]
    return envelope(items, total, limit, offset)


async def restore(
    session: AsyncSession, principal: Principal, page_id: UUID, body: RestoreIn
) -> dict[str, Any]:
    """Copy a historical snapshot into a fresh draft revision without publishing."""
    operator(principal)
    revision = await session.get(DocRevision, body.revision_id)
    if revision is None or revision.page_id != page_id:
        raise HTTPException(404, "documentation revision not found")
    edit = PageEdit(
        expected_revision_id=body.expected_revision_id,
        slug=revision.slug,
        title=revision.title,
        parent_id=revision.parent_id,
        position=revision.position,
        blocks=json.loads(revision.blocks),
        targets=json.loads(revision.targets),
        source_refs=json.loads(revision.source_refs),
    )
    return await edit_page(session, principal, page_id, edit)
