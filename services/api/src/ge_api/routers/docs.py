"""Authenticated documentation, operator drafts, and revision-bound collaboration."""

import asyncio
import io
import json
import re
import warnings
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from PIL import Image, ImageSequence, UnidentifiedImageError

from ge_api.db.tables.docs import DocImage, DocPage, DocPublication, DocRevision
from ge_api.deps import CurrentUser, DbSession, Storage
from ge_api.services import docs
from ge_core.ports.storage import ObjectStorage


def private_response(response: Response) -> None:
    """Keep authenticated content and discussion out of shared caches."""
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(
    prefix="/docs", tags=["docs"], dependencies=[Depends(private_response)]
)
MAX_IMAGE_FRAMES = 100
MAX_IMAGE_DECODED_PIXELS = 25_000_000

Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=100_000)]


@router.get("/pages")
async def list_pages(
    principal: CurrentUser,
    session: DbSession,
    view: docs.View = "published",
    limit: Limit = 100,
    offset: Offset = 0,
) -> dict:
    """List the selected audience's pages with bounded pagination."""
    return await docs.pages(session, principal, view, limit, offset)


@router.get("/pages/by-id/{page_id}")
async def get_page_by_id(
    page_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    view: docs.View = "published",
) -> dict:
    """Resolve stable page identity even after another operator changes its slug."""
    docs.check_view(principal, view)
    page, revision = await docs.page_revision(session, page_id, view)
    return docs.page_out(page, revision, view)


@router.get("/pages/{slug}")
async def get_page(
    slug: str, principal: CurrentUser, session: DbSession, view: docs.View = "published"
) -> dict:
    """Read one published page, or an operator's private draft."""
    return await docs.read_page(session, principal, slug, view)


@router.post("/pages")
async def create_page(
    body: docs.PageIn, principal: CurrentUser, session: DbSession
) -> dict:
    """Create a private page draft as an Admin or Dev."""
    return await docs.create_page(session, principal, body)


@router.put("/pages/{page_id}")
async def edit_page(
    page_id: UUID, body: docs.PageEdit, principal: CurrentUser, session: DbSession
) -> dict:
    """Save a complete draft only against the editor's expected revision."""
    return await docs.edit_page(session, principal, page_id, body)


@router.post("/pages/{page_id}/publish")
async def publish_page(
    page_id: UUID, body: docs.Expected, principal: CurrentUser, session: DbSession
) -> dict:
    """Publish the selected current draft in a separate operator action."""
    return await docs.publish_page(session, principal, page_id, body)


@router.get("/pages/{page_id}/history")
async def page_history(
    page_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    limit: Limit = 100,
    offset: Offset = 0,
) -> dict:
    """Read bounded immutable revision history as an operator."""
    return await docs.history(session, principal, page_id, limit, offset)


@router.post("/pages/{page_id}/restore")
async def restore_page(
    page_id: UUID, body: docs.RestoreIn, principal: CurrentUser, session: DbSession
) -> dict:
    """Restore earlier content into a fresh private draft revision."""
    return await docs.restore(session, principal, page_id, body)


@router.get("/search")
async def search(
    principal: CurrentUser,
    session: DbSession,
    q: Annotated[str, Query(min_length=2, max_length=200)],
    view: docs.View = "published",
    limit: Limit = 100,
    offset: Offset = 0,
) -> dict:
    """Search bounded selected-audience content without examining private sources."""
    return await docs.pages(session, principal, view, limit, offset, q)


@router.get("/pages/{page_id}/comments")
async def page_comments(
    page_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    resolved: bool | None = None,
    view: docs.View = "published",
    limit: Limit = 100,
    offset: Offset = 0,
) -> dict:
    """Read revision-bound discussions with conservative earlier-text anchors."""
    return await docs.comments(
        session, principal, page_id, resolved, limit, offset, view
    )


@router.get("/comments")
async def comment_queue(
    principal: CurrentUser,
    session: DbSession,
    resolved: bool | None = None,
    limit: Limit = 100,
    offset: Offset = 0,
) -> dict:
    """Read an operator's discussion queue across private and published pages."""
    return await docs.comments(
        session, principal, None, resolved, limit, offset, "draft"
    )


@router.post("/pages/{page_id}/comments")
async def add_comment(
    page_id: UUID, body: docs.CommentIn, principal: CurrentUser, session: DbSession
) -> dict:
    """Add a page thread, selected-text comment, or one-level reply."""
    return await docs.add_comment(session, principal, page_id, body)


@router.post("/comments/{comment_id}/resolve", operation_id="resolveDocsComment")
async def resolve_comment(
    comment_id: UUID, body: docs.ResolveIn, principal: CurrentUser, session: DbSession
) -> dict:
    """Resolve or reopen a thread and its replies as an operator."""
    return await docs.resolve_comment(session, principal, comment_id, body)


@router.get("/proposals")
async def list_proposals(
    principal: CurrentUser,
    session: DbSession,
    page_id: UUID | None = None,
    status: Literal["pending", "accepted", "rejected"] | None = None,
    limit: Limit = 100,
    offset: Offset = 0,
) -> dict:
    """Read public suggestions, including private draft suggestions for operators."""
    return await docs.proposals(session, principal, page_id, status, limit, offset)


@router.post("/proposals")
async def add_proposal(
    body: docs.ProposalIn, principal: CurrentUser, session: DbSession
) -> dict:
    """Suggest a block replacement, insertion, or new page without editing drafts."""
    return await docs.add_proposal(session, principal, body)


@router.post("/proposals/{proposal_id}/accept")
async def accept_proposal(
    proposal_id: UUID, body: docs.AcceptIn, principal: CurrentUser, session: DbSession
) -> dict:
    """Accept a pending suggestion into a draft without publishing it."""
    return await docs.accept_proposal(session, principal, proposal_id, body)


@router.post("/proposals/{proposal_id}/reject")
async def reject_proposal(
    proposal_id: UUID, body: docs.RejectIn, principal: CurrentUser, session: DbSession
) -> dict:
    """Reject a pending suggestion as an operator."""
    return await docs.reject_proposal(session, principal, proposal_id, body)


def image_type(data: bytes) -> str:
    """Decode and verify an allowlisted raster image under a bounded pixel budget."""
    allowed = {
        "PNG": "image/png",
        "JPEG": "image/jpeg",
        "WEBP": "image/webp",
        "GIF": "image/gif",
    }
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                content_type = allowed.get(image.format or "")
                if (
                    content_type is None
                    or image.width * image.height > MAX_IMAGE_DECODED_PIXELS
                ):
                    raise HTTPException(
                        422, "image must be PNG, JPEG, WebP or GIF under 25 megapixels"
                    )
                image.verify()
            with Image.open(io.BytesIO(data)) as image:
                decoded_pixels = 0
                for number, frame in enumerate(ImageSequence.Iterator(image), start=1):
                    decoded_pixels += frame.width * frame.height
                    if (
                        number > MAX_IMAGE_FRAMES
                        or decoded_pixels > MAX_IMAGE_DECODED_PIXELS
                    ):
                        raise HTTPException(
                            422,
                            f"images allow at most {MAX_IMAGE_FRAMES} frames and "
                            f"{MAX_IMAGE_DECODED_PIXELS} total decoded pixels",
                        )
                    frame.load()
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        raise HTTPException(422, "invalid or oversized image bytes") from exc
    return content_type


@router.post("/images")
async def upload_image(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    file: Annotated[UploadFile, File()],
) -> dict:
    """Verify at most 8 MB of image bytes and retain their shared-CAS metadata."""
    docs.operator(principal)
    data = await file.read(8 * 1024 * 1024 + 1)
    if not data or len(data) > 8 * 1024 * 1024:
        raise HTTPException(413, "documentation images must be between 1 byte and 8 MB")
    content_type = await asyncio.to_thread(image_type, data)
    stored = await storage.put_bytes(data, content_type=content_type)
    sha = stored.digest.removeprefix("sha256:")
    await docs.write_lock(session)
    if await session.get(DocImage, sha) is None:
        session.add(
            DocImage(
                sha256=sha,
                content_type=content_type,
                size_bytes=len(data),
                created_by=principal.user_id,
            )
        )
    await session.commit()
    return {
        "sha256": sha,
        "url": f"/api/ge/docs/images/{sha}",
        "content_type": content_type,
        "size_bytes": len(data),
    }


def read_image(storage: ObjectStorage, digest: str, size: int) -> bytes:
    """Read a small verified image through the existing CAS reader."""
    with storage.open_reader(digest, expected_size=size) as reader:
        return reader.read()


@router.get("/images/{sha256}")
async def get_image(
    sha256: str, principal: CurrentUser, session: DbSession, storage: Storage
) -> Response:
    """Serve authenticated images only when published content references them."""
    if not re.fullmatch(r"[a-f0-9]{64}", sha256):
        raise HTTPException(404, "documentation image not found")
    image = await session.get(DocImage, sha256)
    if image is None:
        raise HTTPException(404, "documentation image not found")
    if not principal.is_admin:
        published = await session.scalars(
            sa.select(DocRevision.blocks)
            .join(DocPage, DocPage.published_revision_id == DocRevision.id)
            .where(DocRevision.blocks.contains(sha256))
        )
        if not any(
            any(
                b["type"] == "image"
                and b.get("props", {}).get("url") == f"/api/ge/docs/images/{sha256}"
                for b in docs.walk_blocks(json.loads(blocks))
            )
            for blocks in published
        ):
            raise HTTPException(404, "documentation image not found")
    data = await asyncio.to_thread(
        read_image, storage, f"sha256:{sha256}", image.size_bytes
    )
    return Response(
        data,
        media_type=image.content_type,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/seed")
async def seed_pages(principal: CurrentUser, session: DbSession) -> dict:
    """Import only missing checked-in guide slugs as private drafts without
    overwriting."""
    docs.operator(principal)
    await docs.write_lock(session)
    source = json.loads((Path(__file__).parents[1] / "docs_seed.json").read_text())
    current = sa.select(DocRevision.slug, DocRevision.page_id).join(
        DocPage, DocRevision.id == DocPage.revision_id
    )
    published = sa.select(DocRevision.slug, DocRevision.page_id).join(
        DocPublication, DocPublication.revision_id == DocRevision.id
    )
    known: dict[str, UUID] = {
        slug: page_id
        for slug, page_id in await session.execute(current.union(published))
    }
    created = []
    for entry in source:
        if entry["slug"] in known:
            continue
        values = {key: value for key, value in entry.items() if key != "parent_slug"}
        if entry.get("parent_slug"):
            if entry["parent_slug"] not in known:
                raise HTTPException(422, "seed parents must precede child guides")
            values["parent_id"] = known[entry["parent_slug"]]
        body = docs.PageIn.model_validate(values)
        page = DocPage()
        session.add(page)
        await session.flush()
        revision = await docs.append_revision(session, page, body, principal)
        known[entry["slug"]] = page.id
        created.append(docs.page_out(page, revision, "draft"))
    await session.commit()
    return {"created": created, "skipped": len(source) - len(created)}
