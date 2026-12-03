"""Imports of a connected repository's committed eval tasks into the owner's private
versions, one folder at a time, trusted on gate results and held by its benchmark."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import text_array
from ge_api.db.tables import (
    CustomBenchmark,
    DraftRevision,
    RepoBenchmark,
    RepoImport,
    RepoImportTask,
    RepoSource,
    Task,
    TaskDraft,
    TaskOwnerTrust,
    User,
    ValidityGateResult,
)
from ge_api.services.bundle_stream import (
    UploadRefused,
    check_listed,
    store_listed_bundle,
)
from ge_api.services.bundles import (
    BundleError,
    PreparedBundle,
    index_prepared_bundle,
    prepare_stored_bundle,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    load_owned,
    replace_owned_tasks,
    require_live,
    require_unpublished,
)
from ge_api.services.human_review_bindings import review_binding
from ge_api.services.owner_trust import TrustRefused, trust_task
from ge_api.services.private_versions import follow_pushed_version
from ge_api.services.repo_blobs import CopiedBlob, copy_blob, kept_blobs, record_blob
from ge_api.services.repo_sources import (
    ManifestReport,
    commit_tree,
    load_repo_source,
    read_sets,
)
from ge_api.services.upload_secrets import (
    check_upload_secrets,
    flagged_stored,
    record_verdicts,
)
from ge_api.services.visibility import set_visibility, visible_to
from ge_core.bundle import (
    MAX_BUNDLE_DECOMPRESSED_BYTES,
    MAX_BUNDLE_ENTRIES,
    LegacyTarballBundle,
)
from ge_core.github_app import (
    GithubApp,
    GithubFileMissing,
    GithubInstallationGone,
    GithubRepositoryUnavailable,
    TreeEntry,
)
from ge_core.human_review import ReviewSettings
from ge_core.layer_manifest import (
    LayerEntry,
    decode_layer_manifest,
    read_layer_manifest,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.repo_manifest import (
    DEFAULT_GATE_EVIDENCE,
    DEFAULT_MANIFEST_PATH,
    MAX_MANIFEST_BYTES,
)
from ge_core.repo_tasks import (
    GITHUB_READS_IN_FLIGHT,
    POINTER_SUFFIX,
    REGULAR_MODES,
    FolderFiles,
    StorePointer,
    at_or_under,
    folder_files,
    parse_pointer,
    pointed_files,
    task_folders,
)
from ge_core.secret_scan import (
    ARCHIVE_SUFFIXES,
    DEFAULT_KEY_PREFIX,
    LeakScan,
    platform_key,
    scan_rules,
)
from ge_core.storage_stream import TooLarge, run_blocking

logger = logging.getLogger(__name__)

#: A gate result larger than this is not read.
MAX_EVIDENCE_BYTES = 64 * 1024
#: A running import older than this is taken for dead: its 126 MB walk took a minute.
STALE_AFTER = timedelta(hours=1)
#: What a folder the workflow never finished says, so the next import retries it.
UNREAD = "this folder could not be read; import again to retry it"


class RepoImportRefused(ValueError):
    """The import cannot start or change: no access, nothing found, or a conflict."""


class RepoImportNotFound(LookupError):
    """No import by that id under that repository."""


class TaskImportRefused(ValueError):
    """One folder cannot become a version; its row records why and it is not retried."""


def pick_set(reports: Sequence[ManifestReport], path: str | None) -> ManifestReport:
    """The eval set whose manifest is at *path*, or the only one when *path* is None;
    `RepoImportRefused` when the repository is unreadable or names no such set."""
    if reports[0].path is None:
        raise RepoImportRefused(reports[0].reason or reports[0].status)
    paths = ", ".join(str(report.path) for report in reports)
    if path is None:
        if len(reports) == 1:
            return reports[0]
        raise RepoImportRefused(
            f"this repository has several eval sets; name one: {paths}"
        )
    for report in reports:
        if report.path == path:
            return report
    raise RepoImportRefused(f"no eval set at {path}; this repository has: {paths}")


async def chosen_set(
    session: AsyncSession, source: RepoSource, github: GithubApp, path: str | None
) -> ManifestReport:
    """The eval set *path* names at the default branch (`pick_set`), after naming the
    set of imports and links made before eval sets."""
    reports = await read_sets(session, source, github)
    report = pick_set(reports, path)
    await resolve_legacy(session, source.source_id, reports)
    return report


def _set_roots(reports: Sequence[ManifestReport]) -> dict[str, str]:
    """Each readable set's tasks folder by path; none when a default-path read with no
    tree (truncated, unlisted, or no commit) hides the other sets."""
    if any(r.path == DEFAULT_MANIFEST_PATH and r.tree is None for r in reports):
        return {}
    return {
        report.path: report.tasks_root()
        for report in reports
        if report.path is not None and report.status != "invalid"
    }


async def name_import(
    session: AsyncSession, imported: RepoImport, reports: Sequence[ManifestReport]
) -> None:
    """Name an import from before eval sets by the one set of *reports* whose folder
    holds every folder it read; left unnamed when none or several do."""
    roots = _set_roots(reports)
    folders = list(
        await session.scalars(
            sa.select(RepoImportTask.path).where(
                RepoImportTask.import_id == imported.import_id
            )
        )
    )
    matches = [
        path
        for path, root in roots.items()
        if folders and all(at_or_under(root, f) for f in folders)
    ]
    if len(matches) == 1:
        imported.manifest_path = matches[0]


async def resolve_legacy(
    session: AsyncSession, source_id: UUID, reports: Sequence[ManifestReport]
) -> None:
    """Name the set of finished imports and links made before eval sets from the default
    branch's *reports*: imports by `name_import`, a link without one by the only set."""
    roots = _set_roots(reports)
    if not roots:
        return
    # A running import keeps its null set until it finishes, beside its null link.
    # Review note (eval sets): a second import of that set can start only if one was
    # running across the deploy; both read the newest commit, and the stale sweep
    # fails a stuck one after an hour.
    legacy = await session.scalars(
        sa.select(RepoImport).where(
            RepoImport.source_id == source_id,
            RepoImport.manifest_path.is_(None),
            RepoImport.state != "running",
        )
    )
    # Review note (eval sets): one folder query per unnamed import is not unbounded;
    # every import since eval sets carries a set, so these are only the older ones.
    for imported in list(legacy):
        await name_import(session, imported, reports)
    await session.flush()
    links = await session.scalars(
        sa.select(RepoBenchmark).where(
            RepoBenchmark.source_id == source_id, RepoBenchmark.manifest_path.is_(None)
        )
    )
    for link in list(links):
        held = await session.get(RepoImport, link.import_id) if link.import_id else None
        path = (
            held.manifest_path
            if held is not None
            else next(iter(roots))
            if len(roots) == 1
            else None
        )
        taken = path is not None and await session.scalar(
            sa.select(RepoBenchmark.benchmark_id).where(
                RepoBenchmark.source_id == source_id,
                RepoBenchmark.manifest_path == path,
            )
        )
        if path is not None and not taken:
            link.manifest_path = path
    await session.flush()


async def start_import(
    session: AsyncSession,
    principal: Principal,
    source_id: UUID,
    github: GithubApp,
    manifest_path: str | None = None,
) -> RepoImport:
    """Record an import of one eval set at the default branch's newest commit, one row
    per task folder; a folder already read at the same git tree keeps that version."""
    source = await load_repo_source(session, principal, source_id)
    report = await chosen_set(session, source, github, manifest_path)
    if report.status == "invalid":
        raise RepoImportRefused(report.reason or report.status)
    if report.commit is None:
        raise RepoImportRefused(f"{source.full_name} has no commit to import")
    manifest = report.manifest
    root = report.tasks_root()
    token = await github.installation_token(
        source.installation_id, source.github_repo_id
    )
    try:
        tree = await commit_tree(report, github, token, source.full_name)
    except (GithubFileMissing, ValueError) as exc:
        raise RepoImportRefused(str(exc)) from exc
    # Review note (PR 804): no folder cap. GitHub truncates a listing past about
    # 100,000 entries (refused above), and folders run one at a time on the worker.
    # A cap is a new refusal, which the principal decides.
    folders = task_folders(tree, root)
    if not folders:
        # Why no manifest was read (several found, say) is the likelier cause here.
        why = (
            f" ({report.reason})"
            if report.status == "missing" and report.reason
            else ""
        )
        raise RepoImportRefused(
            f"no folder under {root}/ holds a task.toml at {report.commit[:7]}{why}"
        )
    evidence = manifest.gate.evidence if manifest else DEFAULT_GATE_EVIDENCE
    allow = manifest.scan.allow if manifest else []
    # Trust was judged on one gate file and the credential check on one allow list, so
    # a reused row must have been read with both.
    earlier = {
        (row.path, row.tree_sha): (row, task)
        for row, task in await session.execute(
            sa.select(RepoImportTask, Task)
            .join(RepoImport, RepoImport.import_id == RepoImportTask.import_id)
            .join(Task, Task.task_id == RepoImportTask.task_id)
            .where(
                RepoImport.source_id == source.source_id,
                RepoImport.gate_evidence == evidence,
                RepoImport.allow_globs == allow,
                RepoImportTask.state == "done",
                Task.review_metadata.is_not(None),
            )
            .order_by(RepoImport.created_at)
        )
    }
    imported = RepoImport(
        source_id=source.source_id,
        commit_sha=report.commit,
        manifest_path=report.path,
        # The clock, not the transaction's `now()`: imports order by when each began.
        created_at=datetime.now(UTC),
        gate_evidence=evidence,
        manifest_digest=report.manifest_digest,
        review_settings=(
            manifest.review.normalized_json() if manifest and manifest.review else None
        ),
        allow_globs=allow,
    )
    await _supersede_stale(session, source.source_id)
    try:
        async with session.begin_nested():
            session.add(imported)
            await session.flush()
    except sa.exc.IntegrityError as exc:
        raise RepoImportRefused(
            "an import of this eval set is already running"
        ) from exc
    for folder in folders:
        prior, prior_task = earlier.get((folder.path, folder.tree_sha), (None, None))
        binding = None
        if prior_task is not None:
            try:
                binding = review_binding(
                    prior_task.review_metadata or {}, prior_task.digest, imported
                )
            except ValueError:
                # Its defaults left the manifest: a fresh read fails only this folder.
                prior, prior_task = None, None
        trusted, reason = False, None
        if prior is not None and prior.task_id is not None:
            # Older imports named a missing gate file; versions now run without one.
            reason = (
                None if prior.reason == f"no {evidence} in the folder" else prior.reason
            )
            reason = reason or await _schema_reason(session, prior.task_id)
            # Not reread, but trust granted or accepted since then still shows.
            trusted, reason = await _standing(
                session, prior.task_id, prior.trusted, reason
            )
        session.add(
            RepoImportTask(
                import_id=imported.import_id,
                path=folder.path,
                tree_sha=folder.tree_sha,
                state="done" if prior else "pending",
                task_id=prior.task_id if prior else None,
                trusted=trusted,
                reason=reason,
                review_snapshot=binding.snapshot if binding else None,
                machine_result_role=binding.machine_result_role
                if binding
                else "task_score",
            )
        )
    await session.flush()
    return imported


async def _schema_reason(session: AsyncSession, task_id: UUID) -> str | None:
    """Why the folder is flagged when its version failed the server's schema check,
    which keeps it from running even with no gate file."""
    gate = await session.get(ValidityGateResult, task_id)
    if gate is not None and not gate.schema_valid:
        return "the version failed the server's schema check, so it does not run"
    return None


async def _standing(
    session: AsyncSession, task_id: UUID, trusted: bool, reason: str | None
) -> tuple[bool, str | None]:
    """A version's trust as admission sees it now: accepted, or held by a receipt
    when this read's own gate result was refused."""
    task = await session.get_one(Task, task_id)
    if task.state is ReviewState.ACCEPTED:
        return True, "accepted after review, so it runs without a gate result"
    if not trusted and await session.get(TaskOwnerTrust, task_id) is not None:
        if reason is None:
            return True, "trusted by an earlier gate result"
        return True, (
            f"trusted by an earlier gate result; this commit's was refused: {reason}"
        )
    return trusted, reason


async def _supersede_stale(session: AsyncSession, source_id: UUID) -> None:
    """Fail every running import past `STALE_AFTER`, whose workflow never started or
    died, so none holds its eval set's one running slot."""
    stale_imports = await session.scalars(
        sa.select(RepoImport)
        .where(
            RepoImport.source_id == source_id,
            RepoImport.state == "running",
            RepoImport.created_at < datetime.now(UTC) - STALE_AFTER,
        )
        .with_for_update()
    )
    for stale in list(stale_imports):
        stale.state = "failed"
        stale.reason = "superseded: it was still running an hour after it started"
        stale.finished_at = datetime.now(UTC)
        await _close_unread(session, stale.import_id)


async def pending_paths(
    session: AsyncSession,
    import_id: UUID,
    after: str | None = None,
    limit: int | None = None,
) -> list[str]:
    """The folders of a running import still to read, by path, past *after* and at
    most *limit* of them (a workflow run's page)."""
    query = (
        sa.select(RepoImportTask.path)
        .join(RepoImport, RepoImport.import_id == RepoImportTask.import_id)
        .where(
            RepoImportTask.import_id == import_id,
            RepoImportTask.state == "pending",
            RepoImport.state == "running",
        )
        .order_by(RepoImportTask.path)
        .limit(limit)
    )
    if after is not None:
        query = query.where(RepoImportTask.path > after)
    return list(await session.scalars(query))


@dataclass(frozen=True, slots=True)
class _Source:
    """What a folder read needs from its import and repository, copied out of the
    session so no transaction stays open while GitHub and the store are read."""

    source_id: UUID
    owner_id: str
    installation_id: int
    github_repo_id: int
    full_name: str
    github_user_id: int
    commit_sha: str
    gate_evidence: str
    owner_role: Role = Role.CONTRIBUTOR
    review_settings: ReviewSettings | None = None
    allow: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FolderRead:
    """A folder's files stored and checked, ready to index: its bundle, and its gate
    result document, why that was not read, or None when it has none."""

    prepared: PreparedBundle
    gate: dict[str, Any] | str | None


def _is_archive(path: str) -> bool:
    """Whether *path* is an archive, whose byte findings an import does not report."""
    return path.lower().endswith(ARCHIVE_SUFFIXES)


async def _running_source(session: AsyncSession, import_id: UUID) -> _Source | None:
    """The import's repository values while the import runs; None once it does not."""
    imported = await session.get_one(RepoImport, import_id, populate_existing=True)
    if imported.state != "running":
        return None
    source = await session.get_one(RepoSource, imported.source_id)
    owner_role = (
        await session.scalar(
            sa.select(User.role).where(User.user_id == source.owner_id)
        )
        or Role.CONTRIBUTOR
    )
    return _Source(
        source_id=source.source_id,
        owner_id=source.owner_id,
        owner_role=owner_role,
        installation_id=source.installation_id,
        github_repo_id=source.github_repo_id,
        full_name=source.full_name,
        github_user_id=source.github_user_id,
        commit_sha=imported.commit_sha,
        gate_evidence=imported.gate_evidence,
        review_settings=ReviewSettings.model_validate(imported.review_settings)
        if imported.review_settings is not None
        else None,
        allow=tuple(imported.allow_globs),
    )


async def _readable_token(github: GithubApp, source: _Source) -> str:
    """A token for the repository once its owner may still read it on GitHub."""
    token = await github.installation_token(
        source.installation_id, source.github_repo_id
    )
    if not await github.can_read(token, source.full_name, source.github_user_id):
        raise TaskImportRefused(
            f"the owner no longer has access to {source.full_name} on GitHub"
        )
    return token


async def _copy_blobs(
    session: AsyncSession,
    storage: ObjectStorage,
    github: GithubApp,
    token: str,
    source: _Source,
    entries: Sequence[TreeEntry],
    scanned: AbstractSet[str],
    key_prefix: str,
    reads: asyncio.Semaphore | None,
    *,
    skip_refused: bool = False,
) -> dict[str, StoredObject]:
    """Copy each of *entries* (one per blob sha) from GitHub into the store, scanning
    *scanned*, and keep each whose bytes hash to its sha; returns the copies by sha."""
    platform = platform_key(key_prefix)
    rules = scan_rules(platform)

    async def copy(entry: TreeEntry) -> tuple[TreeEntry, CopiedBlob | None]:
        """One blob's copy under a GitHub read slot; None when skipped as refused."""
        scan = LeakScan("", platform) if entry.sha in scanned else None
        async with reads or contextlib.nullcontext():
            try:
                return entry, await copy_blob(
                    storage, github, token, source.full_name, entry, scan
                )
            except (ValueError, GithubFileMissing):
                if not skip_refused:
                    raise
            except httpx.HTTPStatusError as exc:
                if not skip_refused or _retryable(exc.response):
                    raise
            return entry, None

    waiting = iter(entries)
    copies: set[asyncio.Future[tuple[TreeEntry, CopiedBlob | None]]] = set()
    found: dict[str, StoredObject] = {}
    try:
        while True:
            # No more copies than read slots exist at once, however many blobs wait.
            while len(copies) < GITHUB_READS_IN_FLIGHT:
                if (entry := next(waiting, None)) is None:
                    break
                copies.add(asyncio.ensure_future(copy(entry)))
            if not copies:
                break
            done, copies = await asyncio.wait(
                copies, return_when=asyncio.FIRST_COMPLETED
            )
            # Every copy in the batch is settled before the first failure is raised.
            failed = [error for task in done if (error := task.exception()) is not None]
            for finished in done:
                if finished.exception() is None:
                    await _keep_copy(session, source, rules, found, *finished.result())
            if failed:
                raise failed[0]
    finally:
        for pending in copies:
            pending.cancel()
        await asyncio.gather(*copies, return_exceptions=True)
    return found


async def _keep_copy(
    session: AsyncSession,
    source: _Source,
    rules: str,
    found: dict[str, StoredObject],
    entry: TreeEntry,
    copied: CopiedBlob | None,
) -> None:
    """Record one finished copy in *found* and its scan's verdict under *rules*, keep
    it when verified, and commit."""
    if copied is None:
        return
    found[entry.sha] = copied.stored
    if copied.flagged is not None:
        key = (copied.stored.digest, copied.stored.size_bytes)
        await record_verdicts(session, rules, {key: copied.flagged})
    if copied.verified:
        # Review note (PR 1288): every verified blob is kept, a refused folder's too; an
        # accepted folder keeps the same bytes as a version, and deleting the source
        # drops the rows. A prompt read of a blob over the cap serves this copy where
        # main streamed it from GitHub (`committed_blob`), so none is newly refused.
        await record_blob(session, source.source_id, entry.sha, copied.stored)
    else:
        # Imported as read, as before; never kept, so nothing reuses it.
        logger.warning(
            "GitHub returned other bytes for blob %s in %s",
            entry.sha,
            source.full_name,
        )
    # Review note (Codex security, PR 1288): one commit per GitHub blob read, so commits
    # never outpace those reads (`GITHUB_READS_IN_FLIGHT` per worker, under GitHub's
    # limits, about 900 a minute here); a prefetch its time limit stops keeps each copy.
    await session.commit()


def _allowed_pointer_manifests_query(
    owner_id: str, owner_role: Role, digests: AbstractSet[str]
) -> sa.CompoundSelect[tuple[str | None]]:
    """Query manifests on tasks readable by *owner_id*, drafts, or fork parents."""
    wanted = sa.any_(text_array(sorted(digests)))
    principal = Principal(user_id=owner_id, role=owner_role)
    fork_task = aliased(Task)
    visible_tasks = sa.select(Task.archive_digest).where(
        Task.archive_digest == wanted,
        visible_to(principal),
    )
    own_drafts = (
        sa.select(DraftRevision.manifest_digest)
        .join(TaskDraft, TaskDraft.draft_id == DraftRevision.draft_id)
        .where(
            TaskDraft.contributor_id == owner_id,
            DraftRevision.manifest_digest == wanted,
        )
    )
    # Review note (STA-79): `tasks.digest` has a global UNIQUE constraint (`tasks.py`),
    # so joining on `forked_from_digest == Task.digest` identifies the exact parent row.
    fork_parents = (
        sa.select(Task.archive_digest)
        .join(fork_task, fork_task.forked_from_digest == Task.digest)
        .where(
            fork_task.contributor_id == owner_id,
            fork_task.forked_from_digest.is_not(None),
            Task.archive_digest == wanted,
        )
    )
    draft_fork_parents = (
        sa.select(Task.archive_digest)
        .join(TaskDraft, TaskDraft.forked_from_digest == Task.digest)
        .where(
            TaskDraft.contributor_id == owner_id,
            TaskDraft.forked_from_digest.is_not(None),
            Task.archive_digest == wanted,
        )
    )
    return sa.union(visible_tasks, own_drafts, fork_parents, draft_fork_parents)


async def _allowed_pointer_manifests(
    session: AsyncSession,
    owner_id: str,
    owner_role: Role,
    digests: AbstractSet[str],
) -> set[str]:
    """Return which *digests* *owner_id*'s repository import may name in a pointer."""
    if not digests:
        return set()
    if Principal(user_id=owner_id, role=owner_role).is_admin:
        return set(digests)
    rows = await session.scalars(
        _allowed_pointer_manifests_query(owner_id, owner_role, digests)
    )
    return {digest for digest in rows if digest is not None}


async def _pointer_bytes(
    storage: ObjectStorage,
    entry: TreeEntry,
    kept: Mapping[str, StoredObject],
    *,
    github: GithubApp | None = None,
    token: str | None = None,
    full_name: str | None = None,
    reads: asyncio.Semaphore | None = None,
) -> bytes:
    """A pointer's bytes from its kept copy, or read from GitHub without storing it."""
    if (stored := kept.get(entry.sha)) is not None:
        # Review note (PR 1288): a prefix read, unverified; only an altered store object
        # could differ from its digest, and every run's read checks each digest.
        if stored.size_bytes == 0:
            return b""
        return await storage.get_prefix(stored.digest, stored.size_bytes)
    if github is None or token is None or full_name is None:
        raise ValueError(f"{entry.path} is not kept")
    raw = bytearray()
    async with (
        reads or contextlib.nullcontext(),
        aclosing(github.blob(token, full_name, entry.sha)) as chunks,
    ):
        async for chunk in chunks:
            raw += chunk
            if len(raw) > MAX_MANIFEST_BYTES:
                raise ValueError(f"{entry.path} is over {MAX_MANIFEST_BYTES} bytes")
    return bytes(raw)


async def _pointed(
    session: AsyncSession,
    storage: ObjectStorage,
    owner_id: str,
    owner_role: Role,
    files: Sequence[TreeEntry],
    kept: Mapping[str, StoredObject],
    *,
    github: GithubApp | None = None,
    token: str | None = None,
    full_name: str | None = None,
    reads: asyncio.Semaphore | None = None,
    parsed: Sequence[tuple[TreeEntry, StorePointer]] | None = None,
    allowed: AbstractSet[str] | None = None,
) -> dict[str, TreeEntry]:
    """The files the folder's `*.cas.toml` pointers name in the content store, by path;
    ValueError for a bad pointer, an unowned/missing manifest or a duplicate path."""
    committed = {entry.path for entry in files}
    if parsed is None:
        parsed = [
            (
                entry,
                parse_pointer(
                    entry.path,
                    await _pointer_bytes(
                        storage,
                        entry,
                        kept,
                        github=github,
                        token=token,
                        full_name=full_name,
                        reads=reads,
                    ),
                ),
            )
            for entry in files
            if entry.path.endswith(POINTER_SUFFIX)
        ]
    if not parsed:
        return {}
    # STA-79 (2026-12-03): supersedes the 2026-10-14 no-owner-check note; non-admin
    # sources resolve only readable task, own draft, or fork-parent manifests.
    if allowed is None:
        allowed = await _allowed_pointer_manifests(
            session, owner_id, owner_role, {pointer.manifest for _, pointer in parsed}
        )
        await session.commit()
    found: dict[str, TreeEntry] = {}
    for entry, pointer in parsed:
        if pointer.manifest not in allowed:
            raise ValueError(
                f"{entry.path}: {pointer.manifest} is not in the content store"
            )
        try:
            manifest = await read_layer_manifest(storage, pointer.manifest)
        except FileNotFoundError as exc:
            raise ValueError(
                f"{entry.path}: {pointer.manifest} is not in the content store"
            ) from exc
        # On the blocking pool: a 100,000-entry manifest takes about a second of CPU.
        decoded = await run_blocking(decode_layer_manifest, manifest)
        for named in pointed_files(entry.path, pointer, decoded):
            if named.path in committed or named.path in found:
                raise ValueError(
                    f"{named.path} is both committed and named by a pointer"
                )
            found[named.path] = named
            # The bundle's own entry cap, met here so no later manifest is read.
            if len(committed) + len(found) > MAX_BUNDLE_ENTRIES:
                raise ValueError(f"bundle has more than {MAX_BUNDLE_ENTRIES} entries")
    return found


def _layer(entry: TreeEntry) -> LayerEntry:
    """A tree entry as a layer entry by git sha, for limits read off the tree."""
    return LayerEntry(entry.path, entry.sha, entry.size, mode=REGULAR_MODES[entry.mode])


def _check_limits(entries: Sequence[LayerEntry]) -> None:
    """Refuse *entries* past the bundle limits by their paths and declared sizes, before
    any of their bytes is read."""
    check_listed(
        entries,
        max_unpacked=MAX_BUNDLE_DECOMPRESSED_BYTES,
        max_entries=MAX_BUNDLE_ENTRIES,
    )


def _tree_refusal(listing: FolderFiles) -> str | None:
    """Why a folder's tree alone refuses it, so neither its read nor the prefetch
    copies any of its blobs; None when the tree passes."""
    if listing.skipped:
        return "links and submodules cannot be imported: " + ", ".join(listing.skipped)
    if refusal := _oversized_pointer(listing.files):
        return refusal
    try:
        _check_limits([_layer(entry) for entry in listing.files])
    except UploadRefused as exc:
        return str(exc)
    return None


def _oversized_pointer(files: Sequence[TreeEntry]) -> str | None:
    """Why a pointer is refused by its declared size before any byte of it is read."""
    for entry in files:
        if entry.path.endswith(POINTER_SUFFIX) and entry.size > MAX_MANIFEST_BYTES:
            return f"{entry.path} is over {MAX_MANIFEST_BYTES} bytes"
    return None


async def _flags(
    session: AsyncSession,
    storage: ObjectStorage,
    entries: Sequence[LayerEntry],
    key_prefix: str,
) -> frozenset[str]:
    """Paths whose stored bytes look like a credential, each digest read once per
    scanner rules; archives are skipped, since an import never reports their bytes."""
    content = [entry for entry in entries if not _is_archive(entry.path)]
    flagged = await flagged_stored(session, storage, content, key_prefix)
    await session.commit()
    return flagged


async def _archives_exist(
    storage: ObjectStorage, pointed: Mapping[str, TreeEntry]
) -> None:
    """Refuse a pointed-to archive the store lost, as no scan reads one; any other file
    is read by its scan or holds a verdict, which lives only while its object does."""
    # Review note (Codex, PR 1288): declared sizes are not rechecked here. Only a
    # manifest hand-made and committed could lie, and the runner compares each object's
    # size with its manifest before writing a byte, so that version fails when run and
    # nothing past the unpacked limit is ever written.
    # Review note (PR 1288): checked one at a time on purpose; main read each pointed
    # archive whole, one at a time, so this is already far less work per folder.
    for entry in pointed.values():
        if _is_archive(entry.path) and not await storage.exists(entry.sha):
            raise ValueError(f"{entry.path}: {entry.sha} is not in the content store")


async def read_folder(
    session: AsyncSession,
    storage: ObjectStorage,
    github: GithubApp,
    import_id: UUID,
    path: str,
    key_prefix: str = DEFAULT_KEY_PREFIX,
    *,
    reads: asyncio.Semaphore | None = None,
) -> tuple[_Source, FolderRead] | None:
    """Store and check one pending folder of a running import, reusing every blob this
    repository already kept; None when the folder no longer needs reading."""
    row = await session.get(RepoImportTask, (import_id, path), populate_existing=True)
    source = (
        await _running_source(session, import_id)
        if row is not None and row.state == "pending"
        else None
    )
    tree_sha = row.tree_sha if row is not None else ""
    await session.commit()
    if source is None:
        return None
    try:
        token = await _readable_token(github, source)
        listing = folder_files(
            await github.tree(token, source.full_name, tree_sha),
            source.gate_evidence,
        )
        if refusal := _tree_refusal(listing):
            raise TaskImportRefused(refusal)
        kept = await kept_blobs(
            session, source.source_id, (entry.sha for entry in listing.files)
        )
        await session.commit()
        pointed = await _pointed(
            session,
            storage,
            source.owner_id,
            source.owner_role,
            listing.files,
            kept,
            github=github,
            token=token,
            full_name=source.full_name,
            reads=reads,
        )
        missing = {e.sha: e for e in listing.files if e.sha not in kept}
        scanned = {e.sha for e in listing.files if not _is_archive(e.path)}
        kept |= await _copy_blobs(
            session,
            storage,
            github,
            token,
            source,
            list(missing.values()),
            scanned,
            key_prefix,
            reads,
        )
        entries = [
            LayerEntry(e.path, kept[e.sha].digest, e.size, mode=REGULAR_MODES[e.mode])
            for e in listing.files
        ] + [
            LayerEntry(e.path, e.sha, e.size, mode=REGULAR_MODES[e.mode])
            for e in pointed.values()
        ]
        _check_limits(entries)
        flagged = await _flags(session, storage, entries, key_prefix)
        await _archives_exist(storage, pointed)
        streamed = await store_listed_bundle(storage, entries, flagged=flagged)
        # A finding whose path `[scan] allow` does not name refuses the folder. This
        # reads the owner's own repository, so an archive a task holds is no finding.
        # Review (PR 1349): a writer can allow `**`, as `se push --allow '**'` can. The
        # scan catches mistakes, and naming a path in `se.toml` says it was checked.
        await check_upload_secrets(
            storage, streamed, allow=source.allow, archives=False
        )
        prepared = await prepare_stored_bundle(
            storage,
            streamed.manifest.digest,
            unpacked_bytes=streamed.unpacked_bytes,
            review=source.review_settings,
        )
        gate = await _gate_document(github, token, source, listing.evidence)
    except httpx.HTTPStatusError as exc:
        if _retryable(exc.response):
            raise
        raise TaskImportRefused(
            f"GitHub answered {exc.response.status_code} for {path}"
        ) from exc
    except (
        GithubInstallationGone,
        GithubRepositoryUnavailable,
        GithubFileMissing,
        UploadRefused,
        BundleError,
        LegacyTarballBundle,
        TooLarge,
        FileNotFoundError,
        ValueError,
    ) as exc:
        raise TaskImportRefused(str(exc)) from exc
    return source, FolderRead(prepared, gate)


async def index_folder(
    session: AsyncSession,
    import_id: UUID,
    path: str,
    source: _Source,
    read: FolderRead,
) -> UUID | None:
    """Index a read folder as the owner's private version and commit, holding the
    folder's row only for that; None when the folder or import moved on meanwhile."""
    row = await session.get(
        RepoImportTask, (import_id, path), with_for_update=True, populate_existing=True
    )
    imported = await session.get_one(RepoImport, import_id, populate_existing=True)
    # Review note (PR 804): a supersede landing mid-folder leaves that one version under
    # a failed import; only an import running past an hour is superseded, and the
    # version is the owner's own private row, so the import is not locked here.
    if row is None or row.state != "pending" or imported.state != "running":
        # Failed by the API (Temporal's answer was lost) or superseded: write nothing.
        await session.rollback()
        return None
    # Review note (PR 804): the route checked the contributor role as the import
    # began; a downgrade in the minutes it runs only finishes the owner's own private
    # versions, and the route refuses the next import.
    principal = Principal(user_id=source.owner_id, role=Role.CONTRIBUTOR)
    try:
        # Review note (PR 804): a mode-only change reuses the earlier version, since
        # Harbor's content digest hashes paths and bytes, not modes; `POST /bundles`
        # shares that identity, so it is a platform rule, not an import one.
        result = await index_prepared_bundle(session, principal, read.prepared)
    except (BundleError, ValueError) as exc:
        raise TaskImportRefused(str(exc)) from exc
    if result.task.contributor_id != source.owner_id:
        # Identity is the content digest: identical bytes find the other author's row.
        raise TaskImportRefused("another user already owns this exact task version")
    if result.created and result.task.visibility is not TaskVisibility.PRIVATE:
        # Dev-header deployments default new versions to public; imports are My tasks.
        await set_visibility(session, result.task, principal, TaskVisibility.PRIVATE)
    if result.created:
        # As `POST /bundles` does, the owner's other benchmarks follow the new version;
        # the repository's own moves only when the whole import finishes (`_hold`).
        # Review finding shown invalid (edge case): a link committed while this folder
        # indexes is moved by this folder alone, and the next finished import or Make
        # current sets it back to exactly one import's versions.
        own = await session.scalar(
            _set_link(imported).with_only_columns(RepoBenchmark.benchmark_id)
        )
        # Review finding shown invalid: only the version this one replaced, when the
        # importer made it, is followed, as `POST /bundles` does through this function.
        await follow_pushed_version(
            session, principal, result.task, keep=() if own is None else (own,)
        )
    task_id = result.task.task_id
    binding = review_binding(
        read.prepared.metadata.review_metadata, result.task.digest, imported
    )
    row.review_snapshot = binding.snapshot
    row.machine_result_role = binding.machine_result_role
    # Review note (PR 1288): trust is its own transaction, so a supersede or a failed
    # trust step can leave this version unlinked from its failed folder: the owner's
    # private row, which their next import of the folder finds by digest and links.
    await session.commit()
    return task_id


async def trust_folder(
    session: AsyncSession,
    storage: ObjectStorage,
    import_id: UUID,
    path: str,
    source: _Source,
    task_id: UUID,
    gate: dict[str, Any] | str | None,
) -> None:
    """Record the folder's version and its trust on the gate result read with it, and
    commit; nothing when the folder is no longer pending."""
    # Review note (PR 1288): `trust_task` reads the version's manifest and image-policy
    # files under this lock, as the trust route does; they are a few small objects, and
    # the long holds TM-29 names (GitHub reads, blob copies) all happen before it.
    row = await session.get(
        RepoImportTask, (import_id, path), with_for_update=True, populate_existing=True
    )
    if row is None or row.state != "pending":
        await session.rollback()
        return
    task = await session.get_one(Task, task_id, populate_existing=True)
    row.state = "done"
    row.task_id = task_id
    row.trusted, row.reason = await _trust(session, storage, source, task, gate)
    row.reason = row.reason or await _schema_reason(session, task_id)
    row.trusted, row.reason = await _standing(session, task_id, row.trusted, row.reason)
    await session.commit()


async def import_task(
    session: AsyncSession,
    storage: ObjectStorage,
    github: GithubApp,
    import_id: UUID,
    path: str,
    key_prefix: str = DEFAULT_KEY_PREFIX,
    *,
    reads: asyncio.Semaphore | None = None,
) -> None:
    """Read one pending folder at its import's commit into the owner's private versions
    and record its gate result; three short transactions, none across GitHub reads."""
    found = await read_folder(
        session, storage, github, import_id, path, key_prefix, reads=reads
    )
    if found is None:
        return
    source, read = found
    task_id = await index_folder(session, import_id, path, source, read)
    if task_id is not None:
        await trust_folder(
            session, storage, import_id, path, source, task_id, read.gate
        )


async def prefetch_blobs(
    session: AsyncSession,
    storage: ObjectStorage,
    github: GithubApp,
    import_id: UUID,
    after: str | None = None,
    limit: int | None = None,
    key_prefix: str = DEFAULT_KEY_PREFIX,
    *,
    reads: asyncio.Semaphore | None = None,
) -> None:
    """Copy into the store, once each, the blobs the page's pending folders need and
    the repository has not kept, so its folders read the store, not GitHub."""
    paths = await pending_paths(session, import_id, after, limit)
    source = await _running_source(session, import_id) if paths else None
    await session.commit()
    if source is None:
        return
    try:
        token = await _readable_token(github, source)
        tree = await github.tree(token, source.full_name, source.commit_sha)
    except httpx.HTTPStatusError as exc:
        if _retryable(exc.response):
            raise
        return
    except (
        TaskImportRefused,
        GithubInstallationGone,
        GithubRepositoryUnavailable,
        GithubFileMissing,
        ValueError,
    ):
        # Each folder reads GitHub itself and records why it was refused.
        return
    by_folder = _by_folder(tree, paths)
    listed: dict[str, tuple[TreeEntry, ...]] = {}
    needed: dict[str, list[TreeEntry]] = {}
    for folder, entries in by_folder.items():
        listing = folder_files(entries, source.gate_evidence)
        # A folder its own read refuses by the tree alone has no blob copied for it.
        if _tree_refusal(listing) is not None:
            continue
        listed[folder] = listing.files
        for entry in listing.files:
            full = replace(entry, path=f"{folder}/{entry.path}")
            needed.setdefault(entry.sha, []).append(full)
    kept = await kept_blobs(session, source.source_id, needed)
    await session.commit()
    missing = {sha: named for sha, named in needed.items() if sha not in kept}
    # Review note (PR 1288): a folder refused later, by its root task.toml's size or by
    # limits its pointers push it past, is still copied and scanned here; none of
    # production's 880 imported folders was refused either way (2026-10-29), so neither
    # gets a refusal ahead of the copy.
    scanned = {
        sha
        for sha, named in missing.items()
        if any(not _is_archive(entry.path) for entry in named)
    }
    kept |= await _copy_blobs(
        session,
        storage,
        github,
        token,
        source,
        [named[0] for named in missing.values()],
        scanned,
        key_prefix,
        reads,
        skip_refused=True,
    )
    await _scan_pointed(
        session, storage, source.owner_id, source.owner_role, listed, kept, key_prefix
    )


def _by_folder(
    tree: Iterable[TreeEntry], folders: Iterable[str]
) -> dict[str, list[TreeEntry]]:
    """*tree*'s entries under the shortest of *folders* holding each, paths relative to
    it; each path walks the folders' segments once, so work grows with path length."""
    # A folder's node keeps its path under "/", which no path segment can equal.
    segments: dict[str, Any] = {}
    for folder in folders:
        node = segments
        for part in folder.split("/"):
            node = node.setdefault(part, {})
        node["/"] = folder
    by_folder: dict[str, list[TreeEntry]] = {}
    for entry in tree:
        at = segments
        for part in entry.path.split("/")[:-1]:
            if (child := at.get(part)) is None:
                break
            at = child
            if (held := at.get("/")) is not None:
                relative = replace(entry, path=entry.path.removeprefix(f"{held}/"))
                by_folder.setdefault(held, []).append(relative)
                break
    return by_folder


async def _scan_pointed(
    session: AsyncSession,
    storage: ObjectStorage,
    owner_id: str,
    owner_role: Role,
    listed: Mapping[str, Sequence[TreeEntry]],
    kept: Mapping[str, StoredObject],
    key_prefix: str,
) -> None:
    """Check once, one folder at a time, the files the page's pointers name that have
    no verdict yet; a folder its own read would refuse is skipped for that read."""
    ready: list[
        tuple[str, Sequence[TreeEntry], list[tuple[TreeEntry, StorePointer]]]
    ] = []
    manifests: set[str] = set()
    for folder, files in listed.items():
        pointers = [e for e in files if e.path.endswith(POINTER_SUFFIX)]
        if not pointers or any(e.sha not in kept for e in pointers):
            continue
        try:
            folder_parsed = [
                (
                    entry,
                    parse_pointer(
                        entry.path, await _pointer_bytes(storage, entry, kept)
                    ),
                )
                for entry in pointers
            ]
        except (ValueError, FileNotFoundError):
            continue
        manifests.update(pointer.manifest for _, pointer in folder_parsed)
        ready.append((folder, files, folder_parsed))
    if not ready:
        return
    allowed = await _allowed_pointer_manifests(session, owner_id, owner_role, manifests)
    await session.commit()
    for folder, files, folder_parsed in ready:
        try:
            named = await _pointed(
                session,
                storage,
                owner_id,
                owner_role,
                files,
                kept,
                parsed=folder_parsed,
                allowed=allowed,
            )
            _check_limits([_layer(e) for e in [*files, *named.values()]])
        except (ValueError, FileNotFoundError, TooLarge, UploadRefused):
            continue
        pointed = [
            LayerEntry(f"{folder}/{e.path}", e.sha, e.size)
            for e in named.values()
            if not _is_archive(e.path)
        ]
        try:
            await flagged_stored(session, storage, pointed, key_prefix)
        except (ValueError, FileNotFoundError):
            # The folder's own read refuses a lost or corrupt file.
            continue
        await session.commit()


async def _gate_document(
    github: GithubApp, token: str, source: _Source, evidence: TreeEntry | None
) -> dict[str, Any] | str | None:
    """The folder's gate result document, why it is not one, or None when absent."""
    if evidence is None:
        return None
    if evidence.size > MAX_EVIDENCE_BYTES:
        return f"{evidence.path} is over {MAX_EVIDENCE_BYTES} bytes"
    raw = bytearray()
    try:
        async with aclosing(
            github.blob(token, source.full_name, evidence.sha)
        ) as chunks:
            async for chunk in chunks:
                raw += chunk
                if len(raw) > MAX_EVIDENCE_BYTES:
                    return f"{evidence.path} is over {MAX_EVIDENCE_BYTES} bytes"
    except GithubFileMissing as exc:
        return str(exc)
    except httpx.HTTPStatusError as exc:
        if _retryable(exc.response):
            raise
        return f"GitHub answered {exc.response.status_code} for {evidence.path}"
    try:
        document = json.loads(raw)
    except ValueError:
        return f"{evidence.path} is not JSON"
    if not isinstance(document, dict):
        return f"{evidence.path} is not a gate result object"
    return document


async def _trust(
    session: AsyncSession,
    storage: ObjectStorage,
    source: _Source,
    task: Task,
    gate: dict[str, Any] | str | None,
) -> tuple[bool, str | None]:
    """Trust *task* on the folder's gate result: (trusted, why not)."""
    if not isinstance(gate, dict):
        return False, gate
    principal = Principal(user_id=source.owner_id, role=Role.CONTRIBUTOR)
    try:
        await trust_task(session, storage, task, principal, gate)
    except TrustRefused as exc:
        return False, str(exc)
    return True, None


def _retryable(response: httpx.Response) -> bool:
    """A server error or rate limit, which the workflow retries instead of refusing; a
    secondary limit is a 403 with `retry-after`, whatever requests remain."""
    limited = response.status_code == 429 or (
        response.status_code == 403
        and (
            response.headers.get("x-ratelimit-remaining") == "0"
            or "retry-after" in response.headers
        )
    )
    return response.status_code >= 500 or limited


async def fail_task(
    session: AsyncSession, import_id: UUID, path: str, reason: str
) -> None:
    """Record why one pending folder did not become a version."""
    row = await session.get(RepoImportTask, (import_id, path), with_for_update=True)
    if row is not None and row.state == "pending":
        row.state = "failed"
        row.reason = reason
        await session.flush()


async def finish_import(session: AsyncSession, import_id: UUID) -> None:
    """Close a running import; a whole one moves its repository's benchmark to it."""
    imported = await session.get(RepoImport, import_id, with_for_update=True)
    if imported is None or imported.state != "running":
        return
    rows = list(
        await session.scalars(
            sa.select(RepoImportTask).where(RepoImportTask.import_id == import_id)
        )
    )
    for row in rows:
        if row.state == "pending":
            row.state, row.reason = "failed", UNREAD
    failed = sum(row.state == "failed" for row in rows)
    await _lock_source(session, imported.source_id)
    imported.state = "failed" if failed else "done"
    imported.reason = f"{failed} of {len(rows)} task folders failed" if failed else None
    imported.finished_at = datetime.now(UTC)
    await session.flush()
    if failed:
        return
    link = await session.scalar(_set_link(imported).with_for_update())
    if link is not None:
        try:
            await _hold(session, link, imported)
        except RepoImportRefused as exc:
            # Still done, so Make current can use it once the benchmark is live again.
            imported.reason = f"the benchmark was not moved: {exc}"
            await session.flush()


def _set_link(imported: RepoImport) -> sa.Select[tuple[RepoBenchmark]]:
    """The link of the import's eval set; a null set pairs with a null one."""
    return sa.select(RepoBenchmark).where(
        RepoBenchmark.source_id == imported.source_id,
        RepoBenchmark.manifest_path.is_not_distinct_from(imported.manifest_path),
    )


async def _hold(
    session: AsyncSession, link: RepoBenchmark, imported: RepoImport
) -> None:
    """Make the benchmark's members exactly this import's versions, by folder path."""
    source = await session.get_one(RepoSource, imported.source_id)
    rows = await session.execute(
        sa.select(Task.task_id, Task.digest)
        .join(RepoImportTask, RepoImportTask.task_id == Task.task_id)
        .where(
            RepoImportTask.import_id == imported.import_id,
            Task.contributor_id == source.owner_id,
        )
        .order_by(RepoImportTask.path)
    )
    references: Sequence[tuple[UUID, str]] = list(dict.fromkeys(rows.tuples()))
    principal = Principal(user_id=source.owner_id, role=Role.CONTRIBUTOR)
    try:
        await replace_owned_tasks(session, principal, link.benchmark_id, references)
    except (CustomBenchmarkConflict, CustomBenchmarkInvalid) as exc:
        raise RepoImportRefused(str(exc)) from exc
    link.import_id = imported.import_id
    await session.flush()


async def make_current(
    session: AsyncSession, principal: Principal, source_id: UUID, import_id: UUID
) -> RepoBenchmark:
    """Move the eval set's benchmark to an earlier finished import, to back out."""
    source = await load_repo_source(session, principal, source_id)
    imported = await session.get(RepoImport, import_id)
    if imported is None or imported.source_id != source.source_id:
        raise RepoImportNotFound(f"no import {import_id} of this repository")
    if imported.state != "done":
        raise RepoImportRefused("only a finished import can be made current")
    link = await session.scalar(_set_link(imported).with_for_update())
    if link is None:
        raise RepoImportRefused("this eval set has no benchmark")
    await _hold(session, link, imported)
    return link


async def link_benchmark(
    session: AsyncSession,
    principal: Principal,
    source_id: UUID,
    benchmark_id: UUID,
    set_path: str | None,
) -> RepoBenchmark:
    """Make a benchmark the eval set *set_path*'s own (`chosen_set` names it), holding
    the set's newest finished import."""
    source = await load_repo_source(session, principal, source_id)
    # Source before benchmark: a finishing import takes it too, so one sees the other.
    await _lock_source(session, source.source_id)
    # Review note (PR 804): this benchmark-then-task order can meet a save of a member
    # task in the same instant; Postgres then aborts one side and the link is retried,
    # and holding the benchmark is what keeps an archive from racing the link.
    benchmark = await load_owned(session, principal, benchmark_id, for_update=True)
    require_live(benchmark)
    require_unpublished(benchmark, principal)
    if benchmark.owner_id != source.owner_id:
        raise RepoImportRefused("the benchmark and the repository have other owners")
    # The set's link and the benchmark's may be two rows; an archived one is dropped.
    live = []
    for row in await session.scalars(
        sa.select(RepoBenchmark).where(
            sa.or_(
                (RepoBenchmark.source_id == source.source_id)
                & RepoBenchmark.manifest_path.is_not_distinct_from(set_path),
                RepoBenchmark.benchmark_id == benchmark_id,
            )
        )
    ):
        if await _archived(session, row.benchmark_id):
            await session.delete(row)
        else:
            live.append(row)
    await session.flush()
    existing = live[0] if live else None
    if existing is not None:
        if (existing.source_id, existing.benchmark_id, existing.manifest_path) == (
            source.source_id,
            benchmark_id,
            set_path,
        ):
            return existing
        raise RepoImportRefused(
            "the eval set or the benchmark already belongs to another pair"
        )
    link = RepoBenchmark(
        benchmark_id=benchmark_id, source_id=source.source_id, manifest_path=set_path
    )
    session.add(link)
    await session.flush()
    latest = await session.scalar(
        sa.select(RepoImport)
        .where(
            RepoImport.source_id == source.source_id,
            RepoImport.manifest_path.is_not_distinct_from(set_path),
            RepoImport.state == "done",
        )
        .order_by(RepoImport.created_at.desc())
        .limit(1)
    )
    if latest is not None:
        await _hold(session, link, latest)
    return link


async def list_imports(
    session: AsyncSession,
    principal: Principal,
    source_id: UUID,
    limit: int,
    manifest_path: str | None = None,
) -> list[tuple[RepoImport, list[RepoImportTask]]]:
    """The repository's newest imports, of the eval set *manifest_path* when given, each
    with its folders by path."""
    source = await load_repo_source(session, principal, source_id)
    query = sa.select(RepoImport).where(RepoImport.source_id == source.source_id)
    if manifest_path is not None:
        query = query.where(RepoImport.manifest_path == manifest_path)
    imports = list(
        await session.scalars(query.order_by(RepoImport.created_at.desc()).limit(limit))
    )
    rows = await session.scalars(
        sa.select(RepoImportTask)
        .where(RepoImportTask.import_id.in_([item.import_id for item in imports]))
        .order_by(RepoImportTask.path)
    )
    by_import: dict[UUID, list[RepoImportTask]] = {}
    for row in rows:
        by_import.setdefault(row.import_id, []).append(row)
    return [(item, by_import.get(item.import_id, [])) for item in imports]


async def benchmark_links(
    session: AsyncSession, source_ids: Sequence[UUID]
) -> dict[UUID, list[RepoBenchmark]]:
    """Each source's links to live benchmarks, one per eval set; an archived one frees
    its set."""
    links = await session.scalars(
        sa.select(RepoBenchmark)
        .join(
            CustomBenchmark,
            CustomBenchmark.benchmark_id == RepoBenchmark.benchmark_id,
        )
        .where(
            RepoBenchmark.source_id.in_(source_ids),
            CustomBenchmark.archived_at.is_(None),
        )
        .order_by(RepoBenchmark.manifest_path.nulls_first())
    )
    found: dict[UUID, list[RepoBenchmark]] = {}
    for link in links:
        found.setdefault(link.source_id, []).append(link)
    return found


async def _archived(session: AsyncSession, benchmark_id: UUID) -> bool:
    """Whether the benchmark was archived."""
    archived_at = await session.scalar(
        sa.select(CustomBenchmark.archived_at).where(
            CustomBenchmark.benchmark_id == benchmark_id
        )
    )
    return archived_at is not None


async def abandon_import(session: AsyncSession, imported: RepoImport) -> str | None:
    """Fail an import whose workflow could not start, freeing the running slot; None
    when the workflow did start and already closed it (only its answer was lost)."""
    await session.refresh(imported, with_for_update=True)
    if imported.state != "running":
        return None
    imported.state, imported.reason = "failed", "the import could not be started"
    imported.finished_at = datetime.now(UTC)
    await _close_unread(session, imported.import_id)
    return imported.reason


async def _lock_source(session: AsyncSession, source_id: UUID) -> None:
    """Hold the source row, ordering a benchmark link against an import's finish."""
    await session.execute(
        sa.select(RepoSource.source_id)
        .where(RepoSource.source_id == source_id)
        .with_for_update()
    )


async def _close_unread(session: AsyncSession, import_id: UUID) -> None:
    """Fail a closed import's pending folders with `UNREAD`, as `finish_import` does."""
    await session.execute(
        sa.update(RepoImportTask)
        .where(RepoImportTask.import_id == import_id, RepoImportTask.state == "pending")
        .values(state="failed", reason=UNREAD)
    )
    await session.flush()


async def import_with_tasks(
    session: AsyncSession, import_id: UUID
) -> tuple[RepoImport, list[RepoImportTask]]:
    """One import and its folders by path."""
    imported = await session.get_one(RepoImport, import_id)
    rows = await session.scalars(
        sa.select(RepoImportTask)
        .where(RepoImportTask.import_id == import_id)
        .order_by(RepoImportTask.path)
    )
    return imported, list(rows)
