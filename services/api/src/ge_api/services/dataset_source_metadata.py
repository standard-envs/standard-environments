"""Resolve stable public-source metadata for a pinned dataset revision."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

_INITIAL_RELEASE = re.compile(
    r"^##+[^\n]*\((\d{4}-\d{2}-\d{2})\)[^\n]*\n"
    r"(?:(?!^##+).){0,2000}?\binitial public release\b",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class ResolvedSourceMetadata:
    upstream: str
    published_at: datetime | None


def source_upstream_url(source_id: str) -> str:
    return (
        f"https://github.com/{source_id.removeprefix('github:')}"
        if source_id.startswith("github:")
        else f"https://huggingface.co/datasets/{source_id}"
    )


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _initial_release(changelog: str) -> datetime | None:
    releases = [
        datetime.fromisoformat(match.group(1)).replace(tzinfo=UTC)
        for match in _INITIAL_RELEASE.finditer(changelog)
    ]
    if not releases:
        return None
    return min(releases)


async def _hugging_face_metadata(
    source_id: str, revision: str, client: httpx.AsyncClient
) -> ResolvedSourceMetadata:
    escaped_id = "/".join(quote(part, safe="") for part in source_id.split("/"))
    escaped_revision = quote(revision, safe="")
    upstream = f"https://huggingface.co/datasets/{source_id}"
    api = await client.get(
        f"https://huggingface.co/api/datasets/{escaped_id}/revision/{escaped_revision}"
    )
    if api.status_code != 200:
        repository = await client.get(
            f"https://huggingface.co/api/datasets/{escaped_id}"
        )
        repository_payload = (
            repository.json() if repository.status_code == 200 else None
        )
        if (
            not isinstance(repository_payload, dict)
            or repository_payload.get("id") != source_id
        ):
            return ResolvedSourceMetadata(upstream, None)
        return ResolvedSourceMetadata(
            upstream, _timestamp(repository_payload.get("createdAt"))
        )
    payload = api.json()
    if not isinstance(payload, dict) or payload.get("sha") != revision:
        return ResolvedSourceMetadata(upstream, None)
    created_at = _timestamp(payload.get("createdAt"))

    changelog = await client.get(
        f"https://huggingface.co/datasets/{escaped_id}/resolve/"
        f"{escaped_revision}/CHANGELOG.md"
    )
    release = _initial_release(changelog.text) if changelog.status_code == 200 else None
    return ResolvedSourceMetadata(upstream, release or created_at)


async def _github_metadata(
    source_id: str, revision: str, client: httpx.AsyncClient
) -> ResolvedSourceMetadata:
    repository = source_id.removeprefix("github:")
    upstream = f"https://github.com/{repository}"
    commit = await client.get(
        f"https://api.github.com/repos/{repository}/commits/{quote(revision, safe='')}"
    )
    commit_payload = commit.json() if commit.status_code == 200 else None
    if not isinstance(commit_payload, dict) or commit_payload.get("sha") != revision:
        return ResolvedSourceMetadata(upstream, None)
    response = await client.get(f"https://api.github.com/repos/{repository}")
    if response.status_code != 200:
        return ResolvedSourceMetadata(upstream, None)
    payload = response.json()
    created_at = (
        _timestamp(payload.get("created_at")) if isinstance(payload, dict) else None
    )
    return ResolvedSourceMetadata(upstream, created_at)


async def resolve_source_metadata(
    source_id: str,
    revision: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> ResolvedSourceMetadata:
    """Resolve without making publication depend on metadata availability."""
    upstream = source_upstream_url(source_id)

    async def resolve(active: httpx.AsyncClient) -> ResolvedSourceMetadata:
        try:
            if source_id.startswith("github:"):
                return await _github_metadata(source_id, revision, active)
            return await _hugging_face_metadata(source_id, revision, active)
        except (httpx.HTTPError, httpx.InvalidURL, TypeError, ValueError):
            return ResolvedSourceMetadata(upstream, None)

    if client is not None:
        return await resolve(client)
    async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as active:
        return await resolve(active)


__all__ = [
    "ResolvedSourceMetadata",
    "resolve_source_metadata",
    "source_upstream_url",
]
