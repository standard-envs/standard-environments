"""Public source reads with stored trees and no per-file REST requests."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection
from typing import IO
from urllib.parse import quote

import httpx
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import HarnessUpstreamTree
from ge_api.services.harness_workers import source_stream, source_thread
from ge_cli_core.harness_package import (
    MAX_FILES,
    MAX_UNPACKED,
    SourceBudgetExceeded,
    is_exact_commit,
    safe_path,
    source_archive,
)

# Browsing retains metadata, so its entry budget exceeds private upload limits.
MAX_TREE_ENTRIES = 100_000
MAX_HEAD_BYTES = 16 * 1024 * 1024
LS_REFS_HEAD_REQUEST = b"0014command=ls-refs\n00010014ref-prefix HEAD\n0000"
_PKT_LEN_RE = re.compile(rb"[0-9a-f]{4}")


async def read_bounded(
    client: httpx.AsyncClient,
    url: str,
    limit: int,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    content: bytes | None = None,
) -> bytes:
    """Stop a response before accepting more than its source budget."""
    chunks = bytearray()
    async with client.stream(method, url, headers=headers, content=content) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            if len(chunks) + len(chunk) > limit:
                raise SourceBudgetExceeded(
                    "Source exceeds the browsing limit; open upstream"
                )
            chunks.extend(chunk)
    return bytes(chunks)


def parse_ls_refs_head(data: bytes) -> str:
    """Extract and validate HEAD from a Git protocol v2 ls-refs pkt-line stream."""
    pos = 0
    head: str | None = None
    while pos < len(data):
        if len(data) - pos < 4:
            raise ValueError("Upstream returned a malformed Git pkt-line response")
        prefix = data[pos : pos + 4]
        if _PKT_LEN_RE.fullmatch(prefix) is None:
            raise ValueError("Upstream returned a malformed Git pkt-line response")
        length = int(prefix, 16)
        if length == 0:
            if pos + 4 != len(data):
                raise ValueError("Upstream returned trailing bytes after Git flush")
            if head is None:
                raise ValueError("Upstream did not advertise HEAD; open its repository")
            return head
        if length < 4 or pos + length > len(data):
            raise ValueError("Upstream returned a malformed Git pkt-line response")
        payload = data[pos + 4 : pos + length]
        pos += length
        line = payload[:-1] if payload.endswith(b"\n") else payload
        parts = line.split(b" ")
        if len(parts) >= 2 and parts[1] == b"HEAD":
            try:
                sha = parts[0].decode("ascii")
            except UnicodeDecodeError as exc:
                raise ValueError(
                    "Upstream returned an invalid HEAD commit; open its repository"
                ) from exc
            if head is not None or not is_exact_commit(sha):
                raise ValueError(
                    "Upstream returned an invalid HEAD commit; open its repository"
                )
            head = sha
    raise ValueError("Upstream returned an incomplete Git pkt-line response")


async def head_commit(client: httpx.AsyncClient, repo: str) -> str:
    """Resolve HEAD via direct Git protocol v2 ls-refs, without a REST API call."""
    data = await read_bounded(
        client,
        f"https://github.com/{repo}.git/git-upload-pack",
        MAX_HEAD_BYTES,
        method="POST",
        headers={
            "Git-Protocol": "version=2",
            "Content-Type": "application/x-git-upload-pack-request",
        },
        content=LS_REFS_HEAD_REQUEST,
    )
    return parse_ls_refs_head(data)


def archive_tree(data: bytes | IO[bytes]) -> dict[str, int]:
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
    session: AsyncSession,
    client: httpx.AsyncClient,
    repo: str,
    revision: str,
    *,
    store: bool = False,
    keep: Callable[[], Collection[str]] | None = None,
) -> dict[str, int]:
    """Read a commit's stored file sizes, downloading them when it has no row.
    Only a commit the server chose (`store`) gets a row, and only an exact commit."""
    if not is_exact_commit(revision):
        # Review (eq-42), shown invalid: a pin that is not a full sha is refused, not
        # listed, since its stored row never expires while a tag can move; no catalog
        # GitHub location pins anything but a commit or HEAD (2026-11-21).
        raise ValueError("Source revision must be an exact commit")
    # Review (eq-42), shown invalid: each listing decodes the stored JSONB, not a
    # process dict, because code rule 13 bars holding it across requests.
    stored = await session.scalar(
        sa.select(HarnessUpstreamTree.sizes).where(
            HarnessUpstreamTree.repo == repo, HarnessUpstreamTree.revision == revision
        )
    )
    if stored is not None:
        return stored
    # The connection goes back to the pool for the download, as harness versions do.
    await session.commit()
    try:
        async with client.stream(
            "GET", f"https://codeload.github.com/{repo}/tar.gz/{revision}"
        ) as response:
            response.raise_for_status()
            sizes = await source_stream(archive_tree, response.aiter_bytes())
    except SourceBudgetExceeded:
        # Large media-heavy repos need only their metadata, not their full archive.
        data = await read_bounded(
            client,
            f"https://api.github.com/repos/{repo}/git/trees/{revision}?recursive=1",
            16 * 1024 * 1024,
        )
        sizes = await source_thread(metadata_tree, data)
    if not store:
        # Listed, never stored: only server-chosen commits may add a permanent row.
        return sizes
    # HEAD moves, so a HEAD row replaces every other row of its repository but the
    # pins `keep` returns; the pins are read before the insert opens a transaction.
    kept = None if keep is None else [revision, *await source_thread(keep)]
    # A commit's files never change, so a racing listing's skipped insert loses nothing.
    await session.execute(
        insert(HarnessUpstreamTree)
        .values(repo=repo, revision=revision, sizes=sizes)
        .on_conflict_do_nothing(index_elements=["repo", "revision"])
    )
    if kept is not None:
        # Review (eq-42c, Code rule 12), shown invalid: this delete holds no count or
        # size; a HEAD row exists because the server chose that commit, and once HEAD
        # moves nothing chooses it, so its row goes, as #2543's Codex ruling set.
        # Review (eq-42c), shown invalid: a slow listing of an older HEAD can store
        # last and delete the newer row; the next listing then downloads the newer
        # HEAD again and replaces the row. Nothing stored orders two HEADs without a
        # column, and the ruling chose replacement without one (2026-11-21).
        await session.execute(
            sa.delete(HarnessUpstreamTree).where(
                HarnessUpstreamTree.repo == repo,
                HarnessUpstreamTree.revision.not_in(kept),
            )
        )
    # Committed now, so a failure building the response keeps the stored row.
    await session.commit()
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
