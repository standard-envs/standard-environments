"""Turn a GitHub repository's releases into a harness's stable releases, each with
its linux assets' sha256 digests; `row.admits()` filters the tags."""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime
from typing import Any

import httpx

from ge_core.harbor.harness_releases import (
    LISTING_PLATFORM,
    CatalogRelease,
    HarnessRelease,
)

__all__ = ["fetch_github_releases", "stable_github_releases"]

_PER_PAGE = 100
#: 57 releases fit one page today (2026-10-01); this bounds a runaway listing.
MAX_PAGES = 20
MAX_PAGE_BYTES = 8 * 1024 * 1024
FETCH_DEADLINE_SECONDS = 120.0
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")


def _headers() -> dict[str, str]:
    """GitHub's JSON type, plus an image build's token (anonymous calls share 60 an hour
    per address); never GH_TOKEN, which `gh` also hands to git's clones."""
    token = os.environ.get("GE_RELEASES_TOKEN")
    authorization = {"Authorization": f"Bearer {token}"} if token else {}
    return {"Accept": "application/vnd.github+json", **authorization}


async def _page(repo: str, page: int, *, http: httpx.AsyncClient) -> list[Any]:
    """One page of `repo`'s releases, size-capped while streaming."""
    body = bytearray()
    async with http.stream(
        "GET",
        f"https://api.github.com/repos/{repo}/releases",
        params={"per_page": _PER_PAGE, "page": page},
        headers=_headers(),
    ) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > MAX_PAGE_BYTES:
                raise ValueError(f"{repo} releases page is too large")
            body.extend(chunk)
    try:
        parsed = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ValueError(f"{repo} releases are invalid") from None
    if not isinstance(parsed, list):
        raise ValueError(f"{repo} releases are invalid")
    return parsed


async def fetch_github_releases(repo: str, *, http: httpx.AsyncClient) -> list[Any]:
    """Every release of `repo` from the public GitHub API, page by page."""
    releases: list[Any] = []
    try:
        async with asyncio.timeout(FETCH_DEADLINE_SECONDS):
            for page in range(1, MAX_PAGES + 1):
                batch = await _page(repo, page, http=http)
                releases.extend(batch)
                if len(batch) < _PER_PAGE:
                    return releases
    except TimeoutError:
        raise ValueError(f"{repo} releases download timed out") from None
    except httpx.HTTPError:
        raise ValueError(f"{repo} releases are unavailable") from None
    raise ValueError(f"{repo} lists more than {MAX_PAGES} pages of releases")


def _artifact(
    release: dict[str, Any], version: str, *, row: HarnessRelease
) -> dict[str, Any] | None:
    """The listing host's asset plus every recorded linux asset's digest; None
    when the release does not carry the listing host's asset."""
    recipe = row.artifact
    if recipe is None or not recipe.github_assets:
        return None
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise ValueError(f"{row.package} {version} has invalid assets")
    by_name = {a.get("name"): a for a in assets if isinstance(a, dict)}
    digests: dict[str, str] = {}
    for platform, name in recipe.github_assets.items():
        asset = by_name.get(name)
        if asset is None:
            continue
        digest = asset.get("digest")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ValueError(f"{row.package} {version} asset {name} has no sha256")
        digests[platform] = digest
    listing = by_name.get(recipe.github_assets[LISTING_PLATFORM])
    if listing is None:
        return None
    url = listing.get("browser_download_url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ValueError(f"{row.package} {version} has an invalid download url")
    return {
        "url": url,
        "digest": digests[LISTING_PLATFORM],
        **recipe.members(),
        "platform_digests": digests,
    }


def stable_github_releases(
    payload: object, *, row: HarnessRelease
) -> list[CatalogRelease]:
    """`payload`'s published, non-prerelease tags admitted by `row`, each with
    its publish time and linux artifact; GitHub has no deprecation."""
    if not isinstance(payload, list) or not all(isinstance(r, dict) for r in payload):
        raise ValueError(f"{row.package} releases are invalid")
    releases: list[CatalogRelease] = []
    for release in payload:
        version = release.get("tag_name")
        if release.get("draft") or release.get("prerelease"):
            continue
        if not isinstance(version, str) or not row.admits(version):
            continue
        published = release.get("published_at")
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
        artifact = _artifact(release, version, row=row)
        if artifact is None and row.artifact is not None:
            # Published before its linux build was uploaded; a later sync records it.
            continue
        releases.append(
            CatalogRelease(
                version=version,
                published_at=published_at,
                deprecated=False,
                artifact=artifact,
            )
        )
    return releases
