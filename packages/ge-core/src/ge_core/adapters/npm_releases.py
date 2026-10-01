"""Turn an npm packument into a harness's stable releases; `row.admits()` is the
only filter, dropping alpha, nightly, preview and per-platform builds."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
from datetime import datetime
from typing import Any

import httpx

from ge_core.harbor.harness_releases import CatalogRelease, HarnessRelease

__all__ = [
    "MAX_PACKUMENT_BYTES",
    "fetch_npm_packument",
    "stable_npm_releases",
]

#: A full packument keeps every version's dist block, so `@openai/codex` alone
#: is tens of megabytes, far past the 2MB catalog caps elsewhere.
MAX_PACKUMENT_BYTES = 64 * 1024 * 1024
#: HTTPX's timeout is per read; this bounds the whole download.
FETCH_DEADLINE_SECONDS = 120.0
_INTEGRITY_HEX_LENGTHS = {"sha512": 128, "sha256": 64}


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


def _platform_artifact(
    versions: dict[str, Any], version: str, *, row: HarnessRelease
) -> dict[str, str] | None:
    """The linux build `<version><suffix>` as `{url, digest, member}`; None when the
    row has no npm recipe or the release predates per-platform builds."""
    recipe = row.artifact
    if recipe is None or recipe.npm_platform_suffix is None:
        return None
    build = versions.get(f"{version}{recipe.npm_platform_suffix}")
    if build is None:
        return None
    dist = build.get("dist") if isinstance(build, dict) else None
    url = dist.get("tarball") if isinstance(dist, dict) else None
    integrity = dist.get("integrity") if isinstance(dist, dict) else None
    algo, _, encoded = (
        integrity.partition("-") if isinstance(integrity, str) else ("", "", "")
    )
    try:
        hexdigest = base64.b64decode(encoded, validate=True).hex()
    except (binascii.Error, ValueError):
        hexdigest = ""
    if (
        not isinstance(url, str)
        or not url.startswith("https://")
        or len(hexdigest) != _INTEGRITY_HEX_LENGTHS.get(algo, -1)
    ):
        raise ValueError(f"{row.package} {version} has an invalid linux build")
    return {"url": url, "digest": f"{algo}:{hexdigest}", "member": recipe.member}


def stable_npm_releases(
    payload: object, *, row: HarnessRelease
) -> list[CatalogRelease]:
    """*payload*'s versions admitted by *row*'s shape, each with its publish
    time, whether npm currently reports it deprecated, and its linux build."""
    if not isinstance(payload, dict):
        raise ValueError(f"{row.package} packument is invalid")
    versions = payload.get("versions")
    time = payload.get("time")
    if not isinstance(versions, dict) or not isinstance(time, dict):
        raise ValueError(f"{row.package} packument is invalid")
    releases: list[CatalogRelease] = []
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
            CatalogRelease(
                version=version,
                published_at=published_at,
                deprecated=deprecation != "",
                artifact=_platform_artifact(versions, version, row=row),
            )
        )
    return releases
