"""459: purged means gone -- eventually from the content store itself, not just
from the routes that serve a run. `default_storage` is one flat `sha256/` CAS
shared by job outputs, trial artifacts, task bundles and dataset manifests, so
the reference registry below has to cover all of it: every column the schema
constrains to `sha256:<hex>` (`digest_check`), read off `Base.metadata` rather
than hand-listed, so a new digest column needs no edit here (CLAUDE.md rule 4).
`job_provider_phases.output_digest` predates that constraint, and
`retained_output_ref`/`source_evidence_digest` wrap their digest inside a
`cas:<digest>:<job_id>` reference (182) instead of storing one bare -- all
three are named explicitly because the schema itself does not mark them.

Over-inclusion in the registry is safe: a Harbor identity hash that was never
actually written to `default_storage` just never matches a real blob. Under-
inclusion is not, which is why nothing here hand-picks a subset of the
`digest_check` columns the schema already declares.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import PG_DIGEST_REGEX, Base
from ge_api.db.tables import JobProviderPhase, JobSubmission
from ge_core.layer_manifest import LayerManifestError, decode_layer_manifest
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

_BARE_DIGEST = re.compile(PG_DIGEST_REGEX)
#: `PG_DIGEST_REGEX` is itself anchored (`^...$`); unwrapped so it can sit
#: inside a larger pattern instead of forcing end-of-string mid-match.
_DIGEST_BODY = PG_DIGEST_REGEX.strip("^$")
#: `cas:<digest>:<job_id>` (182): the digest a job retained, and whose CAS
#: layout it uses (its own id, or a regrade's foreign source job).
_WRAPPED_DIGEST = re.compile(rf"^cas:({_DIGEST_BODY}):")

#: Columns that name a CAS digest but that the schema does not constrain to
#: `sha256:<hex>` (so the reflective scan below cannot find them), and whose
#: owning job matters: excluded from the live set for a job the caller is
#: treating as purged (`exclude_job_ids`), the same rule `digest_check`
#: columns never need because nothing else in the schema is purge-scoped.
_JOB_SCOPED_COLUMNS: tuple[sa.ColumnElement[Any], ...] = (
    JobProviderPhase.__table__.c.output_digest,
    JobSubmission.__table__.c.retained_output_ref,
    JobSubmission.__table__.c.source_evidence_digest,
)


def _extract_digest(value: str) -> str | None:
    """*value* may be a bare `sha256:<hex>` digest or wrap one (182); either
    way, the digest it names, or None for something that names neither."""
    if _BARE_DIGEST.fullmatch(value):
        return value
    match = _WRAPPED_DIGEST.match(value)
    return match.group(1) if match else None


def digest_check_columns() -> list[sa.ColumnElement[Any]]:
    """Every column `digest_check` constrains to `sha256:<hex>` -- the
    schema's own declaration of what can address a CAS blob."""
    found: list[sa.ColumnElement[Any]] = []
    for table in Base.metadata.tables.values():
        for column in table.columns:
            expected = f"{column.name} IS NULL OR {column.name} ~ '{PG_DIGEST_REGEX}'"
            if any(
                isinstance(constraint, sa.CheckConstraint)
                and str(constraint.sqltext) == expected
                for constraint in table.constraints
            ):
                found.append(column)
    return found


async def _column_digests(
    session: AsyncSession,
    column: sa.ColumnElement[Any],
    *,
    exclude_job_ids: frozenset[UUID],
) -> set[str]:
    stmt = sa.select(column).where(column.is_not(None)).distinct()
    table = column.table
    if exclude_job_ids and "job_id" in table.columns:
        stmt = stmt.where(table.c.job_id.notin_(exclude_job_ids))
    values = await session.scalars(stmt)
    digests: set[str] = set()
    for value in values:
        digest = _extract_digest(value)
        if digest:
            digests.add(digest)
    return digests


async def live_root_digests(
    session: AsyncSession, *, exclude_job_ids: frozenset[UUID] = frozenset()
) -> set[str]:
    """Every digest a still-valid row names as a CAS root. *exclude_job_ids*
    drops a job's own three digest columns -- "this job no longer counts"."""
    roots: set[str] = set()
    for column in digest_check_columns():
        roots |= await _column_digests(session, column, exclude_job_ids=frozenset())
    for column in _JOB_SCOPED_COLUMNS:
        roots |= await _column_digests(session, column, exclude_job_ids=exclude_job_ids)
    return roots


async def expand_manifest_leaves(storage: ObjectStorage, digest: str) -> frozenset[str]:
    """*digest*'s own file blobs if it decodes as a layer manifest (a directory
    tree); empty otherwise -- a raw archive or bytes object has no leaves to
    protect beyond itself, which the caller already holds."""
    try:
        raw = await storage.get_bytes(digest)
        entries = decode_layer_manifest(raw)
    except (FileNotFoundError, LayerManifestError, UnicodeDecodeError, ValueError):
        return frozenset()
    return frozenset(
        entry.digest for entry in entries if not entry.directory and entry.digest
    )


async def reachable_digests(
    session: AsyncSession,
    storage: ObjectStorage,
    *,
    exclude_job_ids: frozenset[UUID] = frozenset(),
) -> set[str]:
    """Every digest safe from deletion right now: every live root, plus every
    leaf a still-decodable live root's manifest names."""
    roots = await live_root_digests(session, exclude_job_ids=exclude_job_ids)
    reachable = set(roots)
    for root in roots:
        reachable |= await expand_manifest_leaves(storage, root)
    return reachable


async def purged_job_manifest_digests(session: AsyncSession, job_id: UUID) -> list[str]:
    """*job_id*'s own tree-root digests (`output_digest` per phase), deduped,
    in phase order -- deleted at purge time, or read back by a later sweep."""
    rows = await session.scalars(
        sa.select(JobProviderPhase.output_digest)
        .where(
            JobProviderPhase.job_id == job_id,
            JobProviderPhase.output_digest.is_not(None),
        )
        .order_by(JobProviderPhase.phase)
    )
    seen: list[str] = []
    for digest in rows:
        if digest is not None and digest not in seen:
            seen.append(digest)
    return seen


async def delete_unreferenced_job_manifests(
    session: AsyncSession, storage: ObjectStorage, job_id: UUID
) -> int:
    """459: delete *job_id*'s own tree-root manifests -- never their leaves,
    which the sweep reclaims later -- skipping one a live row still names."""
    digests = await purged_job_manifest_digests(session, job_id)
    if not digests:
        return 0
    live = await live_root_digests(session, exclude_job_ids=frozenset({job_id}))
    deleted = 0
    for digest in digests:
        if digest in live:
            continue
        if await storage.delete(digest):
            deleted += 1
    return deleted


@dataclass(frozen=True, slots=True)
class UnreferencedDigest:
    digest: str
    size_bytes: int
    #: True when this digest is a leaf (or root) of a job this deployment has
    #: recorded as purged and can still trace back; False when nothing in the
    #: database explains it at all.
    from_purged_run: bool


@dataclass(frozen=True, slots=True)
class SweepReport:
    scanned: int = 0
    scanned_bytes: int = 0
    referenced: int = 0
    unreferenced: list[UnreferencedDigest] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    deleted_bytes: int = 0


async def _purged_run_leaves(
    session: AsyncSession, storage: ObjectStorage
) -> dict[str, None]:
    """Every digest a purged job's still-present manifest names (a pre-459
    purge); a reclaimed root's leaves surface as plain orphans instead."""
    purged_job_ids = list(
        await session.scalars(
            sa.select(JobSubmission.job_id).where(JobSubmission.purged_at.is_not(None))
        )
    )
    owned: dict[str, None] = {}
    for job_id in purged_job_ids:
        for root in await purged_job_manifest_digests(session, job_id):
            if root in owned:
                continue
            owned[root] = None
            for leaf in await expand_manifest_leaves(storage, root):
                owned.setdefault(leaf, None)
    return owned


async def sweep_content_store(
    session: AsyncSession,
    storage: ObjectStorage,
    *,
    limit: int | None = None,
    delete: bool = False,
) -> SweepReport:
    """Dry run by default: report every `sha256/` object no live reference
    reaches. `delete=True` removes only the ones this pass can still trace to
    a purged run's own tree; anything else unreferenced is reported, not removed."""
    purged_job_ids = frozenset(
        await session.scalars(
            sa.select(JobSubmission.job_id).where(JobSubmission.purged_at.is_not(None))
        )
    )
    reachable = await reachable_digests(
        session, storage, exclude_job_ids=purged_job_ids
    )
    purged_owned = await _purged_run_leaves(session, storage)

    scanned = 0
    scanned_bytes = 0
    referenced = 0
    unreferenced: list[UnreferencedDigest] = []
    deleted: list[str] = []
    deleted_bytes = 0
    async for digest in storage.iter_digests():
        if limit is not None and scanned >= limit:
            break
        scanned += 1
        try:
            size = await storage.stat(digest)
        except FileNotFoundError:
            continue  # raced with something else's delete between list and stat
        scanned_bytes += size
        if digest in reachable:
            referenced += 1
            continue
        from_purged = digest in purged_owned
        unreferenced.append(UnreferencedDigest(digest, size, from_purged))
        if delete and from_purged and await storage.delete(digest):
            deleted.append(digest)
            deleted_bytes += size
    return SweepReport(
        scanned=scanned,
        scanned_bytes=scanned_bytes,
        referenced=referenced,
        unreferenced=unreferenced,
        deleted=deleted,
        deleted_bytes=deleted_bytes,
    )
