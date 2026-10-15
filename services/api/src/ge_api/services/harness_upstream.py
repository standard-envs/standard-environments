"""Public source reads with cached trees and no per-file REST requests."""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from ge_api.services.harness_workers import source_thread
from ge_core.harness_package import (
    MAX_ARCHIVE,
    MAX_FILES,
    MAX_UNPACKED,
    SourceBudgetExceeded,
    safe_path,
    source_archive,
)

# Browsing retains metadata, so its entry budget exceeds private upload limits.
MAX_TREE_ENTRIES = 100_000

_CACHE_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class CachedTree:
    """Validated tree metadata with its once-computed cache byte estimate."""

    sizes: dict[str, int]
    estimated_bytes: int


def cached_tree(sizes: dict[str, int]) -> CachedTree:
    """Compute accounting in the worker that accepts newly fetched metadata."""
    return CachedTree(sizes, sum(len(path.encode()) + 32 for path in sizes))


_TREES: OrderedDict[tuple[str, str], CachedTree] = OrderedDict()


async def read_bounded(client: httpx.AsyncClient, url: str, limit: int) -> bytes:
    """Stop a response before accepting more than its source budget."""
    chunks = bytearray()
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            if len(chunks) + len(chunk) > limit:
                raise SourceBudgetExceeded(
                    "Source exceeds the browsing limit; open upstream"
                )
            chunks.extend(chunk)
    return bytes(chunks)


async def head_commit(client: httpx.AsyncClient, repo: str) -> str:
    """Resolve HEAD from Git's v0 ref advertisement, without a REST API call."""
    data = await read_bounded(
        client,
        f"https://github.com/{repo}.git/info/refs?service=git-upload-pack",
        16 * 1024 * 1024,
    )
    match = re.search(rb"[0-9a-f]{4}([0-9a-f]{40}) HEAD(?:\x00|\n)", data)
    if match is None:
        raise ValueError("Upstream did not advertise HEAD; open its repository")
    return match[1].decode("ascii")


def archive_tree(data: bytes) -> dict[str, int]:
    """Read bounded GitHub archive metadata; never execute or extract its files."""
    sizes: dict[str, int] = {}
    total = 0
    with source_archive(data) as archive:
        for count, member in enumerate(archive, start=1):
            if count > MAX_FILES * 2:
                raise SourceBudgetExceeded(
                    "Source exceeds the browsing file count limit"
                )
            total += member.size
            if total > MAX_UNPACKED:
                raise SourceBudgetExceeded("Source exceeds the expanded browsing limit")
            if member.isfile() and "/" in member.name:
                path = member.name.split("/", 1)[1]
                if path:
                    sizes[safe_path(path)] = member.size
    return sizes


def metadata_tree(data: bytes) -> dict[str, int]:
    """Decode bounded GitHub tree metadata and validate every retained file path."""
    tree = json.loads(data)
    if tree.get("truncated"):
        raise ValueError("Upstream file tree is incomplete; open its repository")
    if len(tree["tree"]) > MAX_TREE_ENTRIES:
        raise SourceBudgetExceeded("Source exceeds the browsing entry count limit")
    return {
        safe_path(row["path"]): row.get("size", 0)
        for row in tree["tree"]
        if row["type"] == "blob" and row["mode"] in {"100644", "100755"}
    }


async def tree_sizes(
    client: httpx.AsyncClient, repo: str, revision: str
) -> dict[str, int]:
    """Cache immutable metadata only, bounded to 64 repository revisions."""

    key = (repo, revision)
    if key in _TREES:
        _TREES.move_to_end(key)
        return _TREES[key].sizes
    try:
        data = await read_bounded(
            client, f"https://codeload.github.com/{repo}/tar.gz/{revision}", MAX_ARCHIVE
        )
        sizes = await source_thread(archive_tree, data)
    except SourceBudgetExceeded:
        # Large media-heavy repos need only their metadata, not their full archive.
        data = await read_bounded(
            client,
            f"https://api.github.com/repos/{repo}/git/trees/{revision}?recursive=1",
            16 * 1024 * 1024,
        )
        sizes = await source_thread(metadata_tree, data)
    _TREES[key] = await source_thread(cached_tree, sizes)
    _TREES.move_to_end(key)
    while _TREES and (
        len(_TREES) > 64
        or sum(tree.estimated_bytes for tree in _TREES.values()) > _CACHE_BYTES
    ):
        _TREES.popitem(last=False)
    return sizes


async def file_bytes(
    client: httpx.AsyncClient, repo: str, revision: str, path: str
) -> bytes:
    """Read an immutable raw source file without consuming the REST API quota."""
    return await read_bounded(
        client,
        f"https://raw.githubusercontent.com/{repo}/{revision}/{quote(path, safe='/')}",
        1024 * 1024,
    )
