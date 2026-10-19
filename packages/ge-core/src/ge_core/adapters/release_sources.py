"""How each release source is fetched and parsed; the next source is a row here."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping

import httpx

from ge_core.adapters.channel_releases import (
    fetch_channel_pointer,
    stable_channel_releases,
)
from ge_core.adapters.github_releases import (
    fetch_github_releases,
    stable_github_releases,
)
from ge_core.adapters.npm_releases import fetch_npm_packument, stable_npm_releases
from ge_core.harbor.harness_releases import (
    CatalogRelease,
    HarnessRelease,
    ReleaseSource,
)

__all__ = ["RELEASE_SOURCES", "fetch_releases"]

RELEASE_SOURCES: Mapping[
    ReleaseSource,
    tuple[
        Callable[..., Awaitable[object]],
        Callable[..., list[CatalogRelease]],
    ],
] = {
    ReleaseSource.NPM: (fetch_npm_packument, stable_npm_releases),
    ReleaseSource.GITHUB: (fetch_github_releases, stable_github_releases),
    ReleaseSource.CHANNEL: (fetch_channel_pointer, stable_channel_releases),
}


async def fetch_releases(
    row: HarnessRelease, http: httpx.AsyncClient
) -> list[CatalogRelease]:
    """`row`'s stable releases as its source lists them; raises ValueError when the
    listing is unavailable or invalid."""
    fetch, parse = RELEASE_SOURCES[row.source]
    return parse(await fetch(row.package, http=http), row=row)
