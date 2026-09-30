"""Re-store legacy tarball task bundles as layer manifests (U0 found three)."""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task
from ge_api.services.bundles import harbor_content_digest
from ge_core.ports.storage import ObjectStorage


@dataclass(slots=True)
class RestoreReport:
    tarballs: list[str] = field(default_factory=list)
    restored: dict[str, str] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)


async def restore_layered_bundles(
    session: AsyncSession,
    storage: ObjectStorage,
    *,
    archive_digests: Sequence[str] = (),
    dry_run: bool = False,
    concurrency: int = 32,
) -> RestoreReport:
    """Point every task row on a tarball at the same content stored layered; the
    Harbor digest is re-checked first, and the tarball object is left in place."""
    query = sa.select(Task).where(Task.archive_digest.is_not(None))
    if archive_digests:
        query = query.where(Task.archive_digest.in_(archive_digests))
    tasks = list(await session.scalars(query))
    semaphore = asyncio.Semaphore(concurrency)

    async def is_tarball(digest: str) -> bool:
        async with semaphore:
            return await storage.get_prefix(digest, 1) != b"{"

    digests = sorted({task.archive_digest for task in tasks if task.archive_digest})
    flags = await asyncio.gather(
        *(is_tarball(digest) for digest in digests), return_exceptions=True
    )
    report = RestoreReport(
        tarballs=[d for d, flag in zip(digests, flags, strict=True) if flag is True],
        failures=[
            f"{d}: {type(flag).__name__}: {flag}"
            for d, flag in zip(digests, flags, strict=True)
            if isinstance(flag, BaseException)
        ],
    )
    for digest in [] if dry_run else report.tarballs:
        rows = [task for task in tasks if task.archive_digest == digest]
        with tempfile.TemporaryDirectory(prefix="ge-restore-") as temporary:
            root = Path(temporary) / "bundle"
            try:
                await storage.extract_dir(digest, root)
                matches = all(harbor_content_digest(root) == t.digest for t in rows)
                layered = (
                    (await storage.put_dir_layered(root)).digest if matches else ""
                )
            except Exception as exc:  # noqa: BLE001 -- one bad archive stops no other
                report.failures.append(f"{digest}: {type(exc).__name__}: {exc}")
                continue
            if not matches:
                report.failures.append(f"{digest}: content does not match its task")
                continue
        for task in rows:
            task.archive_digest = layered
        report.restored[digest] = layered
    await session.flush()
    return report
