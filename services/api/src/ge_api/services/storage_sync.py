"""Copy what one content store holds and another lacks, verified by digest:
the laptop's legacy CAS is retired only once every digest it owes is in GCS."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO
from urllib.parse import unquote, urlparse

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.content_store_sweep import reachable_digests
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import CorruptObject


@dataclass
class StorageSyncReport:
    scanned: int = 0
    present: int = 0
    copied: list[str] = field(default_factory=list)
    #: Source bytes that do not hash to their name; never copied.
    corrupt: list[str] = field(default_factory=list)
    #: Referenced digests neither store holds (`referenced_only` only).
    lost: list[str] = field(default_factory=list)
    #: The target holds the digest at a different size than the source: truncated.
    mismatched: list[str] = field(default_factory=list)


async def _copy(
    source: ObjectStorage, target: ObjectStorage, digest: str, source_url: str
) -> None:
    """Stream a local source through `put_file`, which refuses a digest mismatch."""
    url = urlparse(source_url)
    if url.scheme == "file":
        await target.put_file(Path(unquote(url.path)), expected_digest=digest)
        return
    size = await source.stat(digest)
    reader = source.open_reader(digest, expected_size=size)
    try:
        stored = await target.put_stream(reader, size=size)
    finally:
        reader.close()
    if stored.digest != digest:
        raise ValueError(f"source content does not match digest {digest}")


def _drain(reader: IO[bytes]) -> None:
    """Read a verifying stream to its end, where it checks the content address."""
    with reader:
        while reader.read(1024 * 1024):
            pass


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


async def _source_matches(source: ObjectStorage, digest: str, source_url: str) -> bool:
    """A dry run hashes what a real copy would refuse, without writing anything."""
    url = urlparse(source_url)
    if url.scheme == "file":
        actual = await asyncio.to_thread(_file_digest, Path(unquote(url.path)))
    else:
        size = await source.stat(digest)
        try:
            await asyncio.to_thread(
                _drain, source.open_reader(digest, expected_size=size)
            )
        except CorruptObject:
            return False
        return True
    return actual == digest


async def _held_by_any(stores: Sequence[ObjectStorage], digest: str) -> bool:
    for store in stores:
        if await store.exists(digest):
            return True
    return False


async def sync_storage(
    session: AsyncSession,
    source: ObjectStorage,
    target: ObjectStorage,
    *,
    referenced_only: bool = False,
    dry_run: bool = False,
    elsewhere: Sequence[ObjectStorage] = (),
) -> StorageSyncReport:
    """Every source digest (or every one a row reaches) ends up in `target`;
    a digest a lane bucket in `elsewhere` holds is present, not lost."""
    if referenced_only:
        # Manifests expand from the source only: a manifest held only by the target
        # was written there by `put_dir_layered`, which stores every leaf before
        # the manifest, so its children cannot be missing.
        digests = sorted(await reachable_digests(session, source))
    else:
        digests = [digest async for digest in source.iter_digests()]
    report = StorageSyncReport(scanned=len(digests))
    for digest in digests:
        if await target.exists(digest):
            # A size check is metadata only; re-hashing the bucket would re-download it.
            if await source.exists(digest) and (
                await source.stat(digest) != await target.stat(digest)
            ):
                report.mismatched.append(digest)
            else:
                report.present += 1
        elif not await source.exists(digest):
            if await _held_by_any(elsewhere, digest):
                report.present += 1
            else:
                report.lost.append(digest)
        else:
            # Outside the try: only a digest mismatch is corruption.
            source_url = await source.url_for(digest)
            if dry_run:
                matches = await _source_matches(source, digest, source_url)
                (report.copied if matches else report.corrupt).append(digest)
                continue
            try:
                await _copy(source, target, digest, source_url)
            except ValueError:
                report.corrupt.append(digest)
                continue
            report.copied.append(digest)
    return report
