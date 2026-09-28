"""Copy what one content store holds and another lacks, verified by digest:
the laptop's legacy CAS is retired only once every digest it owes is in GCS."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.content_store_sweep import reachable_digests
from ge_core.ports.storage import ObjectStorage


@dataclass
class StorageSyncReport:
    scanned: int = 0
    present: int = 0
    copied: list[str] = field(default_factory=list)
    #: Source bytes that do not hash to their name; never copied.
    corrupt: list[str] = field(default_factory=list)
    #: Referenced digests neither store holds (`referenced_only` only).
    lost: list[str] = field(default_factory=list)


async def _copy(
    source: ObjectStorage, target: ObjectStorage, digest: str, source_url: str
) -> None:
    """Stream a local source through `put_file`, which refuses a digest mismatch."""
    url = urlparse(source_url)
    if url.scheme == "file":
        await target.put_file(Path(unquote(url.path)), expected_digest=digest)
        return
    data = await source.get_bytes(digest)
    if f"sha256:{hashlib.sha256(data).hexdigest()}" != digest:
        raise ValueError(f"source content does not match digest {digest}")
    await target.put_bytes(data)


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
        digests = sorted(await reachable_digests(session, source))
    else:
        digests = [digest async for digest in source.iter_digests()]
    report = StorageSyncReport(scanned=len(digests))
    for digest in digests:
        if await target.exists(digest):
            report.present += 1
        elif not await source.exists(digest):
            if await _held_by_any(elsewhere, digest):
                report.present += 1
            else:
                report.lost.append(digest)
        elif dry_run:
            report.copied.append(digest)
        else:
            # Outside the try: only a digest mismatch is corruption.
            source_url = await source.url_for(digest)
            try:
                await _copy(source, target, digest, source_url)
            except ValueError:
                report.corrupt.append(digest)
                continue
            report.copied.append(digest)
    return report
