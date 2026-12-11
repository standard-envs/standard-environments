"""The responses the harness and MCP source routes share: file previews and downloads,
and the OpenAPI bodies of their file and archive reads."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import HTTPException, Response

from ge_cli_core.harness_package import SourceFiles

_BINARY = {"schema": {"type": "string", "format": "binary"}}
#: OpenAPI success bodies for the source routes, which answer bytes rather than JSON.
ARCHIVE_BODY: dict[int | str, dict[str, Any]] = {
    200: {"content": {"application/gzip": _BINARY}}
}
FILE_BODY: dict[int | str, dict[str, Any]] = {
    200: {
        "content": {
            "text/plain": {"schema": {"type": "string"}},
            "application/octet-stream": _BINARY,
        }
    }
}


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
