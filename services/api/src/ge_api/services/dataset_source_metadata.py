"""Resolve stable public-source metadata for a pinned dataset revision."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import quote

import httpx

#: Allowed `source_published_at_kind` provenance values in confidence order.
SOURCE_PUBLISHED_AT_KINDS: tuple[str, ...] = (
    "manual_verified",
    "paper_publication",
    "upstream_release",
    "upstream_repo_created",
    "harbor_hub_fallback",
)
SourcePublishedAtKind = Literal[
    "manual_verified",
    "paper_publication",
    "upstream_release",
    "upstream_repo_created",
    "harbor_hub_fallback",
]

_INITIAL_RELEASE = re.compile(
    r"^##+[^\n]*\((\d{4}-\d{2}-\d{2})\)[^\n]*\n"
    r"(?:(?!^##+).){0,2000}?\binitial public release\b",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
_HEX40 = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
_ADAPTER_HF_REF = re.compile(
    r"(?:https?://huggingface\.co/datasets/|(?:HF\s+dataset|HuggingFace)\s+)"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:@([0-9a-f]{40}))?\b",
    re.IGNORECASE,
)
_ADAPTER_GH_REF = re.compile(
    r"(?:https?://)?github\.com/"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:@([0-9a-f]{40}))?\b",
    re.IGNORECASE,
)
_IGNORED_ADAPTER_REPOS = frozenset(
    {
        "harbor-framework/harbor",
        "harbor-framework/harbor-datasets",
        "laude-institute/harbor-datasets",
    }
)
_HARBOR_ADAPTERS = "https://github.com/harbor-framework/harbor/tree/main/adapters"


@dataclass(frozen=True, slots=True)
class ResolvedSourceMetadata:
    """Resolved upstream URL, publication timestamp, and date provenance."""

    upstream: str
    published_at: datetime | None
    published_at_source: str | None = None
    published_at_kind: SourcePublishedAtKind | None = None


def _source_name(source_id: str) -> str:
    """The id itself, for every reader of a `source.id`; words after it are notes."""
    return next(iter(source_id.split()), "")


def source_upstream_url(source_id: str) -> str:
    """The public page of a catalog source id."""
    name = _source_name(source_id)
    if name.startswith("github:"):
        return f"https://github.com/{name.removeprefix('github:')}"
    if name.startswith("adapter:"):
        # Review note: the adapter name is unchecked on purpose (CLAUDE.md rule 14).
        # Counted 2026-12-23: none of catalog.json's 60 is empty or has a slash or `..`.
        return f"{_HARBOR_ADAPTERS}/{name.removeprefix('adapter:')}"
    return f"https://huggingface.co/datasets/{name}"


def _timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into UTC."""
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
    """Return the earliest `initial public release` heading date in a changelog."""
    releases = [
        datetime.fromisoformat(match.group(1)).replace(tzinfo=UTC)
        for match in _INITIAL_RELEASE.finditer(changelog)
    ]
    if not releases:
        return None
    return min(releases)


def _adapter_upstream_target(
    source_id: str, revision: str
) -> tuple[Literal["github", "hf"], str, str] | None:
    """Extract a pinned upstream repo/dataset and 40-hex SHA for an adapter."""
    bare_sha = revision.strip() if _HEX40.fullmatch(revision.strip()) else None
    unpinned: tuple[Literal["github", "hf"], str] | None = None
    for text in (source_id, revision):
        for match in _ADAPTER_HF_REF.finditer(text):
            slug = match.group(1).rstrip(".")
            if match.group(2):
                return ("hf", slug, match.group(2))
            if unpinned is None and bare_sha is not None:
                unpinned = ("hf", slug)
        for match in _ADAPTER_GH_REF.finditer(text):
            repo = match.group(1).rstrip(".")
            if repo.lower() in _IGNORED_ADAPTER_REPOS:
                continue
            if match.group(2):
                return ("github", repo, match.group(2))
            if unpinned is None and bare_sha is not None:
                unpinned = ("github", repo)
    if unpinned is not None and bare_sha is not None:
        return (unpinned[0], unpinned[1], bare_sha)
    return None


async def _hugging_face_metadata(
    source_id: str, revision: str, client: httpx.AsyncClient
) -> ResolvedSourceMetadata:
    """Resolve publication date and provenance for a pinned Hugging Face dataset."""
    escaped_id = "/".join(quote(part, safe="") for part in source_id.split("/"))
    escaped_revision = quote(revision, safe="")
    upstream = source_upstream_url(source_id)
    api = await client.get(
        f"https://huggingface.co/api/datasets/{escaped_id}/revision/{escaped_revision}"
    )
    payload = api.json() if api.status_code == 200 else None
    if api.status_code != 200:
        repository = await client.get(
            f"https://huggingface.co/api/datasets/{escaped_id}"
        )
        payload = repository.json() if repository.status_code == 200 else None
        if (
            not isinstance(payload, dict)
            or payload.get("id") != source_id
            or payload.get("sha") != revision
        ):
            return ResolvedSourceMetadata(upstream, None)
    if not isinstance(payload, dict) or payload.get("sha") != revision:
        return ResolvedSourceMetadata(upstream, None)
    created_at = _timestamp(payload.get("createdAt"))

    changelog_url = (
        f"https://huggingface.co/datasets/{escaped_id}/resolve/"
        f"{escaped_revision}/CHANGELOG.md"
    )
    changelog = await client.get(changelog_url)
    release = _initial_release(changelog.text) if changelog.status_code == 200 else None
    if release is not None:
        return ResolvedSourceMetadata(
            upstream, release, changelog_url, "upstream_release"
        )
    if created_at is not None:
        return ResolvedSourceMetadata(
            upstream, created_at, upstream, "upstream_repo_created"
        )
    return ResolvedSourceMetadata(upstream, None)


async def _github_metadata(
    source_id: str, revision: str, client: httpx.AsyncClient
) -> ResolvedSourceMetadata:
    """Resolve publication date and provenance for a pinned GitHub repository."""
    repository = source_id.removeprefix("github:")
    upstream = source_upstream_url(source_id)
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
    if created_at is None:
        return ResolvedSourceMetadata(upstream, None)
    return ResolvedSourceMetadata(
        upstream, created_at, upstream, "upstream_repo_created"
    )


async def _adapter_metadata(
    source_id: str, revision: str, client: httpx.AsyncClient
) -> ResolvedSourceMetadata:
    """Resolve an adapter's date only from an explicit pinned upstream target."""
    upstream = source_upstream_url(source_id)
    target = _adapter_upstream_target(source_id, revision)
    if target is None:
        return ResolvedSourceMetadata(upstream, None)
    kind, slug, sha = target
    resolved = (
        await _github_metadata(f"github:{slug}", sha, client)
        if kind == "github"
        else await _hugging_face_metadata(slug, sha, client)
    )
    return ResolvedSourceMetadata(
        upstream,
        resolved.published_at,
        resolved.published_at_source,
        resolved.published_at_kind,
    )


async def resolve_source_metadata(
    source_id: str,
    revision: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> ResolvedSourceMetadata:
    """Resolve without making publication depend on metadata availability."""
    name = _source_name(source_id)
    upstream = source_upstream_url(name)

    async def resolve(active: httpx.AsyncClient) -> ResolvedSourceMetadata:
        """Dispatch to the host-specific metadata resolver for this source."""
        try:
            if name.startswith("github:"):
                return await _github_metadata(name, revision, active)
            if name.startswith("adapter:"):
                return await _adapter_metadata(source_id, revision, active)
            return await _hugging_face_metadata(name, revision, active)
        except (httpx.HTTPError, httpx.InvalidURL, TypeError, ValueError):
            return ResolvedSourceMetadata(upstream, None)

    if client is not None:
        return await resolve(client)
    async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as active:
        return await resolve(active)


__all__ = [
    "SOURCE_PUBLISHED_AT_KINDS",
    "ResolvedSourceMetadata",
    "SourcePublishedAtKind",
    "resolve_source_metadata",
    "source_upstream_url",
]
