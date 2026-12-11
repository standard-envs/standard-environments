"""459: reclaim a purged run's tree from every content store this deployment
writes; the reference registry is read off the schema's own `digest_check`s."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.base import PG_DIGEST_REGEX, Base
from ge_api.db.tables import (
    Analysis,
    ContentScan,
    DeletedAnalysisTree,
    JobProviderPhase,
    JobSubmission,
)
from ge_api.db.tables.skill2env import Skill2EnvGeneration
from ge_api.services.cli_evidence_policy import PROJECTION_KEY
from ge_api.services.cli_evidence_storage import private_storage_scope
from ge_api.services.run_outputs import handle_output_digests
from ge_core.config import Settings
from ge_core.layer_manifest import MANIFEST_HEAD, decode_layer_manifest
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

_BARE_DIGEST = re.compile(PG_DIGEST_REGEX)
#: `PG_DIGEST_REGEX` is anchored; unwrapped so it can sit inside a larger pattern.
_DIGEST_BODY = PG_DIGEST_REGEX.strip("^$")
#: `cas:<digest>:<job_id>` (182), or a bare `cas:<digest>` (a CLI snapshot, SN-U9).
_WRAPPED_DIGEST = re.compile(rf"^cas:({_DIGEST_BODY})(?::|$)")
#: A CLI import's `output_dir` ends in the retained bundle's digest as a path part.
_PATH_DIGEST = re.compile(r"(?:^|/)sha256-([0-9a-f]{64})/?$")
#: CLI-import projection keys whose values are snapshot roots (`cli_evidence_policy`).
_PROJECTION_DIGEST_KEYS = ("private_snapshot_digest", "public_snapshot_digest")
#: How many unreferenced digests a report keeps as examples, per class.
REPORT_SAMPLE_SIZE = 50
#: A staging object older than this belongs to a write that died (SN-KTD2).
STAGING_SWEEP_AGE = timedelta(days=1)
_TERMINAL = frozenset({RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED})

#: Digest columns the schema does not `digest_check` (they predate it or wrap the
#: digest), and whose owning job's purge drops them from the live set.
_SUBMISSION_ROOT_COLUMNS: tuple[sa.ColumnElement[Any], ...] = (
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
_JOB_SCOPED_COLUMNS = (
    JobProviderPhase.__table__.c.output_digest,
    *_SUBMISSION_ROOT_COLUMNS,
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


async def _live_handle_digests(session: AsyncSession) -> set[str]:
    """Unpurged jobs' handle roots (471): a job whose ingest never ran has no
    phase row, and `phase_output_digests` still serves what the handle names."""
    handles = await session.scalars(
        sa.select(JobSubmission.external_ref).where(
            JobSubmission.purged_at.is_(None), JobSubmission.external_ref.is_not(None)
        )
    )
    return {
        digest
        for handle in handles
        for digest in handle_output_digests(handle).values()
        if digest and _BARE_DIGEST.fullmatch(digest)
    }


async def _skill2env_evidence_digests(session: AsyncSession) -> set[str]:
    """Keep every generation's receipts across repeated validation."""
    generations = await session.scalars(sa.select(Skill2EnvGeneration.candidates))
    return {
        digest
        for candidates in generations
        for candidate in candidates
        if isinstance(digest := candidate.get("evidence_digest"), str)
        and _BARE_DIGEST.fullmatch(digest)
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
    return (
        roots
        | await _live_handle_digests(session)
        | await _skill2env_evidence_digests(session)
    )


async def _read_whole(storage: ObjectStorage, digest: str) -> bytes:
    """Every byte of one object: a limit would hide what it names from the sweep."""
    size = await storage.stat(digest)
    return await storage.get_prefix(digest, size) if size else b""


async def expand_manifest_leaves(storage: ObjectStorage, digest: str) -> frozenset[str]:
    """*digest*'s file blobs when it is a layer manifest in *storage*, else none.
    A failed read raises, so it never passes for a manifest that names nothing."""
    head = MANIFEST_HEAD.encode()
    try:
        if await storage.get_prefix(digest, len(head)) != head:
            return frozenset()
        raw = await _read_whole(storage, digest)
    except FileNotFoundError:
        return frozenset()
    try:
        entries = decode_layer_manifest(raw)
    except ValueError:  # every decode refusal; `LayerManifestError` is one
        return frozenset()
    return frozenset(
        entry.digest for entry in entries if not entry.directory and entry.digest
    )


async def reachable_digests(
    session: AsyncSession, storage: ObjectStorage, *, exclude_purged: bool = False
) -> set[str]:
    """Every live root, plus every leaf a live root's manifest in *storage* names."""
    roots = await live_root_digests(session, exclude_purged=exclude_purged)
    for digest in await _skill2env_evidence_digests(session):
        try:
            raw = await _read_whole(storage, digest)
        except FileNotFoundError:
            continue
        try:
            receipt = json.loads(raw)
            references = [
                receipt[section].get(key)
                for section, key in (
                    ("project_input", "snapshot_digest"),
                    ("project_world", "build_evidence_digest"),
                    ("world_identity", "build_evidence_digest"),
                )
                if isinstance(receipt, dict) and isinstance(receipt.get(section), dict)
            ]
        except (ValueError, AttributeError):
            continue
        roots |= {
            ref
            for ref in references
            if isinstance(ref, str) and _BARE_DIGEST.fullmatch(ref)
        }
    reachable = set(roots)
    for root in roots:
        reachable |= await expand_manifest_leaves(storage, root)
    return reachable


async def purged_job_manifest_digests(
    session: AsyncSession,
    job_id: UUID,
    *,
    private_scope: str | None = None,
    include_unscoped_private: bool = True,
    private_only: bool = False,
) -> list[str]:
    """Return phase, handle and imported snapshot roots retained by this tombstone."""
    rows = await session.execute(
        sa.select(JobProviderPhase.phase, JobProviderPhase.output_digest)
        .where(JobProviderPhase.job_id == job_id)
        .order_by(JobProviderPhase.phase)
    )
    digests: dict[str, str | None] = {phase: digest for phase, digest in rows}
    external_ref = await session.scalar(
        sa.select(JobSubmission.external_ref).where(JobSubmission.job_id == job_id)
    )
    for name, digest in handle_output_digests(external_ref).items():
        if not digests.get(name):
            digests[name] = digest
    if private_only:
        digests = {}
    seen: list[str] = []
    for digest in digests.values():
        if digest and _BARE_DIGEST.fullmatch(digest) and digest not in seen:
            seen.append(digest)
    snapshot_values = (
        await session.execute(
            sa.select(
                *_SUBMISSION_ROOT_COLUMNS,
                JobSubmission.harbor_job_config[PROJECTION_KEY][
                    "private_storage_scope"
                ].astext,
            ).where(JobSubmission.job_id == job_id)
        )
    ).first()
    scope = snapshot_values[-1] if snapshot_values else None
    for column, value in zip(
        _SUBMISSION_ROOT_COLUMNS, snapshot_values or (), strict=False
    ):
        is_private = column.key == "private_snapshot_digest"
        if private_only and not is_private:
            continue
        if is_private and (
            (scope is not None and scope != private_scope)
            or (scope is None and not include_unscoped_private)
        ):
            continue
        digest = _extract_digest(value) if value else None
        if digest and digest not in seen:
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
    """What one sweep pass found and removed."""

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
    #: Crash-left `put_stream` staging objects removed (delete runs only).
    staging_deleted: int = 0


class SweepRefused(RuntimeError):
    """Destructive cleanup needs stopped publishers across every shared store."""


async def active_job_count(session: AsyncSession) -> int:
    """Runs and analyses still writing: a report filed mid-sweep may reuse a leaf."""
    runs = await session.scalar(
        sa.select(sa.func.count())
        .select_from(JobSubmission)
        .where(JobSubmission.status.notin_(_TERMINAL))
    )
    reports = await session.scalar(
        sa.select(sa.func.count())
        .select_from(Analysis)
        .where(Analysis.status == AnalysisStatus.QUEUED)
    )
    return (runs or 0) + (reports or 0)


async def _own_tree(
    storage: ObjectStorage, root: str, roots: set[str], owned: dict[str, None]
) -> None:
    """Add *root* and every leaf its manifest names to the digests a delete may take."""
    if root in roots:
        return
    owned[root] = None
    roots.add(root)
    for leaf in await expand_manifest_leaves(storage, root):
        owned.setdefault(leaf, None)


async def _purged_run_leaves(
    session: AsyncSession, storage: ObjectStorage, *, store: str = "default"
) -> tuple[frozenset[str], dict[str, None]]:
    """Purged jobs' and deleted analyses' root manifests in *storage*, and every
    digest they name."""
    owned: dict[str, None] = {}
    roots: set[str] = set()
    try:
        scope = private_storage_scope(storage, None)
    except ValueError:
        scope = None
    for job_id in list(await session.scalars(_purged_job_ids())):
        for root in await purged_job_manifest_digests(
            session,
            job_id,
            private_scope=scope,
            include_unscoped_private=store == "default",
            private_only=store.startswith("protected:"),
        ):
            await _own_tree(storage, root, roots, owned)
    if store == "default":
        # Deleted analyses' reports live only in the default store (`store_report`).
        for root in await session.scalars(
            sa.select(DeletedAnalysisTree.manifest_digest)
        ):
            await _own_tree(storage, root, roots, owned)
    return frozenset(roots), owned


async def sweep_content_store(
    session: AsyncSession,
    storage: ObjectStorage,
    *,
    store: str = "default",
    limit: int | None = None,
    delete: bool = False,
    writers_stopped: bool = False,
) -> SweepReport:
    """Report unreferenced blobs; confirmed maintenance deletes purged/deleted trees,
    with roots kept until every leaf has been scanned."""
    if delete and not writers_stopped:
        raise SweepRefused(
            "stop all CAS writers across deployments before destructive cleanup; "
            "confirm with writers_stopped=True (--writers-stopped in the CLI)"
        )
    # This count is a secondary check, not a publication lock: uploads precede rows.
    if delete and (active := await active_job_count(session)):
        raise SweepRefused(
            f"{active} run(s) or queued analyses are not terminal; sweep when idle"
        )
    deleted_trees = (
        (
            await session.execute(
                sa.select(
                    DeletedAnalysisTree.manifest_digest, DeletedAnalysisTree.deleted_at
                )
            )
        ).all()
        if delete and store == "default"
        else []
    )
    reachable = await reachable_digests(session, storage, exclude_purged=True)
    purged_roots, purged_owned = await _purged_run_leaves(session, storage, store=store)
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
        if deleted_trees:
            # A renewed root waits for another pass, even when its digest is shared.
            await session.execute(
                sa.delete(DeletedAnalysisTree).where(
                    sa.tuple_(
                        DeletedAnalysisTree.manifest_digest,
                        DeletedAnalysisTree.deleted_at,
                    ).in_(deleted_trees)
                )
            )
            await session.flush()
    if report.deleted and store == "default":
        # Review note: a sweep that dies after deleting bytes and before its caller
        # commits keeps their verdicts, as it keeps DeletedAnalysisTree rows above;
        # it is an operator's confirmed run with writers stopped, so these rows go in
        # the same transaction. A verdict stands for bytes the store holds.
        await session.execute(
            sa.delete(ContentScan).where(
                ContentScan.digest
                == sa.any_(sa.literal(report.deleted, sa.ARRAY(sa.Text)))
            )
        )
        await session.flush()
    if delete:
        report.staging_deleted = await storage.sweep_staging(
            older_than=STAGING_SWEEP_AGE
        )
    return report


async def configured_content_stores(
    settings: Settings, default_storage: ObjectStorage
) -> AsyncIterator[tuple[str, ObjectStorage]]:
    """Default CAS and configured protected originals; the GCP Batch bucket holds no
    content-addressed trees (#710), so the sweep never walks it."""
    yield "default", default_storage
    from ge_api.services.cli_evidence_storage import build_private_evidence_storage
    from ge_api.settings import get_api_settings

    api_settings = get_api_settings()
    if api_settings.protected_evidence_storage is not None:
        protected = build_private_evidence_storage(
            settings, api_settings, default_storage
        )
        scope = private_storage_scope(default_storage, protected)
        if scope != private_storage_scope(default_storage, None):
            yield "protected:" + scope, protected
