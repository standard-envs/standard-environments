"""Task uploads that skip the web tier: the client lists a task's files and sends those
its own versions lack straight to object storage; finalize checks and indexes them."""

from __future__ import annotations

import asyncio
import io
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import IO, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobSubmission,
    Task,
    UploadSession,
    UploadSessionFile,
    User,
    ValidityGateResult,
)
from ge_api.db.tables.uploads import UploadSessionKind
from ge_api.schemas import (
    HistoryImportRead,
    UploadFileRef,
    UploadSessionCreate,
    UploadSessionRead,
    UploadTargetPage,
    UploadTargetRead,
)
from ge_api.services import traces as trace_service
from ge_api.services.authoring import MAX_TREE_ENTRIES
from ge_api.services.bundle_stream import (
    MAX_MEMBER_PATH_BYTES,
    MemberScan,
    StreamedBundle,
    UploadRefused,
    unsafe_path,
)
from ge_api.services.bundles import (
    BundleError,
    IngestResult,
    TaskOrgRefused,
    index_prepared_bundle,
    prepare_stored_bundle,
)
from ge_api.services.deleted_analysis_trees import remember_deleted_cas_roots
from ge_api.services.local_transfer import LocalTransfer, record_upload
from ge_api.services.orgs import org_refusal
from ge_api.services.private_versions import follow_pushed_version
from ge_api.services.trace_upload_finalize import (
    NoOpScan as _NoOpScan,  # noqa: F401
)
from ge_api.services.trace_upload_finalize import (
    TraceUploadResult,
    finalize_trace_group,
    finalized_trace_group,
)
from ge_api.services.trace_upload_finalize import (
    iter_bounded_utf8_lines as _iter_bounded_utf8_lines,  # noqa: F401
)
from ge_api.services.upload_secrets import check_upload_secrets, member_scan
from ge_cli_core.harbor.task_identity import upload_task_name, validate_task_identity
from ge_cli_core.scrubber import scrub
from ge_cli_core.secret_scan import name_matters, task_toml_refusal
from ge_cli_core.trace_layout import (
    TraceLayoutError,
    validate_trace_group_paths,
)
from ge_core.bundle import (
    MAX_BUNDLE_DECOMPRESSED_BYTES,
    MAX_BUNDLE_ENTRIES,
    LegacyTarballBundle,
    bundle_entries,
    task_reference_digest,
)
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    EXECUTABLE_MODE,
    REGULAR_MODE,
    LayerEntry,
    LayerManifestError,
    digest_bytes,
    encode_layer_manifest,
)
from ge_core.ports.identity import Principal, Role, principal_has_any_role
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import (
    STREAM_CHUNK_BYTES,
    CorruptObject,
    HashingReader,
    TooLarge,
)

logger = logging.getLogger(__name__)

#: How long a client has to send its files and finalize.
SESSION_TTL = timedelta(hours=24)
#: Open sessions one user may hold, across every API process.
MAX_OPEN_SESSIONS = 2
#: With no targets read and no file sent for this long, an open session at the cap
#: gives way to a new one: a push that is still going is never replaced.
IDLE_AFTER = timedelta(minutes=10)
#: A file arriving through the API refreshes its session's activity this often.
ACTIVITY_REFRESH = timedelta(minutes=2)
#: A finalized session, with its file list, is kept this long to answer a repeated
#: finalize; the owner's next open after that deletes it.
FINALIZED_KEPT = timedelta(minutes=10)
#: Upload targets one page signs.
TARGET_PAGE = 100
#: Staged copies deleted at once after a finalize.
_DROP_BATCH = 16
#: A file of at most this size is fetched whole for its read-back; a larger one streams.
_SMALL_FILE_BYTES = STREAM_CHUNK_BYTES
#: Small files fetched at once, and files published at once, by one finalize.
_READ_TOGETHER = 8
#: The caller's newest versions of the pushed task whose files are skipped.
SKIP_VERSIONS = 5


class UploadSessionNotFound(LookupError):
    """No open session of the caller's has this id."""


class UploadForbidden(PermissionError):
    """The caller's role cannot use this upload session kind."""


def _require_kind_access(principal: Principal, kind: str) -> None:
    """Allow signed-in users to upload traces and require `Contributor` for tasks."""
    if kind == UploadSessionKind.TRACE_GROUP:
        # Review (PR 3446), declined: Role.LAB access to private trace uploads is
        # required by STA-172/STA-280, and durable per-owner byte/group quotas
        # require a measured incident under Code rule 12 (cf. PR 2340 below).
        return
    if not principal_has_any_role(principal, (Role.CONTRIBUTOR,)):
        raise UploadForbidden(
            f"role {principal.role.value!r} may not access this resource; "
            "requires one of ['contributor']"
        )


# Review finding declined (PR 2340): no per-principal open or byte budget here. The
# removed 1,000-an-hour count was per process and reset on restart, so it never bounded
# the open, sign, cancel loop; Code rule 12 needs a dated incident before a cap returns.
class UploadSessionLimit(RuntimeError):
    """The caller has `MAX_OPEN_SESSIONS` uploads open and none idle; `retry_after`
    is the seconds to wait."""

    def __init__(self, reason: str, retry_after: int = 60) -> None:
        """The refusal *reason*, and how long until an open may succeed."""
        super().__init__(reason)
        self.retry_after = retry_after


class UploadNotSent(UploadRefused):
    """A needed file was not staged, or not under its declared size."""


def staged_name(session_id: UUID, ordinal: int) -> str:
    """The staging object a session's file is uploaded to."""
    return f"{session_id.hex}-{ordinal}"


async def open_session(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    body: UploadSessionCreate,
) -> UploadSessionRead:
    """Check access and the file list, then record the files the caller must send."""
    _require_kind_access(principal, body.kind)
    _check_files(body)
    is_trace = body.kind == UploadSessionKind.TRACE_GROUP
    if is_trace:
        try:
            await asyncio.to_thread(
                validate_trace_group_paths, [ref.path for ref in body.files]
            )
        except TraceLayoutError as exc:
            raise UploadRefused(str(exc)) from exc
    if is_trace and body.folder_id is not None:
        await trace_service.require_owned_folder(session, principal, body.folder_id)
    historical: set[tuple[str, int]] = set()
    if body.history_task_id is not None:
        target = await _history_target(session, principal, body.history_task_id)
        jobs = {scrub(ref.path.split("/")[1]) for ref in body.files}
        historical = await _history_files(session, storage, principal, target, jobs)
    task = body.task
    org_error: str | None = None
    org = name = ""
    if not is_trace and task and body.history_task_id is None:
        try:
            task = upload_task_name(task, principal.user_id)
            validate_task_identity(task)
        except ValueError:
            task = None
        else:
            org, _, name = task.partition("/")
            org_error = await org_refusal(
                session, principal.user_id, org, name, claim=False
            )
    now = datetime.now(UTC)
    owned = (
        set() if is_trace else await _owned_digests(session, storage, principal, task)
    )
    if org_error is not None and not await _is_owned_reupload(
        session, principal.user_id, org, name, body.files, owned
    ):
        raise TaskOrgRefused(org_error)
    # One caller's opens run one at a time, in every API process, so the cap holds.
    # Reviewed: `key_share=True` without `read` is FOR NO KEY UPDATE, not FOR KEY
    # SHARE: it conflicts with itself, so a second open waits (tested), and it leaves
    # foreign-key checks against the user row alone.
    await session.execute(
        sa.select(User.user_id)
        .where(User.user_id == principal.user_id)
        .with_for_update(key_share=True)
    )
    await session.execute(
        sa.delete(UploadSession).where(
            UploadSession.owner_id == principal.user_id,
            sa.or_(
                UploadSession.expires_at <= now,
                UploadSession.finalized_at <= now - FINALIZED_KEPT,
            ),
        )
    )
    unfinalized = sa.and_(
        UploadSession.owner_id == principal.user_id,
        UploadSession.finalized_at.is_(None),
    )
    held = await session.scalar(
        sa.select(sa.func.count()).select_from(UploadSession).where(unfinalized)
    )
    # At the cap only sessions idle past `IDLE_AFTER` give way, longest idle first. One
    # a request holds locked (a finalize reading files back) is in use, so not idle.
    idle = list(
        await session.scalars(
            sa.select(UploadSession.session_id)
            .where(unfinalized, UploadSession.last_active_at <= now - IDLE_AFTER)
            .order_by(UploadSession.last_active_at, UploadSession.session_id)
            .with_for_update(skip_locked=True)
        )
    )
    over = (held or 0) - MAX_OPEN_SESSIONS + 1
    if over > len(idle):
        raise UploadSessionLimit(
            f"at most {MAX_OPEN_SESSIONS} uploads open at once, and each of yours was "
            f"active in the last {IDLE_AFTER // timedelta(minutes=1)} minutes; finish "
            "or cancel one first"
        )
    replaced = idle[: max(over, 0)]
    if replaced:
        await session.execute(
            sa.delete(UploadSession).where(UploadSession.session_id.in_(replaced))
        )
    row = UploadSession(
        owner_id=principal.user_id,
        kind=UploadSessionKind(body.kind),
        history_task_id=body.history_task_id,
        task_name=task,
        folder_name=body.folder,
        folder_id=body.folder_id,
        trace_label=body.label,
        allow=list(body.allow),
        expires_at=now + SESSION_TTL,
        created_at=now,
        last_active_at=now,
    )
    session.add(row)
    await session.flush()
    files = [
        UploadSessionFile(
            session_id=row.session_id,
            ordinal=ordinal,
            path=ref.path,
            digest=ref.digest,
            size=ref.size,
            executable=ref.executable,
            needed=ref.digest not in owned,
        )
        for ordinal, ref in enumerate(body.files)
    ]
    if body.history_task_id is not None:
        seen = historical.copy()
        for file in files:
            key = (file.digest, file.size)
            file.needed = key not in seen
            seen.add(key)
    session.add_all(files)
    await session.commit()
    await _clear_staged(storage, replaced)
    needed = [file for file in files if file.needed]
    return UploadSessionRead(
        session_id=row.session_id,
        expires_at=row.expires_at,
        file_count=len(files),
        needed_count=len(needed),
        needed_bytes=sum(file.size for file in needed),
    )


async def _clear_staged(storage: ObjectStorage, session_ids: Sequence[UUID]) -> None:
    """Delete the staged files of sessions that ended unfinished, at once; a store
    that fails leaves them to the staging sweep."""
    outcomes = await asyncio.gather(
        *(storage.clear_staged(f"{session_id.hex}-") for session_id in session_ids),
        return_exceptions=True,
    )
    if failed := sum(isinstance(outcome, Exception) for outcome in outcomes):
        logger.warning("left %d ended uploads' files for the staging sweep", failed)


def _check_files(body: UploadSessionCreate) -> None:
    """The caps and path rules `POST /bundles` holds a tar's members to, on the list."""
    if len(body.files) > MAX_BUNDLE_ENTRIES:
        raise UploadRefused(f"bundle has more than {MAX_BUNDLE_ENTRIES} entries")
    if sum(ref.size for ref in body.files) > MAX_BUNDLE_DECOMPRESSED_BYTES:
        raise UploadRefused(
            f"bundle unpacks past {MAX_BUNDLE_DECOMPRESSED_BYTES} bytes; refused"
        )
    listed: set[str] = set()
    paths = {ref.path for ref in body.files}
    if len(paths) != len(body.files):
        raise UploadRefused("the file list names a path twice")
    for ref in body.files:
        if len(ref.path.encode()) > MAX_MEMBER_PATH_BYTES or unsafe_path(ref.path):
            raise UploadRefused(f"bundle member has an unsafe path: {ref.path!r}")
        folders = {parent.as_posix() for parent in PurePosixPath(ref.path).parents} - {
            "."
        }
        if folders & paths:
            raise UploadRefused(f"{ref.path} is nested below a file")
        listed |= folders | {ref.path}
    if len(listed) > MAX_TREE_ENTRIES:
        raise UploadRefused(
            f"bundle lists more than {MAX_TREE_ENTRIES} entries with its folders"
        )
    if body.kind == UploadSessionKind.TRACE_GROUP:
        return
    if body.history_task_id is not None:
        from ge_cli_core.job_history import history_member, job_trials

        jobs = job_trials(paths)
        if not jobs or any(not history_member(path, jobs) for path in paths):
            raise UploadRefused("history requires files under a Harbor job")
        return
    toml = next((ref for ref in body.files if ref.path == "task.toml"), None)
    if toml is None:
        raise UploadRefused("bundle has no task.toml at its root")
    if refusal := task_toml_refusal(toml.size):
        raise UploadRefused(refusal)


async def _is_owned_reupload(
    session: AsyncSession,
    user_id: str,
    org: str,
    name: str,
    files: Sequence[UploadFileRef],
    owned: set[str],
) -> bool:
    """Whether *files* can be an identical-byte re-upload of a version of `org/name`
    the caller already uploaded (0 files needed or exact manifest match)."""
    if files and all(file.digest in owned for file in files):
        return True
    manifest = digest_bytes(encode_layer_manifest(_layer_entries(files)))
    return (
        await session.scalar(
            sa.select(Task.task_id)
            .where(
                Task.contributor_id == user_id,
                Task.org == org,
                Task.name == name,
                Task.archive_digest == manifest,
            )
            .limit(1)
        )
        is not None
    )


async def _owned_digests(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    task: str | None,
) -> set[str]:
    """File digests in the caller's own newest versions of *task*; only those are
    skipped, so nobody learns whether a file exists in someone else's task."""
    org, _, name = (task or "").partition("/")
    if not org or not name:
        return set()
    manifests = await session.scalars(
        sa.select(Task.archive_digest)
        .where(
            Task.contributor_id == principal.user_id,
            Task.org == org,
            Task.name == name,
            Task.archive_digest.is_not(None),
        )
        .order_by(Task.version.desc())
        .limit(SKIP_VERSIONS)
    )
    owned: set[str] = set()
    for digest in manifests:
        assert digest is not None
        try:
            entries = await bundle_entries(storage, digest)
        except (LegacyTarballBundle, LayerManifestError, FileNotFoundError):
            continue  # a tarball-addressed or missing version skips nothing
        owned |= {entry.digest for entry in entries if entry.digest}
    return owned


async def _owned_session(
    session: AsyncSession,
    principal: Principal,
    session_id: UUID,
    *,
    check_expiry: bool = True,
) -> UploadSession:
    """The caller's session, locked and authorized for its kind."""
    predicates = [
        UploadSession.session_id == session_id,
        UploadSession.owner_id == principal.user_id,
    ]
    if check_expiry:
        predicates.append(UploadSession.expires_at > datetime.now(UTC))
    row = await session.scalar(
        sa.select(UploadSession)
        .where(*predicates)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise UploadSessionNotFound(
            f"no open upload {session_id}: it expired or a newer push replaced it"
        )
    _require_kind_access(principal, row.kind)
    return row


async def upload_targets(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    session_id: UUID,
    *,
    start: int,
    limit: int = TARGET_PAGE,
) -> UploadTargetPage:
    """Signed targets for up to *limit* needed files from ordinal *start*; the row is
    locked only to check the session, and committed before any URL is signed."""
    row = await _owned_session(session, principal, session_id)
    if row.finalized_at is not None:
        # A finalized upload takes no more files, so nothing is signed for it.
        raise UploadSessionNotFound(f"upload {session_id} is finalized")
    row.last_active_at = datetime.now(UTC)
    files = list(
        await session.scalars(
            sa.select(UploadSessionFile)
            .where(
                UploadSessionFile.session_id == row.session_id,
                UploadSessionFile.needed,
                UploadSessionFile.ordinal >= start,
            )
            .order_by(UploadSessionFile.ordinal)
            .limit(limit + 1)
        )
    )
    # Plain values, so the page outlives the commit that releases the row.
    page = [(file.ordinal, file.path, file.size) for file in files[:limit]]
    next_start = files[limit].ordinal if len(files) > limit else None
    uploading = row.session_id
    await session.commit()
    urls = await asyncio.gather(
        *(
            storage.upload_url(staged_name(uploading, ordinal), size=size)
            for ordinal, _path, size in page
        )
    )
    return UploadTargetPage(
        items=[
            UploadTargetRead(
                ordinal=ordinal,
                path=path,
                size=size,
                protocol="put" if url is None else "signed-put",
                url=f"/uploads/{uploading}/files/{ordinal}" if url is None else url,
            )
            for (ordinal, path, size), url in zip(page, urls, strict=True)
        ],
        next_start=next_start,
    )


async def needed_file(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    session_id: UUID,
    ordinal: int,
) -> tuple[str, int]:
    """The staging name and size of a needed file the API itself must take, which
    only a store that signs nothing asks for."""
    row = await _owned_session(session, principal, session_id)
    if row.finalized_at is not None:
        raise UploadSessionNotFound(f"upload {session_id} is finalized")
    row.last_active_at = datetime.now(UTC)
    file = await session.get(UploadSessionFile, (row.session_id, ordinal))
    if file is None or not file.needed:
        raise UploadSessionNotFound(f"upload {session_id} needs no file {ordinal}")
    name = staged_name(row.session_id, ordinal)
    if await storage.upload_url(name, size=file.size) is not None:
        raise UploadRefused("upload this file to its signed URL, not the API")
    return name, file.size


async def keeping_active(
    session: AsyncSession, session_id: UUID, body: AsyncIterator[bytes]
) -> AsyncIterator[bytes]:
    """*body*'s chunks, with the session's activity refreshed while they arrive, so a
    long file sent through the API is never taken for an idle upload."""
    refreshed = time.monotonic()
    async for chunk in body:
        if time.monotonic() - refreshed >= ACTIVITY_REFRESH.total_seconds():
            await session.execute(
                sa.update(UploadSession)
                .where(UploadSession.session_id == session_id)
                .values(last_active_at=sa.func.now())
            )
            await session.commit()
            refreshed = time.monotonic()
        yield chunk


async def _finalized_trace_group(
    session: AsyncSession, row: UploadSession
) -> TraceUploadResult:
    """Return a finalized trace_group upload's group again on repeat finalize."""
    return await finalized_trace_group(
        session, row, not_found_error=UploadSessionNotFound
    )


async def finalize(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    session_id: UUID,
    *,
    key_prefix: str,
) -> IngestResult | TraceUploadResult | HistoryImportRead:
    """Verify and publish listed files, then index a task or create a trace group."""
    peek = await session.scalar(
        sa.select(UploadSession).where(
            UploadSession.session_id == session_id,
            UploadSession.owner_id == principal.user_id,
            UploadSession.expires_at > datetime.now(UTC),
        )
    )
    if peek is None:
        raise UploadSessionNotFound(
            f"no open upload {session_id}: it expired or a newer push replaced it"
        )
    _require_kind_access(principal, peek.kind)
    is_trace = peek.kind == UploadSessionKind.TRACE_GROUP
    if peek.finalized_at is not None:
        row = await _owned_session(session, principal, session_id)
        if row.history_summary is not None:
            return HistoryImportRead(history_summary=row.history_summary, created=False)
        if is_trace:
            return await _finalized_trace_group(session, row)
        return await _indexed(session, row)
    published_for_cleanup: set[str] = set()
    try:
        if is_trace:
            return await finalize_trace_group(
                session,
                storage,
                principal,
                peek,
                published_digests=published_for_cleanup,
                interval_seconds=ACTIVITY_REFRESH.total_seconds(),
                lease_extension=IDLE_AFTER,
                staged_name=staged_name,
                gone=_gone,
                read_and_publish=lambda store, srow, flist, scans, digs: (
                    _read_and_publish_files(
                        store, srow, flist, scans, published_digests=digs
                    )
                ),
                layer_entries=_layer_entries,
                # Phase 1 checked `expires_at`; preserve admission across slow I/O.
                owned_session=lambda db, actor, sid: _owned_session(
                    db, actor, sid, check_expiry=False
                ),
                drop_staged=_drop_staged,
                finalized_lookup=_finalized_trace_group,
            )
        row = await _owned_session(session, principal, session_id)
        if row.history_summary is not None:
            return HistoryImportRead(history_summary=row.history_summary, created=False)
        if row.finalized_at is not None:
            return await _indexed(session, row)
        return await _finalize(session, storage, principal, row, key_prefix)
    except (
        UploadRefused,
        BundleError,
        LegacyTarballBundle,
        TooLarge,
        trace_service.TraceNotFound,
        UploadSessionNotFound,
    ):
        # Reviewed: every refusal ends the session, also one a later change could clear
        # (an org not yet joined, an open draft). A session is one push: `se push`
        # cancels on any failure, and its next push skips what an indexed version holds.
        await session.rollback()
        if is_trace:
            # A concurrent trace finalize may have committed before this failure.
            current = await session.scalar(
                sa.select(UploadSession)
                .where(
                    UploadSession.session_id == session_id,
                    UploadSession.owner_id == principal.user_id,
                    UploadSession.expires_at > datetime.now(UTC),
                    UploadSession.finalized_at.is_not(None),
                )
                .execution_options(populate_existing=True)
            )
            if current is not None:
                return await _finalized_trace_group(session, current)
        if published_for_cleanup:
            await remember_deleted_cas_roots(session, published_for_cleanup)
        await session.execute(
            sa.delete(UploadSession).where(
                UploadSession.session_id == session_id,
                UploadSession.finalized_at.is_(None),
            )
        )
        await session.commit()
        await _clear_staged(storage, [session_id])
        raise


async def close_session(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    session_id: UUID,
) -> None:
    """End the caller's open session, as a client does when its push fails, and
    delete the files it staged."""
    row = await session.scalar(
        sa.select(UploadSession)
        .where(
            UploadSession.session_id == session_id,
            UploadSession.owner_id == principal.user_id,
            UploadSession.finalized_at.is_(None),
        )
        .with_for_update()
    )
    if row is None:
        raise UploadSessionNotFound(f"no open upload {session_id}")
    _require_kind_access(principal, row.kind)
    await session.execute(
        sa.delete(UploadSession).where(
            UploadSession.session_id == session_id,
            UploadSession.owner_id == principal.user_id,
            UploadSession.finalized_at.is_(None),
        )
    )
    await session.commit()
    await _clear_staged(storage, [session_id])


async def _read_and_publish_files(
    storage: ObjectStorage,
    row: UploadSession,
    files: list[UploadSessionFile],
    scans: Callable[[str, int], MemberScan],
    *,
    published_digests: set[str] | None = None,
) -> tuple[dict[str, str], set[str]]:
    """Read, verify, scan, and publish every session file, closing streams on error."""
    flagged: set[str] = set()
    staged: dict[str, str] = {}
    for batch in _batches(files):
        names = [staged_name(row.session_id, file.ordinal) for file in batch]
        # Storage waits overlap; a file past the small size is alone and streams.
        opener = _open if batch[0].size > _SMALL_FILE_BYTES else _fetch
        outcomes = await asyncio.gather(
            *(
                asyncio.to_thread(opener, storage, file, name)
                for file, name in zip(batch, names, strict=True)
            ),
            return_exceptions=True,
        )
        opened_sources = [
            outcome for outcome in outcomes if not isinstance(outcome, BaseException)
        ]
        try:
            sources = _all(outcomes)
            # One at a time: scanning is the processor's work, under one time budget.
            reads = [
                await asyncio.to_thread(
                    _check, source, file, scans(file.path, file.size)
                )
                for file, source in zip(batch, sources, strict=True)
            ]
        finally:
            for source in opened_sources:
                source.stream.close()
        flagged |= {
            file.path for file, read in zip(batch, reads, strict=True) if read.flagged
        }
        sent = [
            (file, name, read)
            for file, name, read in zip(batch, names, reads, strict=True)
            if read.version is not None
        ]
        _all(
            await asyncio.gather(
                *(
                    _publish(storage, file, name, read, published_digests)
                    for file, name, read in sent
                ),
                return_exceptions=True,
            )
        )
        staged |= {name: read.version for _, name, read in sent if read.version}
    return staged, flagged


async def _history_files(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    target: Task,
    jobs: set[str],
) -> set[tuple[str, int]]:
    """Offer reuse only for evidence retained by this owner in the same family."""
    outputs = await session.scalars(
        sa.select(JobSubmission.output_dir)
        .join(Task, Task.task_id == JobSubmission.task_id)
        .where(
            JobSubmission.submitted_by == principal.user_id,
            JobSubmission.purged_at.is_(None),
            JobSubmission.imported_history.is_not(None),
            JobSubmission.imported_history["job"].astext.in_(jobs),
            Task.org == target.org,
            Task.name == target.name,
        )
    )
    files: set[tuple[str, int]] = set()
    for output in outputs:
        if output and (digest := task_reference_digest(output)):
            try:
                entries = await bundle_entries(storage, digest)
            except (LegacyTarballBundle, LayerManifestError, FileNotFoundError):
                continue
            files.update(
                (e.digest, e.size) for e in entries if e.digest and e.size is not None
            )
    return files


async def _history_target(
    session: AsyncSession, principal: Principal, task_id: UUID
) -> Task:
    """Only the contributor can attach private history to a task family."""
    task = await session.get(Task, task_id)
    if task is None or task.contributor_id != principal.user_id:
        raise UploadRefused("history requires an owned task")
    return task


async def _publish_history_files(
    storage: ObjectStorage,
    row: UploadSession,
    files: list[UploadSessionFile],
    scans: Callable[[str, int], MemberScan],
) -> tuple[dict[str, str], set[str]]:
    """Publish once per blob. Share verdicts only where the name has no effect."""
    first: dict[tuple[str, int], UploadSessionFile] = {}
    shared: dict[tuple[str, int], str] = {}
    representatives: dict[str, str] = {}
    aliases = []
    for file in files:
        key = (file.digest, file.size)
        representative = (
            file.path if name_matters(file.path) else shared.setdefault(key, file.path)
        )
        representatives[file.path] = representative
        if key not in first:
            first[key] = file
        elif representative == file.path:
            aliases.append(file)
    # Only the first occurrence can be staged. Its aliases can read CAS
    # as soon as that occurrence has been published.
    staged, flagged = await _read_and_publish_files(
        storage, row, list(first.values()), scans
    )
    if aliases:
        _, additional = await _read_and_publish_files(storage, row, aliases, scans)
        flagged.update(additional)
    return staged, {
        path
        for path, representative in representatives.items()
        if representative in flagged
    }


async def _finalize(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    row: UploadSession,
    key_prefix: str,
) -> IngestResult | HistoryImportRead:
    """Verify, publish, check and index an open session's files, then mark it done."""
    files = list(
        await session.scalars(
            sa.select(UploadSessionFile)
            .where(UploadSessionFile.session_id == row.session_id)
            .order_by(UploadSessionFile.ordinal)
        )
    )
    scans = member_scan(key_prefix, row.allow)
    if row.history_task_id is not None:
        from ge_api.services.task_history import import_history
        from ge_api.services.upload_secrets import check_entry_secrets

        task = await _history_target(session, principal, row.history_task_id)
        staged, flagged = await _publish_history_files(storage, row, files, scans)
        entries = _layer_entries(files)
        await check_entry_secrets(
            storage,
            entries,
            flagged,
            row.allow,
            # Like Git imports, retain private native sessions as opaque archives.
            archives=False,
        )
        counts = await import_history(session, storage, principal, task, entries)
        row.history_summary = counts
        row.finalized_at = datetime.now(UTC)
        await session.commit()
        await _drop_staged(storage, staged)
        return HistoryImportRead(history_summary=counts, created=True)
    staged, flagged = await _read_and_publish_files(storage, row, files, scans)
    entries = _layer_entries(files)
    manifest = await storage.put_bytes(
        encode_layer_manifest(entries), content_type=CONTENT_TYPE
    )
    unpacked = sum(file.size for file in files)
    streamed = StreamedBundle(manifest, entries, unpacked, frozenset(flagged))
    await check_upload_secrets(storage, streamed, allow=row.allow)
    prepared = await prepare_stored_bundle(
        storage, manifest.digest, unpacked_bytes=unpacked, uploader_id=principal.user_id
    )
    result = await index_prepared_bundle(session, principal, prepared)
    if result.created:
        # As `POST /bundles` does: the pusher's benchmarks follow the new version.
        await follow_pushed_version(session, principal, result.task)
    row.task_id = result.task.task_id
    row.finalized_at = datetime.now(UTC)
    await record_upload(
        session,
        principal.user_id,
        LocalTransfer.TASK_PUSH,
        row.task_id,
        sum(file.size for file in files if file.needed),
        upload_id=row.session_id,
    )
    if prepared.archive_digest != manifest.digest:
        # A retry reconstructs the prepared manifest. Meter the original upload above.
        entries = await bundle_entries(storage, prepared.archive_digest)
        declaration = next(entry for entry in entries if entry.path == "task.toml")
        uploaded = next(file for file in files if file.path == declaration.path)
        assert declaration.digest is not None and declaration.size is not None
        uploaded.digest, uploaded.size = declaration.digest, declaration.size
    await session.commit()
    await _drop_staged(storage, staged)
    return result


async def _drop_staged(storage: ObjectStorage, staged: dict[str, str]) -> None:
    """Delete an indexed upload's staged copies; one that fails is left to the sweep."""
    names = list(staged)
    failed = 0
    for at in range(0, len(names), _DROP_BATCH):
        outcomes = await asyncio.gather(
            *(
                storage.drop_staged(name, version=staged[name])
                for name in names[at : at + _DROP_BATCH]
            ),
            return_exceptions=True,
        )
        failed += sum(isinstance(outcome, Exception) for outcome in outcomes)
    if failed:
        logger.warning("left %d staged upload files for the staging sweep", failed)


async def _indexed(session: AsyncSession, row: UploadSession) -> IngestResult:
    """A finalized session's task again, with the archive digest and size of the files
    this session listed: the task's own archive may be an earlier one of other modes."""
    task = None if row.task_id is None else await session.get(Task, row.task_id)
    gate = None if task is None else await session.get(ValidityGateResult, task.task_id)
    if task is None or gate is None:
        raise UploadSessionNotFound(f"upload {row.session_id}'s task is gone")
    files = list(
        await session.scalars(
            sa.select(UploadSessionFile)
            .where(UploadSessionFile.session_id == row.session_id)
            .order_by(UploadSessionFile.ordinal)
        )
    )
    archive = digest_bytes(encode_layer_manifest(_layer_entries(files)))
    size = sum(file.size for file in files)
    return IngestResult(task, task.digest, archive, size, False, gate)


def _batches(files: Sequence[UploadSessionFile]) -> Iterator[list[UploadSessionFile]]:
    """The files in order, grouped for the read-back: up to `_READ_TOGETHER` small
    ones together, and each larger file by itself."""
    batch: list[UploadSessionFile] = []
    for file in files:
        if file.size > _SMALL_FILE_BYTES:
            if batch:
                yield batch
            yield [file]
            batch = []
            continue
        batch.append(file)
        if len(batch) == _READ_TOGETHER:
            yield batch
            batch = []
    if batch:
        yield batch


def _all[T](outcomes: Sequence[T | BaseException]) -> list[T]:
    """The gathered results, or the first failure in file order, raised."""
    results: list[T] = []
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
        results.append(outcome)
    return results


def _changed(file: UploadSessionFile) -> str:
    """The refusal for a staged file written again while finalize was reading it."""
    return f"{file.path}: the upload changed while it was being checked; push again"


def _gone(file: UploadSessionFile) -> UploadNotSent:
    """The refusal for a file with nothing to read back: never sent, or a copy the
    caller was told to skip that storage no longer holds."""
    if file.needed:
        return UploadNotSent(f"{file.path} was not uploaded")
    return UploadNotSent(
        f"{file.path}: the copy kept from your earlier version is missing from "
        "storage; report this"
    )


class _Source(NamedTuple):
    """One file opened for its read-back: its bytes, and the staged version they are
    (None for a file the caller already held)."""

    stream: IO[bytes]
    version: str | None


class _ReadBack(NamedTuple):
    """One file as finalize read it: its MD5, whether the scan flagged it, and the
    staged version read (None for a file the caller already held)."""

    md5: str
    flagged: bool
    version: str | None


def _open(storage: ObjectStorage, file: UploadSessionFile, name: str) -> _Source:
    """Open one file for its read-back, staged or already held (blocking)."""
    try:
        if file.needed:
            opened = storage.open_staged(name)
            return _Source(opened.stream, opened.version)
        held = storage.open_reader(file.digest, expected_size=file.size)
        return _Source(held, None)
    except FileNotFoundError as exc:
        raise _gone(file) from exc


@contextmanager
def _read_errors(file: UploadSessionFile) -> Iterator[None]:
    """A read's storage failures as the file's own refusal."""
    try:
        yield
    except CorruptObject as exc:
        raise UploadRefused(f"{file.path}: stored bytes differ: {exc}") from exc
    except FileNotFoundError as exc:
        # A store that reads lazily finds a missing or replaced object only here.
        raise (UploadRefused(_changed(file)) if file.needed else _gone(file)) from exc


def _fetch(storage: ObjectStorage, file: UploadSessionFile, name: str) -> _Source:
    """A small file read whole, one byte past its listed size at most, so that its
    wait on storage overlaps other files' (blocking)."""
    source = _open(storage, file, name)
    held, wanted = io.BytesIO(), file.size + 1
    with _read_errors(file), source.stream as stream:
        while held.tell() < wanted and (chunk := stream.read(wanted - held.tell())):
            held.write(chunk)
    held.seek(0)
    return _Source(held, source.version)


def _check(source: _Source, file: UploadSessionFile, scan: MemberScan) -> _ReadBack:
    """Hash and scan one opened file, refusing bytes that differ from the list
    (blocking)."""
    hashing = HashingReader(source.stream, md5=True)
    with _read_errors(file), source.stream:
        while chunk := hashing.read(STREAM_CHUNK_BYTES):
            scan.feed(chunk)
            if hashing.size > file.size:
                break
    if hashing.size != file.size or hashing.digest != file.digest:
        raise UploadRefused(
            f"{file.path}: the uploaded bytes are not the listed "
            f"{file.size} bytes at {file.digest}"
        )
    return _ReadBack(hashing.md5_base64, scan.close(), source.version)


async def _publish(
    storage: ObjectStorage,
    file: UploadSessionFile,
    name: str,
    read: _ReadBack,
    published_digests: set[str] | None = None,
) -> None:
    """Publish the staged version that was read back and no other: the client can
    still write its staging object, and the copy stays until the task is indexed."""
    if read.version is None:
        return
    try:
        await storage.publish_staged(
            name, version=read.version, digest=file.digest, size=file.size, md5=read.md5
        )
    except CorruptObject as exc:
        raise UploadRefused(_changed(file)) from exc
    if published_digests is not None:
        published_digests.add(file.digest)


def _layer_entries(
    files: Sequence[UploadSessionFile | UploadFileRef],
) -> tuple[LayerEntry, ...]:
    """The task's layer manifest entries, its folders listed as the tree lists them."""
    entries: dict[str, LayerEntry] = {}
    for file in files:
        mode = EXECUTABLE_MODE if file.executable else REGULAR_MODE
        entries[file.path] = LayerEntry(file.path, file.digest, file.size, mode=mode)
        for parent in list(PurePosixPath(file.path).parents)[:-1]:
            folder = parent.as_posix()
            entries.setdefault(folder, LayerEntry(folder, directory=True))
    return tuple(sorted(entries.values(), key=lambda entry: entry.path))
