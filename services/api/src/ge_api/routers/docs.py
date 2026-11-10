"""Authenticated documentation, operator drafts, and revision-bound collaboration."""

import asyncio
import io
import re
from collections.abc import Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import (
    APIRouter,
    File,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from PIL import Image, ImageSequence, UnidentifiedImageError
from starlette.types import Receive, Scope, Send

from ge_api.db.tables.docs import DocImage
from ge_api.deps import CurrentUser, DbSession, Storage, get_current_user, upload_slot
from ge_api.services import docs_comments as comments
from ge_api.services import docs_content as content
from ge_api.services import docs_pages as docs
from ge_api.services import docs_proposals as proposals
from ge_api.services import docs_seed
from ge_api.services.bundle_stream import stream_into
from ge_api.services.docs_responses import (
    HistoryCollection,
    PageCollection,
    PageSnapshot,
)
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import CorruptObject

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_REQUEST_BYTES = MAX_IMAGE_BYTES + 64 * 1024
MAX_JSON_REQUEST_BYTES = 2 * 1024 * 1024
VIDEO_CHUNK_BYTES = 1024 * 1024
#: Header bytes that name each accepted video container.
VIDEO_HEAD_BYTES = 12
VIDEO_TYPES = ("video/mp4", "video/webm")


class DocsRoute(APIRoute):
    """Bound write bodies before FastAPI parses or spools them."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Count writes and admit image uploads before body parsing."""
        handler = super().get_route_handler()
        image_upload = self.path == "/docs/images" and "POST" in (self.methods or set())
        video_upload = self.path == "/docs/videos" and "POST" in (self.methods or set())

        async def bounded(request: Request) -> Response:
            """Count actual streamed bytes even without a truthful length header."""

            async def consume() -> Response:
                """Limit request bytes before handing them to FastAPI."""
                if not image_upload and request.method not in {"POST", "PUT", "PATCH"}:
                    return await handler(request)
                limit = (
                    MAX_IMAGE_REQUEST_BYTES if image_upload else MAX_JSON_REQUEST_BYTES
                )
                declared = request.headers.get("content-length", "")
                significant = declared.lstrip("0") if declared.isdecimal() else ""
                maximum = str(limit)
                if len(significant) > len(maximum) or (
                    len(significant) == len(maximum) and significant > maximum
                ):
                    raise HTTPException(413, "documentation request is too large")
                body = bytearray()
                async for chunk in request.stream():
                    if len(body) + len(chunk) > limit:
                        raise HTTPException(413, "documentation request is too large")
                    body.extend(chunk)
                request._body = bytes(body)
                return await handler(request)

            try:
                if video_upload:
                    principal = await get_current_user(request)
                    docs.operator(principal)
                    async with asynccontextmanager(upload_slot)(principal):
                        return await handler(request)
                if not image_upload:
                    return await consume()
                principal = await get_current_user(request)
                docs.operator(principal)
                async with asynccontextmanager(upload_slot)(principal):
                    return await consume()
            except RequestValidationError as exc:
                errors = [
                    {
                        key: value
                        for key, value in error.items()
                        if key in {"type", "loc", "msg"}
                    }
                    for error in exc.errors()
                ]
                return JSONResponse(status_code=422, content={"detail": errors})

        return bounded


router = APIRouter(
    prefix="/docs",
    tags=["docs"],
    route_class=DocsRoute,
)
MAX_IMAGE_FRAMES = 100
MAX_IMAGE_DECODED_PIXELS = 25_000_000
IMAGE_RESPONSE_CHUNK_BYTES = 64 * 1024
IMAGE_RESPONSE_DEADLINE_SECONDS = 30
MAX_IMAGE_READS_PER_PRINCIPAL = 2
IMAGE_TYPES = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "WEBP": "image/webp",
    "GIF": "image/gif",
}

Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=2**63 - 1)]


@router.get("/pages", response_model=PageCollection, response_model_exclude_unset=True)
async def list_pages(
    principal: CurrentUser,
    session: DbSession,
    view: content.View = "published",
    limit: Limit = 100,
    offset: Offset = 0,
) -> dict:
    """List the selected audience's pages with bounded pagination."""
    return await docs.pages(session, principal, view, limit, offset)


@router.get(
    "/pages/by-id/{page_id}",
    response_model=PageSnapshot,
    response_model_exclude_unset=True,
)
async def get_page_by_id(
    page_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    view: content.View = "published",
) -> dict:
    """Resolve stable page identity even after another operator changes its slug."""
    docs.check_view(principal, view)
    page, revision = await docs.page_revision(session, page_id, view)
    return docs.page_out(page, revision, view)


@router.get(
    "/pages/{slug}", response_model=PageSnapshot, response_model_exclude_unset=True
)
async def get_page(
    slug: str,
    principal: CurrentUser,
    session: DbSession,
    view: content.View = "published",
) -> dict:
    """Read one published page, or an operator's private draft."""
    return await docs.read_page(session, principal, slug, view)


@router.post("/pages", response_model=PageSnapshot, response_model_exclude_unset=True)
async def create_page(
    body: content.PageIn, principal: CurrentUser, session: DbSession
) -> dict:
    """Create a private page draft as an Admin or Dev."""
    return await docs.create_page(session, principal, body)


@router.put(
    "/pages/{page_id}", response_model=PageSnapshot, response_model_exclude_unset=True
)
async def edit_page(
    page_id: UUID, body: content.PageEdit, principal: CurrentUser, session: DbSession
) -> dict:
    """Save a complete draft only against the editor's expected revision."""
    return await docs.edit_page(session, principal, page_id, body)


@router.post(
    "/pages/{page_id}/publish",
    response_model=PageSnapshot,
    response_model_exclude_unset=True,
)
async def publish_page(
    page_id: UUID, body: content.Expected, principal: CurrentUser, session: DbSession
) -> dict:
    """Publish the selected current draft in a separate operator action."""
    return await docs.publish_page(session, principal, page_id, body)


@router.get("/pages/{page_id}/history", response_model=HistoryCollection)
async def page_history(
    page_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    limit: Limit = 100,
    offset: Offset = 0,
) -> dict:
    """Read bounded immutable revision history as an operator."""
    return await docs.history(session, principal, page_id, limit, offset)


@router.post(
    "/pages/{page_id}/restore",
    response_model=PageSnapshot,
    response_model_exclude_unset=True,
)
async def restore_page(
    page_id: UUID, body: content.RestoreIn, principal: CurrentUser, session: DbSession
) -> dict:
    """Restore earlier content into a fresh private draft revision."""
    return await docs.restore(session, principal, page_id, body)


@router.get("/search", response_model=PageCollection, response_model_exclude_unset=True)
async def search(
    principal: CurrentUser,
    session: DbSession,
    q: Annotated[str, Query(min_length=2, max_length=200)],
    view: content.View = "published",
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
    view: content.View = "published",
    limit: Limit = 100,
    offset: Offset = 0,
) -> dict:
    """Read revision-bound discussions with conservative earlier-text anchors."""
    return await comments.comments(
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
    return await comments.comments(
        session, principal, None, resolved, limit, offset, "draft"
    )


@router.post("/pages/{page_id}/comments")
async def add_comment(
    page_id: UUID,
    body: content.CommentIn,
    principal: CurrentUser,
    session: DbSession,
    view: content.View | None = None,
) -> dict:
    """Add a page thread, selected-text comment, or one-level reply."""
    return await comments.add_comment(session, principal, page_id, body, view)


@router.post("/comments/{comment_id}/resolve", operation_id="resolveDocsComment")
async def resolve_comment(
    comment_id: UUID,
    body: content.ResolveIn,
    principal: CurrentUser,
    session: DbSession,
) -> dict:
    """Resolve or reopen a thread and its replies as an operator."""
    return await comments.resolve_comment(session, principal, comment_id, body)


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
    return await proposals.proposals(session, principal, page_id, status, limit, offset)


@router.post(
    "/proposals",
    responses={
        429: {
            "description": (
                f"At most {proposals.MAX_PENDING_PER_AUTHOR} pending proposals and "
                f"{proposals.MAX_DAILY_PER_AUTHOR} submissions per rolling 24 hours "
                "are allowed per author."
            )
        }
    },
)
async def add_proposal(
    body: content.ProposalIn,
    principal: CurrentUser,
    session: DbSession,
    view: content.View | None = None,
) -> dict:
    """Public suggestions require published images; unpublishing revokes access."""
    return await proposals.add_proposal(session, principal, body, view)


@router.post("/proposals/{proposal_id}/accept")
async def accept_proposal(
    proposal_id: UUID,
    body: content.AcceptIn,
    principal: CurrentUser,
    session: DbSession,
) -> dict:
    """Accept a pending suggestion into a draft without publishing it."""
    return await proposals.accept_proposal(session, principal, proposal_id, body)


@router.post("/proposals/{proposal_id}/reject")
async def reject_proposal(
    proposal_id: UUID,
    body: content.RejectIn,
    principal: CurrentUser,
    session: DbSession,
) -> dict:
    """Reject a pending suggestion as an operator."""
    return await proposals.reject_proposal(session, principal, proposal_id, body)


# Asset routes use shared CAS and upload admission.
def image_type(data: bytes) -> str:
    """Decode and verify an allowlisted raster image under a bounded pixel budget."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            content_type = IMAGE_TYPES.get(image.format or "")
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
    data = await file.read(MAX_IMAGE_BYTES + 1)
    if not data or len(data) > MAX_IMAGE_BYTES:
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


class BoundedImageResponse(Response):
    """Hold image admission through storage and backpressured response delivery."""

    def __init__(
        self,
        slots: asyncio.Semaphore,
        storage: ObjectStorage,
        digest: str,
        size: int,
        media_type: str,
        readers: dict[str, int] | None = None,
        user_id: str = "",
    ) -> None:
        """Keep authorized metadata until the bounded response is served."""
        super().__init__(
            b"", media_type=media_type, headers={"X-Content-Type-Options": "nosniff"}
        )
        self._readers, self._user_id = readers, user_id
        self._slots, self._storage, self._digest, self._size = (
            slots,
            storage,
            digest,
            size,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send bounded chunks and release only after delivery or the worker ends."""
        if self._slots.locked() or (
            self._readers is not None
            and self._readers.get(self._user_id, 0) >= MAX_IMAGE_READS_PER_PRINCIPAL
        ):
            async with asyncio.timeout(IMAGE_RESPONSE_DEADLINE_SECONDS):
                await Response(status_code=429, headers={"Retry-After": "1"})(
                    scope, receive, send
                )
            return
        await self._slots.acquire()
        if self._readers is not None:
            self._readers[self._user_id] = self._readers.get(self._user_id, 0) + 1
        task: asyncio.Task[bytes] | None = None

        def release_slot() -> None:
            """Release global and principal admission exactly once."""
            if self._readers is not None:
                remaining = self._readers[self._user_id] - 1
                if remaining:
                    self._readers[self._user_id] = remaining
                else:
                    del self._readers[self._user_id]
            self._slots.release()

        def release(finished: asyncio.Task[bytes]) -> None:
            """Return admission when any surviving storage worker has stopped."""
            if not finished.cancelled():
                finished.exception()
            release_slot()

        try:
            task = asyncio.create_task(
                asyncio.to_thread(read_image, self._storage, self._digest, self._size)
            )
            data = await asyncio.shield(task)
            self.headers["content-length"] = str(len(data))
            async with asyncio.timeout(IMAGE_RESPONSE_DEADLINE_SECONDS):
                await send(
                    {
                        "type": "http.response.start",
                        "status": self.status_code,
                        "headers": self.raw_headers,
                    }
                )
                for offset in range(0, len(data), IMAGE_RESPONSE_CHUNK_BYTES):
                    await send(
                        {
                            "type": "http.response.body",
                            "body": data[offset : offset + IMAGE_RESPONSE_CHUNK_BYTES],
                            "more_body": True,
                        }
                    )
                await send(
                    {"type": "http.response.body", "body": b"", "more_body": False}
                )
            if self.background is not None:
                await self.background()
        finally:
            if task is None:
                release_slot()
            elif task.done():
                release(task)
            else:
                task.add_done_callback(release)


@router.get(
    "/images/{sha256}",
    response_class=Response,
    responses={
        200: {
            "description": "The requested image bytes",
            "content": {
                mime: {"schema": {"type": "string", "format": "binary"}}
                for mime in IMAGE_TYPES.values()
            },
        },
        429: {
            "description": "Image read capacity is temporarily exhausted",
            "headers": {
                "Retry-After": {
                    "schema": {"type": "string"},
                    "description": "Seconds until retry",
                }
            },
        },
    },
)
async def get_image(
    sha256: str,
    request: Request,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
) -> Response:
    """Serve authenticated images only when published content references them."""
    if not re.fullmatch(r"[a-f0-9]{64}", sha256):
        raise HTTPException(404, "documentation image not found")
    image = await session.get(DocImage, sha256)
    if image is None:
        raise HTTPException(404, "documentation image not found")
    if image.content_type not in IMAGE_TYPES.values():
        raise HTTPException(404, "documentation image not found")
    if not principal.is_admin and sha256 not in await docs.published_media_digests(
        session, {sha256}
    ):
        raise HTTPException(404, "documentation image not found")
    image_size, media_type = image.size_bytes, image.content_type
    await session.close()
    slots = getattr(request.app.state, "docs_image_read_slots", None)
    if slots is None:
        slots = request.app.state.docs_image_read_slots = asyncio.Semaphore(4)
    readers = getattr(request.app.state, "docs_image_readers", None)
    if readers is None:
        readers = request.app.state.docs_image_readers = {}
    return BoundedImageResponse(
        slots,
        storage,
        f"sha256:{sha256}",
        image_size,
        media_type,
        readers,
        principal.user_id,
    )


def video_type(head: bytes) -> str | None:
    """The media type an MP4 `ftyp` box or a WebM EBML header names, else None."""
    # Any ISO-BMFF brand passes (review finding: HEIC or M4A too): only operators upload
    # here, the editor sends only `video/*` files, so a brand list would catch nothing.
    if len(head) >= VIDEO_HEAD_BYTES and head[4:8] == b"ftyp":
        return "video/mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    return None


@router.post("/videos")
async def upload_video(
    request: Request,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    size: Annotated[int, Query(gt=0)],
) -> dict:
    """Stream an MP4 or WebM body of *size* bytes into the shared CAS without holding
    it whole; the web bridge forwards it chunked, so the query carries the size."""
    # No size cap (review finding): the principal chose none for videos (docs video
    # plan, 2026-11-10); the body streams to the CAS, so size costs only storage.
    docs.operator(principal)
    chunks = request.stream()
    head = b""
    async for chunk in chunks:
        head += chunk
        if len(head) >= VIDEO_HEAD_BYTES:
            break
    content_type = video_type(head)
    if content_type is None:
        raise HTTPException(422, "documentation videos must be MP4 or WebM")
    received = 0

    def counted(chunk: bytes) -> bytes:
        """*chunk*, refused once the body runs past its declared size."""
        nonlocal received
        received += len(chunk)
        if received > size:
            raise HTTPException(422, "video is longer than its declared size")
        return chunk

    async def body() -> Any:
        """The body as sent, every chunk counted against its declared size."""
        yield counted(head)
        async for chunk in chunks:
            yield counted(chunk)

    # A body past `size` can leave its first `size` bytes stored (review finding), as
    # `stream_into` ends the reader cleanly when the producer raises. Only a hand-made
    # request does that (the editor sends `file.size`), the object gets no row so
    # nothing reads it, and the fix belongs in `stream_into`, shared with bundles.
    try:
        stored = await stream_into(
            lambda reader: storage.put_stream(
                reader, size=size, content_type=content_type
            ),
            body(),
        )
    except CorruptObject as exc:
        raise HTTPException(422, "video is shorter than its declared size") from exc
    sha = stored.digest.removeprefix("sha256:")
    await docs.write_lock(session)
    if await session.get(DocImage, sha) is None:
        session.add(
            DocImage(
                sha256=sha,
                content_type=content_type,
                size_bytes=size,
                created_by=principal.user_id,
            )
        )
    await session.commit()
    return {
        "sha256": sha,
        "url": f"/api/ge/docs/videos/{sha}",
        "content_type": content_type,
        "size_bytes": size,
    }


def byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    """The inclusive byte span a single `bytes=` Range header asks for, or None
    without one; raises 416 when that span lies outside the video."""
    # Past 19 digits a position exceeds any stored size, and `int()` refuses past 4,300,
    # so such a header is ignored as unparsable and the whole video is served.
    match = re.fullmatch(r"bytes=(\d{0,19})-(\d{0,19})", (header or "").strip())
    if match is None or match.group(1) == match.group(2) == "":
        return None
    first, last = match.groups()
    if first == "":
        start, end = max(size - int(last), 0), size - 1
    else:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
    if start > end or start >= size:
        raise HTTPException(
            416, "range not satisfiable", headers={"Content-Range": f"bytes */{size}"}
        )
    return start, end


@router.get(
    "/videos/{sha256}",
    response_class=Response,
    responses={
        200: {
            "description": "The requested video bytes",
            "content": {
                mime: {"schema": {"type": "string", "format": "binary"}}
                for mime in VIDEO_TYPES
            },
        },
        206: {"description": "The requested byte range of the video"},
        416: {"description": "The requested range lies outside the video"},
    },
)
async def get_video(
    sha256: str,
    request: Request,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
) -> Response:
    """Serve a video that readable content references, in byte ranges for seeking."""
    # Outside the image read slots and deadline (review finding): the approved plan
    # exempts playback, which they would stop. Each 1 MiB read ends before it is sent.
    if not re.fullmatch(r"[a-f0-9]{64}", sha256):
        raise HTTPException(404, "documentation video not found")
    video = await session.get(DocImage, sha256)
    if video is None or video.content_type not in VIDEO_TYPES:
        raise HTTPException(404, "documentation video not found")
    if not principal.is_admin and sha256 not in await docs.published_media_digests(
        session, {sha256}
    ):
        raise HTTPException(404, "documentation video not found")
    size, media_type = video.size_bytes, video.content_type
    await session.close()
    span = byte_range(request.headers.get("range"), size)
    start, end = span or (0, size - 1)
    digest = f"sha256:{sha256}"

    async def chunks() -> Any:
        """The span's bytes, read from storage `VIDEO_CHUNK_BYTES` at a time."""
        offset = start
        while offset <= end:
            stop = min(end, offset + VIDEO_CHUNK_BYTES - 1)
            yield await asyncio.to_thread(storage.read_range, digest, offset, stop)
            offset = stop + 1

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
        "X-Content-Type-Options": "nosniff",
    }
    if span is not None:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(
        chunks(),
        status_code=206 if span else 200,
        media_type=media_type,
        headers=headers,
    )


@router.post("/seed")
async def seed_pages(
    principal: CurrentUser, session: DbSession, storage: Storage
) -> dict:
    """Import checked-in guides as private drafts without replacing existing pages."""
    return await docs_seed.import_guides(session, principal, storage)


@router.post("/seed/update")
async def update_seed_pages(
    body: content.SeedUpdate,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
) -> dict:
    """Bring every checked-in guide's draft to its file, publishing on request."""
    return await docs_seed.update_guides(
        session, principal, storage, publish=body.publish
    )
