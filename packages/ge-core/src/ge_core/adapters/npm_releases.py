"""Turn an npm packument into a harness's stable releases; `row.admits()` is the
only filter, dropping alpha, nightly, preview and per-platform builds."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime

import httpx

from ge_core.harbor.harness_releases import HarnessRelease

__all__ = [
    "NpmRelease",
    "MAX_PACKUMENT_BYTES",
    "fetch_npm_packument",
    "stable_npm_releases",
]

#: A full packument keeps every version's dist block, so `@openai/codex` alone
#: is tens of megabytes, far past the 2MB catalog caps elsewhere.
MAX_PACKUMENT_BYTES = 64 * 1024 * 1024
#: HTTPX's timeout is per read; this bounds the whole download.
FETCH_DEADLINE_SECONDS = 120.0


@dataclass(frozen=True, slots=True)
class NpmRelease:
    version: str
    published_at: datetime
    #: True when npm's `versions[version].deprecated` carries a non-empty message.
    deprecated: bool


async def fetch_npm_packument(package: str, *, http: httpx.AsyncClient) -> object:
    """The raw packument JSON for *package* from the public npm registry."""
    body = bytearray()
    try:
        async with (
            asyncio.timeout(FETCH_DEADLINE_SECONDS),
            http.stream("GET", f"https://registry.npmjs.org/{package}") as response,
        ):
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > MAX_PACKUMENT_BYTES:
                    raise ValueError(f"{package} packument is too large")
                body.extend(chunk)
    except TimeoutError:
        raise ValueError(f"{package} packument download timed out") from None
    except httpx.HTTPError:
        raise ValueError(f"{package} packument is unavailable") from None
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ValueError(f"{package} packument is invalid") from None


def stable_npm_releases(payload: object, *, row: HarnessRelease) -> list[NpmRelease]:
    """*payload*'s versions admitted by *row*'s shape, each with its publish
    time and whether npm currently reports it deprecated."""
    if not isinstance(payload, dict):
        raise ValueError(f"{row.package} packument is invalid")
    versions = payload.get("versions")
    time = payload.get("time")
    if not isinstance(versions, dict) or not isinstance(time, dict):
        raise ValueError(f"{row.package} packument is invalid")
    releases: list[NpmRelease] = []
    for version, meta in versions.items():
        if not isinstance(version, str) or not row.admits(version):
            continue
        # A partial listing would withdraw the damaged version; refuse it whole.
        if not isinstance(meta, dict):
            raise ValueError(f"{row.package} {version} has invalid metadata")
        published = time.get(version)
        try:
            if not isinstance(published, str):
                raise ValueError
            published_at = datetime.fromisoformat(published.replace("Z", "+00:00"))
            if published_at.tzinfo is None:
                raise ValueError
        except ValueError:
            raise ValueError(
                f"{row.package} {version} has no valid publish time"
            ) from None
        # `npm deprecate <pkg>@<v> ""` undeprecates by writing an empty message.
        deprecation = meta.get("deprecated", "")
        if not isinstance(deprecation, str):
            raise ValueError(f"{row.package} {version} has an invalid deprecation")
        releases.append(
            NpmRelease(
                version=version,
                published_at=published_at,
                deprecated=deprecation != "",
            )
        )
    return releases
