"""Turn a release channel's pointer file into a harness's stable release: the one
version it names, dated by when the pointer last moved (`Last-Modified`)."""

from __future__ import annotations

from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from ge_core.harbor.harness_releases import (
    MAX_VERSION_CHARS,
    CatalogRelease,
    HarnessRelease,
)

__all__ = ["fetch_channel_pointer", "stable_channel_releases"]

#: A longer pointer names no admissible version: the longest one plus its newline.
_MAX_POINTER_BYTES = MAX_VERSION_CHARS + 2


async def fetch_channel_pointer(package: str, *, http: httpx.AsyncClient) -> object:
    """The pointer at URL *package*: its text and its `Last-Modified` header, read no
    further than the longest admissible version."""
    body = bytearray()
    try:
        async with http.stream("GET", package) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > _MAX_POINTER_BYTES:
                    raise ValueError(f"{package} names no admissible release")
            modified = response.headers.get("last-modified")
    except httpx.HTTPError:
        raise ValueError(f"{package} is unavailable") from None
    return {"text": body.decode("utf-8", "replace"), "last_modified": modified}


def stable_channel_releases(
    payload: object, *, row: HarnessRelease
) -> list[CatalogRelease]:
    """The release *payload* names, when *row* admits it; anything else is refused so
    a damaged pointer never reads as a release."""
    pointer: dict[str, Any] = payload if isinstance(payload, dict) else {}
    text, modified = pointer.get("text"), pointer.get("last_modified")
    version = text.strip() if isinstance(text, str) else ""
    if not row.admits(version):
        raise ValueError(f"{row.package} names no admissible release")
    try:
        if not isinstance(modified, str):
            raise ValueError
        published_at = parsedate_to_datetime(modified)
        if published_at.tzinfo is None:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError(f"{row.package} has no valid Last-Modified time") from None
    return [
        CatalogRelease(version=version, published_at=published_at, deprecated=False)
    ]
