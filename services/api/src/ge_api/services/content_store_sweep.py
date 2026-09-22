"""459: reclaim a purged run's tree from every content store this deployment
writes; the reference registry is read off the schema's own `digest_check`s."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import PG_DIGEST_REGEX, Base
from ge_api.db.tables import JobProviderPhase, JobSubmission
from ge_api.services.cli_evidence_policy import PROJECTION_KEY
from ge_api.services.run_outputs import REMOTE_PHASE_LANES
from ge_core.config import Settings
from ge_core.layer_manifest import LayerManifestError, decode_layer_manifest
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

_BARE_DIGEST = re.compile(PG_DIGEST_REGEX)
#: `PG_DIGEST_REGEX` is anchored; unwrapped so it can sit inside a larger pattern.
_DIGEST_BODY = PG_DIGEST_REGEX.strip("^$")
#: `cas:<digest>:<job_id>` (182): a retained digest and whose CAS layout it uses.
_WRAPPED_DIGEST = re.compile(rf"^cas:({_DIGEST_BODY}):")
#: A CLI import's `output_dir` ends in the retained bundle's digest as a path part.
_PATH_DIGEST = re.compile(r"(?:^|/)sha256-([0-9a-f]{64})/?$")
#: CLI-import projection keys whose values are snapshot roots (`cli_evidence_policy`).
_PROJECTION_DIGEST_KEYS = ("private_snapshot_digest", "public_snapshot_digest")
#: A layer manifest is small JSON; anything larger is an archive, not a tree.
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
#: How many unreferenced digests a report keeps as examples, per class.
REPORT_SAMPLE_SIZE = 50
_TERMINAL = frozenset({RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED})

#: Digest columns the schema does not `digest_check` (they predate it or wrap the
#: digest), and whose owning job's purge drops them from the live set.
_JOB_SCOPED_COLUMNS: tuple[sa.ColumnElement[Any], ...] = (
    JobProviderPhase.__table__.c.output_digest,
    JobSubmission.__table__.c.retained_output_ref,
    JobSubmission.__table__.c.source_evidence_digest,
    JobSubmission.__table__.c.output_dir,
    *(
        JobSubmission.__table__.c.harbor_job_config[PROJECTION_KEY][key].astext.label(
            key
        )
        for key in _PROJECTION_DIGEST_KEYS
    ),
)


def _purged_job_ids() -> sa.Select[tuple[UUID]]:
    return sa.select(JobSubmission.job_id).where(JobSubmission.purged_at.is_not(None))


def _extract_digest(value: str) -> str | None:
    """The digest *value* names: bare, wrapped (182) or a path part; else None."""
    if _BARE_DIGEST.fullmatch(value):
        return value
    match = _WRAPPED_DIGEST.match(value) or _PATH_DIGEST.search(value)
    return (
        match.group(1)
        if match and match.group(1).startswith("sha256:")
        else f"sha256:{match.group(1)}"
        if match
        else None
    )


def digest_check_columns() -> list[sa.ColumnElement[Any]]:
    """Every column `digest_check` constrains to `sha256:<hex>`, off `Base.metadata`."""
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
    session: AsyncSession, column: sa.ColumnElement[Any], *, exclude_purged: bool
) -> set[str]:
    stmt = sa.select(column).where(column.is_not(None)).distinct()
    table = next(iter(sa.select(column).get_final_froms()))
    if exclude_purged and "job_id" in table.columns:
        stmt = stmt.where(table.c.job_id.notin_(_purged_job_ids()))
    values = await session.scalars(stmt)
    digests: set[str] = set()
    for value in values:
        digest = _extract_digest(value)
        if digest:
            digests.add(digest)
    return digests


def _handle_digests(external_ref: str | None) -> dict[str, str | None]:
    """The agent/grader `output_digest` a runner handle carries, by phase."""
    digests: dict[str, str | None] = {}
    try:
        reference = json.loads(external_ref or "{}")
        for name in ("agent", "grader"):
            record = reference.get(name)
            if isinstance(record, dict):
                digests[name] = record.get("output_digest")
    except (ValueError, TypeError, AttributeError):
        pass
    return digests


async def _live_handle_digests(session: AsyncSession) -> set[str]:
    """Unpurged jobs' handle roots (471): a job whose ingest never ran has no
    phase row, and `run_outputs` still serves the tree the handle names."""
    handles = await session.scalars(
        sa.select(JobSubmission.external_ref).where(
            JobSubmission.purged_at.is_(None), JobSubmission.external_ref.is_not(None)
        )
    )
    return {
        digest
        for handle in handles
        for digest in _handle_digests(handle).values()
        if digest and _BARE_DIGEST.fullmatch(digest)
    }


async def live_root_digests(
    session: AsyncSession, *, exclude_purged: bool = False
) -> set[str]:
    """Every digest a still-valid row names as a CAS root; *exclude_purged*
    drops purged jobs' own three digest columns."""
    roots: set[str] = set()
    for column in digest_check_columns():
        roots |= await _column_digests(session, column, exclude_purged=False)
    for column in _JOB_SCOPED_COLUMNS:
        roots |= await _column_digests(session, column, exclude_purged=exclude_purged)
    return roots | await _live_handle_digests(session)


async def expand_manifest_leaves(storage: ObjectStorage, digest: str) -> frozenset[str]:
    """*digest*'s file blobs when it is a layer manifest in *storage*; empty
    when absent, an archive, or past `MAX_MANIFEST_BYTES`."""
    try:
        if await storage.stat(digest) > MAX_MANIFEST_BYTES:
            return frozenset()
        entries = decode_layer_manifest(await storage.get_bytes(digest))
    except (FileNotFoundError, LayerManifestError, UnicodeDecodeError, ValueError):
        return frozenset()
    return frozenset(
        entry.digest for entry in entries if not entry.directory and entry.digest
    )


async def reachable_digests(
    session: AsyncSession, storage: ObjectStorage, *, exclude_purged: bool = False
) -> set[str]:
    """Every live root, plus every leaf a live root's manifest in *storage* names."""
    roots = await live_root_digests(session, exclude_purged=exclude_purged)
    reachable = set(roots)
    for root in roots:
        reachable |= await expand_manifest_leaves(storage, root)
    return reachable


async def purged_job_manifest_digests(session: AsyncSession, job_id: UUID) -> list[str]:
    """*job_id*'s tree roots: its phase rows, else the runner handle it kept
    (a job that failed before ingest has the handle only)."""
    rows = await session.execute(
        sa.select(JobProviderPhase.phase, JobProviderPhase.output_digest)
        .where(JobProviderPhase.job_id == job_id)
        .order_by(JobProviderPhase.phase)
    )
    digests: dict[str, str | None] = {phase: digest for phase, digest in rows}
    external_ref = await session.scalar(
        sa.select(JobSubmission.external_ref).where(JobSubmission.job_id == job_id)
    )
    for name, digest in _handle_digests(external_ref).items():
        if not digests.get(name):
            digests[name] = digest
    seen: list[str] = []
    for digest in digests.values():
        if digest and _BARE_DIGEST.fullmatch(digest) and digest not in seen:
            seen.append(digest)
    return seen


@dataclass(frozen=True, slots=True)
class UnreferencedDigest:
    digest: str
    size_bytes: int
    #: Traceable to a purged job's own manifest; False when nothing explains it.
    from_purged_run: bool


@dataclass(slots=True)
class SweepReport:
    store: str = ""
    scanned: int = 0
    scanned_bytes: int = 0
    referenced: int = 0
    from_purged_runs: int = 0
    from_purged_runs_bytes: int = 0
    unknown: int = 0
    unknown_bytes: int = 0
    #: At most `REPORT_SAMPLE_SIZE` examples of each class, not the inventory.
    samples: list[UnreferencedDigest] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    deleted_bytes: int = 0
    truncated: bool = False


class SweepRefused(RuntimeError):
    """`--delete` while a run is live: a concurrent publisher may reuse a digest."""


async def active_job_count(session: AsyncSession) -> int:
    return (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.status.notin_(_TERMINAL))
        )
        or 0
    )


async def _purged_run_leaves(
    session: AsyncSession, storage: ObjectStorage
) -> tuple[frozenset[str], dict[str, None]]:
    """Purged jobs' root manifests in *storage*, and every digest they name."""
    owned: dict[str, None] = {}
    roots: set[str] = set()
    for job_id in list(await session.scalars(_purged_job_ids())):
        for root in await purged_job_manifest_digests(session, job_id):
            if root in owned:
                continue
            owned[root] = None
            roots.add(root)
            for leaf in await expand_manifest_leaves(storage, root):
                owned.setdefault(leaf, None)
    return frozenset(roots), owned


async def sweep_content_store(
    session: AsyncSession,
    storage: ObjectStorage,
    *,
    store: str = "default",
    limit: int | None = None,
    delete: bool = False,
) -> SweepReport:
    """Report every `sha256/` object in *storage* no live reference reaches;
    `delete` removes purged runs' leaves, then their roots after a full scan."""
    if delete and (active := await active_job_count(session)):
        raise SweepRefused(f"{active} run(s) are not terminal; sweep when idle")
    reachable = await reachable_digests(session, storage, exclude_purged=True)
    purged_roots, purged_owned = await _purged_run_leaves(session, storage)
    report = SweepReport(store=store)
    samples: dict[bool, int] = {True: 0, False: 0}
    deferred_roots: list[tuple[str, int]] = []
    async for digest in storage.iter_digests():
        if limit is not None and report.scanned >= limit:
            report.truncated = True
            break
        report.scanned += 1
        try:
            size = await storage.stat(digest)
        except FileNotFoundError:
            continue  # raced with something else's delete between list and stat
        report.scanned_bytes += size
        if digest in reachable:
            report.referenced += 1
            continue
        from_purged = digest in purged_owned
        if from_purged:
            report.from_purged_runs += 1
            report.from_purged_runs_bytes += size
        else:
            report.unknown += 1
            report.unknown_bytes += size
        if samples[from_purged] < REPORT_SAMPLE_SIZE:
            samples[from_purged] += 1
            report.samples.append(UnreferencedDigest(digest, size, from_purged))
        if not delete or not from_purged:
            continue
        if digest in purged_roots:
            deferred_roots.append((digest, size))
        elif await storage.delete(digest):
            report.deleted.append(digest)
            report.deleted_bytes += size
    if not report.truncated:
        for digest, size in deferred_roots:
            if await storage.delete(digest):
                report.deleted.append(digest)
                report.deleted_bytes += size
    return report


async def configured_content_stores(
    settings: Settings, secrets: SecretStore, default_storage: ObjectStorage
) -> AsyncIterator[tuple[str, ObjectStorage]]:
    """Every store a run's tree can land in: the CAS bucket, the gcpbatch
    bucket, and each awsbatch region's bucket per phase."""
    yield "default", default_storage
    estate = settings.gcpbatch
    if "gcpbatch" in REMOTE_PHASE_LANES and estate.bucket and estate.project:
        from google.cloud import storage as gcs

        from ge_core.adapters.factory import load_gcp_worker_credentials
        from ge_core.adapters.gcs_storage import GcsStorage

        _, credentials = await load_gcp_worker_credentials(settings, secrets)
        client = await asyncio.to_thread(
            gcs.Client, project=estate.project, credentials=credentials
        )
        yield (
            f"gcpbatch:{estate.bucket}",
            GcsStorage(
                estate.bucket,
                project=estate.project,
                client=client,
                credentials=credentials,
            ),
        )
    if "awsbatch" in REMOTE_PHASE_LANES:
        from ge_core.adapters.s3_storage import S3Storage
        from ge_core.aws_batch.client import AwsClients

        for region in settings.awsbatch.regions:
            client = await asyncio.to_thread(
                AwsClients(settings.awsbatch).get, "s3", region.region
            )
            for phase in ("agent", "grader"):
                yield (
                    f"awsbatch:{region.bucket}/{phase}",
                    S3Storage(region.bucket, client=client, prefix=phase),
                )
