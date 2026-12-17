"""The responses the harness and MCP source routes share: file previews and downloads,
and the OpenAPI bodies of their file and archive reads."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote
from uuid import UUID

from fastapi import HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.local_transfer import (
    PAYMENT_REQUIRED,
    LocalTransfer,
    paid_download,
)
from ge_api.services.transfer_metering import MeteredResponse, TransferMeta
from ge_cli_core.harness_package import SourceFiles

_BINARY = {"schema": {"type": "string", "format": "binary"}}
#: OpenAPI success bodies for the source routes, which answer bytes rather than JSON.
ARCHIVE_BODY: dict[int | str, dict[str, Any]] = {
    200: {"content": {"application/gzip": _BINARY}},
    402: PAYMENT_REQUIRED,
}
FILE_BODY: dict[int | str, dict[str, Any]] = {
    200: {
        "content": {
            "text/plain": {"schema": {"type": "string"}},
            "application/octet-stream": _BINARY,
        }
    },
    402: {"description": "The caller's prepaid organization cannot pull raw files"},
}


def _metered(response: Response, transfer: TransferMeta) -> Response:
    """Carry the original attachment headers into the metered buffered response."""
    return MeteredResponse(response.body, headers=response.headers, transfer=transfer)


def archive_response(
    data: bytes, filename: str, transfer: TransferMeta | None
) -> Response:
    """Return a metered archive or the same headers for a HEAD request."""
    response = Response(
        data,
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
    if transfer is not None:
        return _metered(response, transfer)
    response.body = b""
    return response


async def meter_source_file(
    response: Response,
    session: AsyncSession,
    user_id: str,
    classification: LocalTransfer,
    subject_id: str | UUID,
) -> Response:
    """Apply the paid download rule to an authorized raw source attachment."""
    transfer = await paid_download(session, user_id, classification, subject_id)
    return _metered(response, transfer)


def file_response(files: SourceFiles, path: str, raw: bool) -> Response:
    """One stored file: exact bytes as an attachment, or a UTF-8 text preview."""
    if path not in files:
        raise HTTPException(404, "File not found")
    content = files[path]
    if raw:
        filename = quote(path.rsplit("/", 1)[-1], safe="")
        return Response(
            content,
            media_type="application/octet-stream",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": (
                    f"attachment; filename=\"source\"; filename*=UTF-8''{filename}"
                ),
            },
        )
    if len(content) > 1024 * 1024 or b"\x00" in content:
        raise HTTPException(
            422, "File is binary or exceeds 1 MiB; download the archive"
        )
    try:
        content.decode("utf-8")
    except UnicodeError as exc:
        raise HTTPException(422, "File is not UTF-8; download the archive") from exc
    return Response(
        content, media_type="text/plain", headers={"X-Content-Type-Options": "nosniff"}
    )
