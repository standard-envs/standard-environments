"""Imports of a connected repository's committed eval tasks into the owner's private
versions, one folder at a time, trusted on gate results and held by its benchmark."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CustomBenchmark,
    RepoBenchmark,
    RepoImport,
    RepoImportTask,
    RepoSource,
    Task,
    TaskOwnerTrust,
    ValidityGateResult,
)
from ge_api.services.bundle_stream import UploadRefused, store_streamed_bundle
from ge_api.services.bundles import (
    BundleError,
    index_prepared_bundle,
    prepare_stored_bundle,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    load_owned,
    replace_owned_tasks,
    require_live,
)
from ge_api.services.owner_trust import TrustRefused, trust_task
from ge_api.services.repo_sources import load_repo_source, read_manifest
from ge_api.services.upload_secrets import check_upload_secrets, member_scan
from ge_api.services.visibility import set_visibility
from ge_core.bundle import LegacyTarballBundle
from ge_core.github_app import (
    GithubApp,
    GithubFileMissing,
    GithubInstallationGone,
    GithubRepositoryUnavailable,
    TreeEntry,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage
from ge_core.repo_manifest import DEFAULT_GATE_EVIDENCE, DEFAULT_TASKS_ROOT
from ge_core.repo_tasks import bounded, folder_files, packed, task_folders
from ge_core.secret_scan import DEFAULT_KEY_PREFIX
from ge_core.storage_stream import TooLarge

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


async def start_import(
    session: AsyncSession, principal: Principal, source_id: UUID, github: GithubApp
) -> RepoImport:
    """Record an import of the default branch's newest commit, one row per task folder;
    a folder whose git tree an earlier import already read keeps that version."""
    source = await load_repo_source(session, principal, source_id)
    report = await read_manifest(session, source, github)
    if report.status in ("disconnected", "no-access", "invalid"):
        raise RepoImportRefused(report.reason or report.status)
    if report.commit is None:
        raise RepoImportRefused(f"{source.full_name} has no commit to import")
    manifest = report.manifest
    root = manifest.generate.output if manifest else DEFAULT_TASKS_ROOT
    token = await github.installation_token(
        source.installation_id, source.github_repo_id
    )
    try:
        # Discovery already listed this commit's tree when the root had no ge.toml.
        tree = report.tree or await github.tree(token, source.full_name, report.commit)
    except (GithubFileMissing, ValueError) as exc:
        raise RepoImportRefused(str(exc)) from exc
    # Review note (PR 804): no folder cap; GitHub truncates a listing past ~100,000
    # entries (refused above), a benchmark holds 100,000, and folders run one at a
    # time on the worker. A cap is a new refusal, which the principal decides.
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
    # Trust was judged on one gate file, so a reused row must have been read with it.
    earlier = {
        (row.path, row.tree_sha): row
        for row in await session.scalars(
            sa.select(RepoImportTask)
            .join(RepoImport, RepoImport.import_id == RepoImportTask.import_id)
            .where(
                RepoImport.source_id == source.source_id,
                RepoImport.gate_evidence == evidence,
                RepoImportTask.state == "done",
            )
            .order_by(RepoImport.created_at)
        )
    }
    imported = RepoImport(
        source_id=source.source_id,
        commit_sha=report.commit,
        # The clock, not the transaction's `now()`: imports order by when each began.
        created_at=datetime.now(UTC),
        gate_evidence=evidence,
    )
    await _supersede_stale(session, source.source_id)
    try:
        async with session.begin_nested():
            session.add(imported)
            await session.flush()
    except sa.exc.IntegrityError as exc:
        raise RepoImportRefused(
            "an import of this repository is already running"
        ) from exc
    for folder in folders:
        prior = earlier.get((folder.path, folder.tree_sha))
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
    """Fail a running import past `STALE_AFTER`, whose workflow never started or
    died, so it stops holding the repository's one running slot."""
    stale = await session.scalar(
        sa.select(RepoImport)
        .where(
            RepoImport.source_id == source_id,
            RepoImport.state == "running",
            RepoImport.created_at < datetime.now(UTC) - STALE_AFTER,
        )
        .with_for_update()
    )
    if stale is not None:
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
    and record its gate result when it has one; *reads* bounds open GitHub reads."""
    row = await session.get(RepoImportTask, (import_id, path), with_for_update=True)
    if row is None or row.state != "pending":
        return
    imported = await session.get_one(RepoImport, import_id)
    # Review note (PR 804): a supersede landing mid-folder leaves that one version under
    # a failed import; only an import running past an hour is superseded, and the
    # version is the owner's own private row, so the import is not locked here.
    if imported.state != "running":
        # Failed by the API (Temporal's answer was lost) or superseded: write nothing.
        return
    source = await session.get_one(RepoSource, imported.source_id)
    # Review note (PR 804): the route checked the contributor role as the import
    # began; a downgrade in the minutes it runs only finishes the owner's own private
    # versions, and the route refuses the next import.
    principal = Principal(user_id=source.owner_id, role=Role.CONTRIBUTOR)
    try:
        token = await github.installation_token(
            source.installation_id, source.github_repo_id
        )
        if not await github.can_read(token, source.full_name, source.github_user_id):
            raise TaskImportRefused(
                f"the owner no longer has access to {source.full_name} on GitHub"
            )
        listing = folder_files(
            await github.tree(token, source.full_name, row.tree_sha),
            imported.gate_evidence,
        )
        if listing.skipped:
            raise TaskImportRefused(
                "links and submodules cannot be imported: " + ", ".join(listing.skipped)
            )

        def read(entry: TreeEntry) -> AsyncGenerator[bytes]:
            """Stream one file of the folder from GitHub."""
            return github.blob(token, source.full_name, entry.sha)

        reader = read if reads is None else bounded(read, reads)
        streamed = await store_streamed_bundle(
            storage, packed(listing.files, reader), member_scan=member_scan(key_prefix)
        )
        # An import carries no `allow` globs, so any finding refuses the folder; it
        # reads the owner's own repository, so an archive a task holds is not one.
        await check_upload_secrets(storage, streamed, archives=False)
        prepared = await prepare_stored_bundle(
            storage, streamed.manifest.digest, unpacked_bytes=streamed.unpacked_bytes
        )
        # Review note (PR 804): a mode-only change reuses the earlier version, since
        # Harbor's content digest hashes paths and bytes, not modes; `POST /bundles`
        # shares that identity, so it is a platform rule, not an import one.
        result = await index_prepared_bundle(session, principal, prepared)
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
        ValueError,
    ) as exc:
        raise TaskImportRefused(str(exc)) from exc
    if result.task.contributor_id != source.owner_id:
        # Identity is the content digest: identical bytes find the other author's row.
        raise TaskImportRefused("another user already owns this exact task version")
    if result.created and result.task.visibility is not TaskVisibility.PRIVATE:
        # Dev-header deployments default new versions to public; imports are My tasks.
        await set_visibility(session, result.task, principal, TaskVisibility.PRIVATE)
    row.state = "done"
    row.task_id = result.task.task_id
    row.trusted, row.reason = await _trust(
        session, storage, github, token, source, result.task, listing.evidence
    )
    row.reason = row.reason or await _schema_reason(session, result.task.task_id)
    row.trusted, row.reason = await _standing(
        session, result.task.task_id, row.trusted, row.reason
    )
    await session.flush()


async def _trust(
    session: AsyncSession,
    storage: ObjectStorage,
    github: GithubApp,
    token: str,
    source: RepoSource,
    task: Task,
    evidence: TreeEntry | None,
) -> tuple[bool, str | None]:
    """Trust *task* on the folder's gate result: (trusted, why not)."""
    if evidence is None:
        return False, None
    if evidence.size > MAX_EVIDENCE_BYTES:
        return False, f"{evidence.path} is over {MAX_EVIDENCE_BYTES} bytes"
    raw = bytearray()
    try:
        async with aclosing(
            github.blob(token, source.full_name, evidence.sha)
        ) as chunks:
            async for chunk in chunks:
                raw += chunk
                if len(raw) > MAX_EVIDENCE_BYTES:
                    return False, f"{evidence.path} is over {MAX_EVIDENCE_BYTES} bytes"
    except GithubFileMissing as exc:
        return False, str(exc)
    except httpx.HTTPStatusError as exc:
        if _retryable(exc.response):
            raise
        return False, f"GitHub answered {exc.response.status_code} for {evidence.path}"
    try:
        document = json.loads(raw)
    except ValueError:
        return False, f"{evidence.path} is not JSON"
    if not isinstance(document, dict):
        return False, f"{evidence.path} is not a gate result object"
    principal = Principal(user_id=source.owner_id, role=Role.CONTRIBUTOR)
    try:
        await trust_task(session, storage, task, principal, document)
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
    link = await session.scalar(
        sa.select(RepoBenchmark)
        .where(RepoBenchmark.source_id == imported.source_id)
        .with_for_update()
    )
    if link is not None:
        try:
            await _hold(session, link, imported)
        except RepoImportRefused as exc:
            # Still done, so Make current can use it once the benchmark is live again.
            imported.reason = f"the benchmark was not moved: {exc}"
            await session.flush()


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
    """Move the repository's benchmark to an earlier finished import, to back out."""
    source = await load_repo_source(session, principal, source_id)
    imported = await session.get(RepoImport, import_id)
    if imported is None or imported.source_id != source.source_id:
        raise RepoImportNotFound(f"no import {import_id} of this repository")
    if imported.state != "done":
        raise RepoImportRefused("only a finished import can be made current")
    link = await session.scalar(
        sa.select(RepoBenchmark)
        .where(RepoBenchmark.source_id == source.source_id)
        .with_for_update()
    )
    if link is None:
        raise RepoImportRefused("this repository has no benchmark")
    await _hold(session, link, imported)
    return link


async def link_benchmark(
    session: AsyncSession, principal: Principal, source_id: UUID, benchmark_id: UUID
) -> RepoBenchmark:
    """Make a benchmark the repository's own, holding its newest finished import."""
    source = await load_repo_source(session, principal, source_id)
    # Source before benchmark: a finishing import takes it too, so one sees the other.
    await _lock_source(session, source.source_id)
    # Review note (PR 804): this benchmark-then-task order can meet a save of a member
    # task in the same instant; Postgres then aborts one side and the link is retried,
    # and holding the benchmark is what keeps an archive from racing the link.
    benchmark = await load_owned(session, principal, benchmark_id, for_update=True)
    require_live(benchmark)
    if benchmark.owner_id != source.owner_id:
        raise RepoImportRefused("the benchmark and the repository have other owners")
    # The source's link and the benchmark's may be two rows; an archived one is dropped.
    live = []
    for row in await session.scalars(
        sa.select(RepoBenchmark).where(
            sa.or_(
                RepoBenchmark.source_id == source.source_id,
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
        if (existing.source_id, existing.benchmark_id) == (
            source.source_id,
            benchmark_id,
        ):
            return existing
        raise RepoImportRefused(
            "the repository or the benchmark already belongs to another pair"
        )
    link = RepoBenchmark(benchmark_id=benchmark_id, source_id=source.source_id)
    session.add(link)
    await session.flush()
    latest = await session.scalar(
        sa.select(RepoImport)
        .where(RepoImport.source_id == source.source_id, RepoImport.state == "done")
        .order_by(RepoImport.created_at.desc())
        .limit(1)
    )
    if latest is not None:
        await _hold(session, link, latest)
    return link


async def list_imports(
    session: AsyncSession, principal: Principal, source_id: UUID, limit: int
) -> list[tuple[RepoImport, list[RepoImportTask]]]:
    """The repository's newest imports, each with its folders by path."""
    source = await load_repo_source(session, principal, source_id)
    imports = list(
        await session.scalars(
            sa.select(RepoImport)
            .where(RepoImport.source_id == source.source_id)
            .order_by(RepoImport.created_at.desc())
            .limit(limit)
        )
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
) -> dict[UUID, RepoBenchmark]:
    """Each source's link to a live benchmark; an archived one frees the source."""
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
    )
    return {link.source_id: link for link in links}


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
