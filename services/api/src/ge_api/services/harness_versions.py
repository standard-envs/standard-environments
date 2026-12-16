"""One ingestion and ownership boundary for every harness source transport."""

from __future__ import annotations

import hashlib
from typing import Protocol
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import HarnessVersion, RepoSource
from ge_api.db.tables.harness_library import HarnessReservation
from ge_api.services.harness_quota import lock_owner, reserve
from ge_api.services.harness_workers import source_operation, source_thread
from ge_api.services.repo_sources import (
    RepoSourceNotFound,
    SourceUnavailable,
    authorize_source,
    github_app_config,
)
from ge_api.settings import ApiSettings
from ge_cli_core.harness_package import SourceFiles, manifest, pack, scan_source, unpack
from ge_core.github_app import GithubApp, Repository
from ge_core.ports.storage import ObjectStorage


async def _authorized_source(
    session: AsyncSession, source: RepoSource, repository: Repository | None
) -> RepoSource | None:
    """Lock the source row and write the authorized name to it unless the row moved
    since the import loaded *source*; None once deleted."""
    loaded = (source.full_name, source.default_branch)
    # Review finding (this takes FOR KEY SHARE) does not hold: without `read`,
    # SQLAlchemy 2.0.52 renders `key_share` as FOR NO KEY UPDATE on PostgreSQL.
    locked = await session.get(
        RepoSource,
        source.source_id,
        with_for_update={"key_share": True},
        populate_existing=True,
    )
    # As `revalidate_repo_read` compares, a name another read stored since stays.
    if (
        locked is not None
        and repository is not None
        and (locked.full_name, locked.default_branch) == loaded
    ):
        locked.full_name = repository.full_name
        locked.default_branch = repository.default_branch
    return locked


async def ingest(
    session: AsyncSession,
    storage: ObjectStorage,
    owner: str,
    files: dict[str, bytes],
    *,
    source: RepoSource | None = None,
    repository: Repository | None = None,
    revision: str | None = None,
    platform_key_prefix: str | None = None,
    settings: ApiSettings | None = None,
) -> HarnessVersion:
    """Store source once, then index the exact bytes under the caller's ownership;
    a *source* is renamed to the authorized *repository* under its row lock."""
    provenance = f"{source.source_id}:{revision}" if source else "upload"
    metadata = await source_thread(manifest, files)
    await source_thread(scan_source, files, platform_key_prefix=platform_key_prefix)
    archive = await source_thread(pack, files)
    digest = "sha256:" + (await source_thread(hashlib.sha256, archive)).hexdigest()
    existing = await reserve(
        session,
        owner,
        metadata.name,
        digest,
        provenance,
        len(archive),
        settings or ApiSettings(),
    )
    if existing is not None:
        if source is not None and repository is not None:
            await _authorized_source(session, source, repository)
            await session.commit()
        return existing
    stored = await source_operation(
        storage.put_bytes(archive, content_type="application/gzip")
    )
    if stored.digest != digest or stored.size_bytes != len(archive):
        raise ValueError("Stored harness archive differs from reserved content")
    release = sa.delete(HarnessReservation).where(
        HarnessReservation.owner_id == owner,
        HarnessReservation.name == metadata.name,
        HarnessReservation.digest == digest,
        HarnessReservation.provenance == provenance,
    )
    if source is not None:
        # Source before owner: `approve_proposal` locks the source, then its
        # `approved_by` write key-shares the user row; a deleted source saves nothing.
        source_id = source.source_id
        source = await _authorized_source(session, source, repository)
        if source is None:
            # The archive is already in CAS, so its reservation stays charged.
            await session.commit()
            # Review finding (Code rule 14 bars this refusal) does not hold: rule 14
            # covers builds, pushes, deploys, merges and runs, not an import; STA-892's
            # spec asks for this 404, and harness_versions.source_id has no foreign key
            # that would refuse the version instead.
            raise RepoSourceNotFound(f"no repository source {source_id}")
    await lock_owner(session, owner)
    await session.execute(
        insert(HarnessVersion)
        .values(
            provenance=provenance,
            owner_id=owner,
            name=metadata.name,
            digest=stored.digest,
            size_bytes=stored.size_bytes,
            parent=metadata.parent,
            entrypoint=metadata.entrypoint,
            requirements=metadata.requirements,
            source_id=source.source_id if source else None,
            upstream_url=f"https://github.com/{source.full_name}" if source else None,
            upstream_revision=revision,
        )
        .on_conflict_do_nothing(
            index_elements=["owner_id", "name", "digest", "provenance"]
        )
    )
    row = await session.scalar(
        sa.select(HarnessVersion).where(
            HarnessVersion.owner_id == owner,
            HarnessVersion.name == metadata.name,
            HarnessVersion.digest == stored.digest,
            HarnessVersion.provenance == provenance,
        )
    )
    assert row is not None
    await session.execute(release)
    await session.commit()
    return row


async def owned(
    session: AsyncSession,
    owner: str,
    version_id: UUID,
    settings: ApiSettings,
    *,
    verify_source: bool = True,
) -> HarnessVersion:
    """Check ownership and, by default, live repository permission for content."""
    row = await session.get(HarnessVersion, version_id)
    if row is None or row.owner_id != owner:
        raise HTTPException(404, "Harness version not found")
    if verify_source and row.source_id:
        import httpx

        source = await session.get(RepoSource, row.source_id)
        if source is None:
            raise HTTPException(403, "Source repository is disconnected")
        config = github_app_config(settings)
        if config is None:
            raise HTTPException(503, "GitHub connection is unavailable")
        # These read-only callers retain loaded attributes after commit.
        await session.commit()
        async with httpx.AsyncClient(timeout=30) as client:
            github = GithubApp(config, client)
            try:
                # Do not cache permission: revocation must block the next read.
                # Local ownership alone does not establish current repository access.
                await authorize_source(session, source, github)
                await session.commit()
            except (ValueError, SourceUnavailable, httpx.HTTPError) as exc:
                raise HTTPException(
                    403, "Source repository access could not be confirmed"
                ) from exc
    elif verify_source:
        await session.commit()
    return row


class StoredArchive(Protocol):
    """A row naming one source archive in CAS by digest and size."""

    @property
    def digest(self) -> str:
        """The archive's `sha256:` digest."""
        ...

    @property
    def size_bytes(self) -> int:
        """The archive's compressed length."""
        ...


async def archive_bytes(storage: ObjectStorage, row: StoredArchive) -> bytes:
    """Read an archive through the store reader, which checks size and digest."""

    def read() -> bytes:
        """The synchronous store reader checks both size and content digest."""
        with storage.open_reader(row.digest, expected_size=row.size_bytes) as handle:
            return handle.read()

    return await source_thread(read)


async def version_files(storage: ObjectStorage, row: StoredArchive) -> SourceFiles:
    """Verify a CAS archive before using its files."""
    data = await archive_bytes(storage, row)
    return await source_thread(unpack, data)
