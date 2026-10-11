"""Task uploads that skip the web tier: the client lists a task's files and sends those
its own versions lack straight to object storage; finalize checks and indexes them."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Task,
    UploadSession,
    UploadSessionFile,
    User,
    ValidityGateResult,
)
from ge_api.schemas import (
    UploadSessionCreate,
    UploadSessionRead,
    UploadTargetPage,
    UploadTargetRead,
)
from ge_api.services.authoring import MAX_TREE_ENTRIES
from ge_api.services.bundle_stream import (
    MAX_MEMBER_PATH_BYTES,
    MemberScan,
    StreamedBundle,
    UploadRefused,
)
from ge_api.services.bundles import (
    BundleError,
    IngestResult,
    index_prepared_bundle,
    prepare_stored_bundle,
)
from ge_api.services.private_versions import follow_pushed_version
from ge_api.services.upload_secrets import check_upload_secrets, member_scan
from ge_core.bundle import (
    MAX_BUNDLE_DECOMPRESSED_BYTES,
    MAX_BUNDLE_ENTRIES,
    LegacyTarballBundle,
    bundle_entries,
)
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    EXECUTABLE_MODE,
    REGULAR_MODE,
    LayerEntry,
    LayerManifestError,
    encode_layer_manifest,
)
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.secret_scan import allow_limits_refusal, task_toml_refusal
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
#: Upload targets one page signs.
TARGET_PAGE = 100
#: Staged copies deleted at once after a finalize.
_DROP_BATCH = 16
#: The caller's newest versions of the pushed task whose files are skipped.
SKIP_VERSIONS = 5


class UploadSessionNotFound(LookupError):
    """No open session of the caller's has this id."""


class UploadSessionLimit(RuntimeError):
    """The caller holds `MAX_OPEN_SESSIONS` open sessions, none of them idle."""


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
    """Check the file list, then record it with the files the caller must send."""
    _check_files(body)
    if refusal := allow_limits_refusal(body.allow):
        raise UploadRefused(refusal)
    now = datetime.now(UTC)
    owned = await _owned_digests(session, storage, principal, body.task)
    # One caller's opens run one at a time, in every API process, so the cap holds;
    # a no-key lock, taken after the storage reads, holds up nothing else of theirs.
    await session.execute(
        sa.select(User.user_id)
        .where(User.user_id == principal.user_id)
        .with_for_update(key_share=True)
    )
    await session.execute(
        sa.delete(UploadSession).where(
            UploadSession.owner_id == principal.user_id,
            UploadSession.expires_at <= now,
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
            "active in the last 10 minutes; finish or cancel one first"
        )
    if over > 0:
        await session.execute(
            sa.delete(UploadSession).where(UploadSession.session_id.in_(idle[:over]))
        )
    row = UploadSession(
        owner_id=principal.user_id,
        task_name=body.task,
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
    session.add_all(files)
    await session.commit()
    needed = [file for file in files if file.needed]
    return UploadSessionRead(
        session_id=row.session_id,
        expires_at=row.expires_at,
        file_count=len(files),
        needed_count=len(needed),
        needed_bytes=sum(file.size for file in needed),
    )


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
        path = PurePosixPath(ref.path)
        if (
            len(ref.path.encode()) > MAX_MEMBER_PATH_BYTES
            or "\\" in ref.path
            or path.is_absolute()
            or path.as_posix() != ref.path
            or any(part in {"", ".", ".."} for part in path.parts)
        ):
            raise UploadRefused(f"bundle member has an unsafe path: {ref.path!r}")
        folders = {parent.as_posix() for parent in path.parents} - {"."}
        if folders & paths:
            raise UploadRefused(f"{ref.path} is nested below a file")
        listed |= folders | {ref.path}
    if len(listed) > MAX_TREE_ENTRIES:
        raise UploadRefused(
            f"bundle lists more than {MAX_TREE_ENTRIES} entries with its folders"
        )
    toml = next((ref for ref in body.files if ref.path == "task.toml"), None)
    if toml is None:
        raise UploadRefused("bundle has no task.toml at its root")
    if refusal := task_toml_refusal(toml.size):
        raise UploadRefused(refusal)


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
    session: AsyncSession, principal: Principal, session_id: UUID
) -> UploadSession:
    """The caller's unexpired session, locked; anyone else's reads as not found."""
    row = await session.scalar(
        sa.select(UploadSession)
        .where(
            UploadSession.session_id == session_id,
            UploadSession.owner_id == principal.user_id,
            UploadSession.expires_at > datetime.now(UTC),
        )
        .with_for_update()
    )
    if row is None:
        raise UploadSessionNotFound(
            f"no open upload {session_id}: it expired or a newer push replaced it"
        )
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
    """Signed targets for up to *limit* needed files from ordinal *start*; a client
    mid-upload reads one to show it is still going."""
    row = await _owned_session(session, principal, session_id)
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
    page = files[:limit]
    urls = await asyncio.gather(
        *(
            storage.upload_url(staged_name(row.session_id, f.ordinal), size=f.size)
            for f in page
        )
    )
    return UploadTargetPage(
        items=[
            UploadTargetRead(
                ordinal=file.ordinal,
                path=file.path,
                size=file.size,
                protocol="put" if url is None else "gcs-resumable",
                url=(
                    f"/uploads/{row.session_id}/files/{file.ordinal}"
                    if url is None
                    else url
                ),
            )
            for file, url in zip(page, urls, strict=True)
        ],
        next_start=files[limit].ordinal if len(files) > limit else None,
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


async def finalize(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    session_id: UUID,
    *,
    key_prefix: str,
) -> IngestResult:
    """Read every file back (staged or already held), verify and scan it, publish the
    staged ones, then check credentials and index exactly as `POST /bundles` does."""
    row = await _owned_session(session, principal, session_id)
    if row.finalized_at is not None:
        return await _indexed(session, row)
    try:
        return await _finalize(session, storage, principal, row, key_prefix)
    except (UploadRefused, BundleError, LegacyTarballBundle, TooLarge):
        # These bytes are refused for good, so the session ends and frees its slot.
        await session.rollback()
        await session.execute(
            sa.delete(UploadSession).where(
                UploadSession.session_id == session_id,
                UploadSession.finalized_at.is_(None),
            )
        )
        await session.commit()
        raise


async def close_session(
    session: AsyncSession, principal: Principal, session_id: UUID
) -> None:
    """End the caller's open session, as a client does when its push fails; its staged
    files are left to the staging sweep."""
    closed = await session.execute(
        sa.delete(UploadSession).where(
            UploadSession.session_id == session_id,
            UploadSession.owner_id == principal.user_id,
            UploadSession.finalized_at.is_(None),
        )
    )
    if not int(getattr(closed, "rowcount", 0) or 0):
        raise UploadSessionNotFound(f"no open upload {session_id}")


async def _finalize(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    row: UploadSession,
    key_prefix: str,
) -> IngestResult:
    """Verify, publish, check and index an open session's files, then mark it done."""
    files = list(
        await session.scalars(
            sa.select(UploadSessionFile)
            .where(UploadSessionFile.session_id == row.session_id)
            .order_by(UploadSessionFile.ordinal)
        )
    )
    scans = member_scan(key_prefix, row.allow)
    flagged: set[str] = set()
    staged: dict[str, str] = {}
    for file in files:
        name = staged_name(row.session_id, file.ordinal)
        read = await asyncio.to_thread(
            _read_back, storage, file, name, scans(file.path, file.size)
        )
        if read.flagged:
            flagged.add(file.path)
        if read.version is None:
            continue
        # The client can still write its staging object, so only the version read
        # back is published; the copy stays until the task is indexed, for a retry.
        try:
            await storage.publish_staged(
                name,
                version=read.version,
                digest=file.digest,
                size=file.size,
                md5=read.md5,
            )
        except CorruptObject as exc:
            raise UploadRefused(_changed(file)) from exc
        staged[name] = read.version
    entries = _layer_entries(files)
    manifest = await storage.put_bytes(
        encode_layer_manifest(entries), content_type=CONTENT_TYPE
    )
    unpacked = sum(file.size for file in files)
    streamed = StreamedBundle(manifest, entries, unpacked, frozenset(flagged))
    await check_upload_secrets(storage, streamed, allow=row.allow)
    prepared = await prepare_stored_bundle(
        storage, manifest.digest, unpacked_bytes=unpacked
    )
    result = await index_prepared_bundle(session, principal, prepared)
    if result.created:
        # As `POST /bundles` does: the pusher's benchmarks follow the new version.
        await follow_pushed_version(session, principal, result.task)
    row.task_id = result.task.task_id
    row.finalized_at = datetime.now(UTC)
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


def _changed(file: UploadSessionFile) -> str:
    """The refusal for a staged file written again while finalize was reading it."""
    return f"{file.path}: the upload changed while it was being checked; push again"


class _ReadBack(NamedTuple):
    """One file as finalize read it: its MD5, whether the scan flagged it, and the
    staged version read (None for a file the caller already held)."""

    md5: str
    flagged: bool
    version: str | None


async def _indexed(session: AsyncSession, row: UploadSession) -> IngestResult:
    """A finalized session's task again, as an ingest of bytes already indexed."""
    task = None if row.task_id is None else await session.get(Task, row.task_id)
    gate = None if task is None else await session.get(ValidityGateResult, task.task_id)
    if task is None or gate is None or task.archive_digest is None:
        raise UploadSessionNotFound(f"upload {row.session_id}'s task is gone")
    size = await session.scalar(
        sa.select(sa.func.coalesce(sa.func.sum(UploadSessionFile.size), 0)).where(
            UploadSessionFile.session_id == row.session_id
        )
    )
    return IngestResult(task, task.digest, task.archive_digest, size or 0, False, gate)


def _read_back(
    storage: ObjectStorage, file: UploadSessionFile, name: str, scan: MemberScan
) -> _ReadBack:
    """Stream one file through *scan*, staged or already held, refusing bytes that
    differ from the list (blocking)."""
    version: str | None = None
    try:
        if file.needed:
            opened = storage.open_staged(name)
            source, version = opened.stream, opened.version
        else:
            source = storage.open_reader(file.digest, expected_size=file.size)
    except FileNotFoundError as exc:
        raise UploadNotSent(f"{file.path} was not uploaded") from exc
    hashing = HashingReader(source, md5=True)
    try:
        with source:
            while chunk := hashing.read(STREAM_CHUNK_BYTES):
                scan.feed(chunk)
                if hashing.size > file.size:
                    break
    except CorruptObject as exc:
        raise UploadRefused(f"{file.path}: stored bytes differ: {exc}") from exc
    except FileNotFoundError as exc:
        # A store that reads lazily finds a missing or replaced object only here.
        if file.needed:
            raise UploadRefused(_changed(file)) from exc
        raise UploadNotSent(
            f"{file.path}: the copy kept from your earlier version is missing from "
            "storage; report this"
        ) from exc
    if hashing.size != file.size or hashing.digest != file.digest:
        raise UploadRefused(
            f"{file.path}: the uploaded bytes are not the listed "
            f"{file.size} bytes at {file.digest}"
        )
    return _ReadBack(hashing.md5_base64, scan.close(), version)


def _layer_entries(files: list[UploadSessionFile]) -> tuple[LayerEntry, ...]:
    """The task's layer manifest entries, its folders listed as the tree lists them."""
    entries: dict[str, LayerEntry] = {}
    for file in files:
        mode = EXECUTABLE_MODE if file.executable else REGULAR_MODE
        entries[file.path] = LayerEntry(file.path, file.digest, file.size, mode=mode)
        for parent in list(PurePosixPath(file.path).parents)[:-1]:
            folder = parent.as_posix()
            entries.setdefault(folder, LayerEntry(folder, directory=True))
    return tuple(sorted(entries.values(), key=lambda entry: entry.path))
