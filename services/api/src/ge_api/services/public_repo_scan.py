"""Anonymous reads of public repositories through fixed GitHub endpoints."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from urllib.parse import quote

import httpx

from ge_core.github_app import (
    API,
    FULL_NAME_PATTERN,
    HEADERS,
    GithubFileMissing,
    Repository,
)


def public_repo_name(value: str) -> str:
    """Normalize a GitHub HTTPS URL or owner/name for grouping and API lookup."""
    prefix = "https://github.com/"
    name = value.removeprefix(prefix).removesuffix("/")
    if value.startswith(prefix) and not name.endswith("/.git"):
        name = name.removesuffix(".git")
    owner, _, repo = name.partition("/")
    if (
        not re.fullmatch(FULL_NAME_PATTERN, name)
        or not re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", owner)
        or repo in {".", ".."}
    ):
        raise ValueError("Use a public GitHub HTTPS repository URL or owner/repo.")
    return name.lower()


async def public_repository(client: httpx.AsyncClient, name: str) -> Repository:
    """Check the public repository identity before reading a branch."""
    response = await client.get(f"{API}/repos/{name}", headers=HEADERS)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise GithubFileMissing("Public repository unavailable")
    repo_id, canonical = data.get("id"), data.get("full_name")
    if (
        data.get("private") is not False
        or data.get("visibility") != "public"
        or type(repo_id) is not int
        or repo_id <= 0
        or not isinstance(canonical, str)
        or not canonical.isascii()
        or canonical.lower() != name
    ):
        raise GithubFileMissing("Public repository unavailable")
    return Repository(repo_id, canonical, data["default_branch"], private=False)


async def branch_head(client: httpx.AsyncClient, name: str, branch: str) -> str:
    """Resolve the exact branch via the heads namespace."""
    response = await client.get(
        f"{API}/repos/{name}/git/ref/heads/{quote(branch)}", headers=HEADERS
    )
    response.raise_for_status()
    data = response.json()
    if data["ref"] != f"refs/heads/{branch}" or data["object"]["type"] != "commit":
        raise ValueError("Invalid branch metadata")
    sha = data["object"]["sha"]
    if not isinstance(sha, str):
        raise ValueError("Invalid branch metadata")
    return sha


async def archive(
    client: httpx.AsyncClient, name: str, revision: str
) -> AsyncIterator[bytes]:
    """Stream a pinned archive directly from GitHub's download host."""
    async with client.stream(
        "GET", f"https://codeload.github.com/{name}/tar.gz/{revision}"
    ) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            yield chunk
