"""Turn a release channel's pointer file into a harness's stable release: the one
version it names, dated by when the pointer last moved (`Last-Modified`)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from ge_core.harbor.harness_releases import CatalogRelease, HarnessRelease

__all__ = ["fetch_channel_pointer", "stable_channel_releases"]

#: 2026-11-17: `https://cursor.com/install` was 6333 bytes. Twice that still
#: names one version; a longer pointer is refused.
_MAX_CHANNEL_BYTES = 6333 * 2
_CALENDAR_PREFIX = re.compile(r"^(\d{4})\.(\d{2})\.(\d{2})(?:-|$)")


async def fetch_channel_pointer(package: str, *, http: httpx.AsyncClient) -> object:
    """The pointer at URL *package*: its text and its `Last-Modified` header, read no
    further than the longest admissible version."""
    body = bytearray()
    try:
        async with http.stream("GET", package) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > _MAX_CHANNEL_BYTES:
                    raise ValueError(f"{package} names no admissible release")
            modified = response.headers.get("last-modified")
    except httpx.HTTPError:
        raise ValueError(f"{package} is unavailable") from None
    return {"text": body.decode("utf-8", "replace"), "last_modified": modified}


def _one_version(text: str, row: HarnessRelease) -> str:
    """The one version *text* names: the whole pointer, or the only admitted token."""
    stripped = text.strip()
    if row.admits(stripped):
        return stripped
    # Only a script row is searched. A plain pointer that is not the version is
    # refused whole, so one semver in an error page is not a release.
    if not row.embeds_version:
        raise ValueError(f"{row.package} names no admissible release")
    shape = row.version_shape.removeprefix("^").removesuffix("$")
    # The match must be a whole token. A suffix such as `-preview` is not a release.
    token = rf"(?<![A-Za-z0-9._+-])(?:{shape})(?![A-Za-z0-9._+-])"
    found = {
        match.group(0)
        for match in re.finditer(token, text)
        if row.admits(match.group(0))
    }
    if len(found) != 1:
        raise ValueError(f"{row.package} names no admissible release")
    return next(iter(found))


def _published_at(version: str, modified: object, package: str) -> datetime:
    """When *version* was published: its leading date, else `Last-Modified`."""
    match = _CALENDAR_PREFIX.match(version)
    if match is not None:
        try:
            return datetime(int(match[1]), int(match[2]), int(match[3]), tzinfo=UTC)
        except ValueError:
            raise ValueError(f"{package} has no valid Last-Modified time") from None
    if isinstance(modified, str):
        try:
            published = parsedate_to_datetime(modified)
        except (TypeError, ValueError):
            raise ValueError(f"{package} has no valid Last-Modified time") from None
        if published.tzinfo is None:
            raise ValueError(f"{package} has no valid Last-Modified time")
        return published
    raise ValueError(f"{package} has no valid Last-Modified time")


def stable_channel_releases(
    payload: object, *, row: HarnessRelease
) -> list[CatalogRelease]:
    """The release *payload* names, when *row* admits it; anything else is refused so
    a damaged pointer never reads as a release."""
    pointer: dict[str, Any] = payload if isinstance(payload, dict) else {}
    text, modified = pointer.get("text"), pointer.get("last_modified")
    if not isinstance(text, str):
        raise ValueError(f"{row.package} names no admissible release")
    version = _one_version(text, row)
    published_at = _published_at(version, modified, row.package)
    return [
        CatalogRelease(version=version, published_at=published_at, deprecated=False)
    ]
