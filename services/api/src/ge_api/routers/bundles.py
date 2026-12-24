"""Bundle ingest (SPEC 7 `bundles` service).

One endpoint does the whole flow: parse, store by digest, index one row per
version, run the part of the validity gate that does not cost a metered trial.

**Idempotency is visible in the status code.** A first upload is 201; the same
bytes again is 200 with the same task. That distinction matters because a
contributor retrying a timed-out submit needs to know whether they created a
second version -- and with a content-addressed store, they did not.

The upload is a `.tar.gz` rather than a multi-file form. A bundle is a
directory tree with a Dockerfile, a `tests/` tree, and a solution in it, and
reassembling that from form parts would mean re-implementing tar badly.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from python_multipart.multipart import MultipartParser, parse_options_header

from ge_api.db.tables import Task, ValidityGateResult
from ge_api.deps import Contributor, CoreServices, DbSession, Storage, UploadSlot
from ge_api.schemas import BundleIngestResponse, StartSheetRead, ValidityGateRead
from ge_api.services.bundle_stream import UploadRefused, store_streamed_bundle
from ge_api.services.bundles import (
    BundleError,
    IngestResult,
    TaskIdentityInAuthoring,
    TaskOrgRefused,
    index_prepared_bundle,
    prepare_stored_bundle,
)
from ge_api.services.local_transfer import LocalTransfer, UploadBytes, record_upload
from ge_api.services.private_versions import follow_pushed_version
from ge_api.services.start_sheet import stored_start_sheet
from ge_api.services.task_reads import task_read
from ge_api.services.upload_secrets import check_upload_secrets, member_scan
from ge_api.services.visibility import visible_to
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import MAX_BUNDLE_BYTES, LegacyTarballBundle
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import TooLarge

router = APIRouter(prefix="/bundles", tags=["bundles"])

#: The multipart body the route reads from the raw stream, published unchanged.
STREAMED_BODY_SCHEMAS: dict[str, Any] = {
    "Body_ingest": {
        "properties": {
            "bundle": {
                "contentMediaType": "application/octet-stream",
                "description": "Task bundle as .tar.gz",
                "title": "Bundle",
                "type": "string",
            }
        },
        "required": ["bundle"],
        "title": "Body_ingest",
        "type": "object",
    }
}
#: Room for the multipart envelope (boundaries, part headers) around the bundle.
_MULTIPART_OVERHEAD_BYTES = 64 * 1024
#: The streamed multipart body, as both upload routes publish it.
_BUNDLE_BODY: dict[str, Any] = {
    "requestBody": {
        "content": {
            "multipart/form-data": {
                "schema": {"$ref": "#/components/schemas/Body_ingest"}
            }
        },
        "required": True,
    }
}


@router.post(
    "",
    response_model=BundleIngestResponse,
    status_code=status.HTTP_201_CREATED,
    openapi_extra=_BUNDLE_BODY,
    responses={
        409: {
            "description": "Task identity has an open new-task draft",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {"detail": {"type": "string"}},
                        "required": ["detail"],
                    }
                }
            },
        },
        422: {
            "description": "Validation Error",
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/HTTPValidationError"}
                }
            },
        },
    },
    summary="Ingest a task bundle",
)
async def ingest(
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    request: Request,
    response: Response,
    services: CoreServices,
    _slot: UploadSlot,
    allow: Annotated[
        list[str] | None, Query(description="Repeatable path glob, as se push --allow")
    ] = None,
) -> BundleIngestResponse:
    """Store a bundle file by file and index it under Harbor's per-file digest; a file
    that looks like a credential refuses it unless an `allow` glob names its path."""
    key_prefix = services.settings.identity.api_key_prefix
    body = UploadBytes()
    with ingest_refusals():
        streamed = await store_streamed_bundle(
            storage,
            body.count(_bundle_part(request, max_bytes=MAX_BUNDLE_BYTES)),
            member_scan=member_scan(key_prefix, allow or ()),
        )
        await check_upload_secrets(storage, streamed, allow=allow or ())
        prepared = await prepare_stored_bundle(
            storage, streamed.manifest.digest, unpacked_bytes=streamed.unpacked_bytes
        )
        result = await index_prepared_bundle(session, principal, prepared)
        if result.created:
            await follow_pushed_version(session, principal, result.task)
    await record_upload(
        session,
        principal.user_id,
        LocalTransfer.TASK_PUSH,
        result.task.task_id,
        body.received,
    )
    if not result.created:
        response.status_code = status.HTTP_200_OK
    return await ingest_response(session, result, principal, storage)


async def ingest_response(
    session: DbSession,
    result: IngestResult,
    principal: Principal,
    storage: ObjectStorage,
) -> BundleIngestResponse:
    """What an ingest answers with, for an upload of either shape."""
    task = await task_read(session, result.task, principal=principal)
    # Commit first: a failed sheet query would turn the request's commit into rollback.
    await session.commit()
    return BundleIngestResponse(
        task=task,
        digest=result.digest,
        archive_digest=result.archive_digest,
        size_bytes=result.size_bytes,
        created=result.created,
        validity_gate=ValidityGateRead.model_validate(result.gate),
        start_sheet=await stored_start_sheet(
            session, principal.user_id, storage, result.archive_digest
        ),
    )


@router.post(
    "/start-sheet",
    response_model=StartSheetRead,
    openapi_extra=_BUNDLE_BODY,
    summary="The start sheet of task files that are not uploaded",
)
async def unsent_start_sheet(
    principal: Contributor,
    session: DbSession,
    request: Request,
    _slot: UploadSlot,
) -> StartSheetRead:
    """Read a `.tar.gz` under an upload's own limits and path checks, and keep none
    of it: the files live in a temporary folder until the answer is built."""
    with ingest_refusals(), TemporaryDirectory(prefix="ge-start-sheet-") as held:
        storage = LocalFileStorage(Path(held))
        streamed = await store_streamed_bundle(
            storage, _bundle_part(request, max_bytes=MAX_BUNDLE_BYTES)
        )
        lines = await stored_start_sheet(
            session, principal.user_id, storage, streamed.manifest.digest
        )
    return StartSheetRead(lines=lines)


@contextmanager
def ingest_refusals() -> Iterator[None]:
    """An ingest's refusals as the HTTP errors `POST /bundles` answers with."""
    try:
        yield
    except _UploadTooLarge as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)
        ) from exc
    except _MissingBundlePart as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=[
                {
                    "type": "missing",
                    "loc": ["body", "bundle"],
                    "msg": "Field required",
                    "input": None,
                }
            ],
        ) from exc
    except _EmptyUpload as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="empty upload"
        ) from exc
    except TaskOrgRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except TaskIdentityInAuthoring as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="task identity is unavailable for immutable ingest",
        ) from exc
    except (UploadRefused, BundleError, LegacyTarballBundle, TooLarge) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc


class _UploadTooLarge(ValueError):
    """The request body passed `MAX_BUNDLE_BYTES`."""


class _EmptyUpload(ValueError):
    """The `bundle` part had no bytes."""


class _MissingBundlePart(ValueError):
    """The body was not multipart or had no `bundle` part (FastAPI's field 422)."""


@dataclass
class _PartState:
    """The multipart part being parsed: its name and headers so far."""

    name: bytes = b""
    header_name: bytes = b""
    header_value: bytes = b""
    headers: dict[bytes, bytes] = field(default_factory=dict)


async def _bundle_part(request: Request, *, max_bytes: int) -> AsyncIterator[bytes]:
    """The bytes of the multipart `bundle` part, yielded as the body arrives;
    the compressed size is enforced on the wire, before the body ends."""
    content_type, options = parse_options_header(request.headers.get("content-type"))
    boundary = options.get(b"boundary")
    if content_type != b"multipart/form-data" or not boundary:
        raise _MissingBundlePart("upload must be multipart/form-data")
    pending: list[bytes] = []
    part = _PartState()
    seen: list[bool] = []

    def on_part_begin() -> None:
        """Start a new part."""
        part.name, part.headers = b"", {}

    def on_header_field(data: bytes, start: int, end: int) -> None:
        """Collect a header name."""
        part.header_name += data[start:end]

    def on_header_value(data: bytes, start: int, end: int) -> None:
        """Collect a header value."""
        part.header_value += data[start:end]

    def on_header_end() -> None:
        """Record the finished header."""
        part.headers[part.header_name.lower()] = part.header_value
        part.header_name, part.header_value = b"", b""

    def on_headers_finished() -> None:
        """Name the part from its Content-Disposition."""
        disposition = part.headers.get(b"content-disposition", b"")
        part.name = parse_options_header(disposition)[1].get(b"name", b"")
        if part.name == b"bundle":
            seen.append(True)

    def on_part_data(data: bytes, start: int, end: int) -> None:
        """Queue the bundle part's bytes."""
        if part.name == b"bundle":
            pending.append(data[start:end])

    parser = MultipartParser(
        boundary,
        {
            "on_part_begin": on_part_begin,
            "on_header_field": on_header_field,
            "on_header_value": on_header_value,
            "on_header_end": on_header_end,
            "on_headers_finished": on_headers_finished,
            "on_part_data": on_part_data,
        },
    )
    received = 0
    sent = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > max_bytes + _MULTIPART_OVERHEAD_BYTES:
            raise _UploadTooLarge(f"bundle exceeds {max_bytes} bytes")
        parser.write(chunk)
        while pending:
            data = pending.pop(0)
            sent += len(data)
            if sent > max_bytes:
                raise _UploadTooLarge(f"bundle exceeds {max_bytes} bytes")
            yield data
    parser.finalize()
    for data in pending:
        sent += len(data)
        yield data
    if not seen:
        raise _MissingBundlePart("no bundle part")
    if sent == 0:
        raise _EmptyUpload("empty upload")


@router.get(
    "/{digest}",
    response_model=BundleIngestResponse,
    summary="Look up a bundle by digest",
)
async def get_bundle(
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    digest: str,
) -> BundleIngestResponse:
    """Resolve Harbor's content digest to the task version it indexes.

    The reverse of ingest, and the reason the digest is the identity: given the
    `task.digest` from any trial's `lock.json`, anywhere, this says what was
    run. Not `task_checksum` -- that is Harbor's deprecated dirhash and lives in
    a different hash space (see `services.bundles`).

    **Visibility-filtered, and it was not before D17.** This route returns a
    full `TaskRead`, so without the predicate it handed anyone holding a digest
    the metadata of any private draft in the system -- a read path outside
    `routers/tasks.py` that every route-level check in that file did nothing
    about. It is the reason the leak canary enumerates response models across
    the whole app rather than reading one router.

    A digest is not a capability. Knowing one is evidence you ran the task, not
    permission to read its index row, and the 404 does not distinguish "no such
    bundle" from "not yours" for the same reason `get_task` does not.
    """
    task = await session.scalar(
        sa.select(Task).where(Task.digest == digest, visible_to(principal))
    )
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no bundle {digest}"
        )
    gate = await session.get(ValidityGateResult, task.task_id)
    # Existence is checked against the storage *address*, not the identity:
    # `digest` is Harbor's content hash and names no object in the bucket.
    if task.archive_digest and not await storage.exists(task.archive_digest):
        # Indexed but not stored: the row and the blob have diverged, which is
        # a real incident rather than a 404 -- the task is unrunnable and
        # somebody needs to know why.
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"bundle {digest} is indexed but missing from object storage",
        )
    return BundleIngestResponse(
        task=await task_read(session, task, principal=principal),
        digest=digest,
        archive_digest=task.archive_digest,
        size_bytes=0,
        created=False,
        validity_gate=ValidityGateRead.model_validate(gate),
    )
