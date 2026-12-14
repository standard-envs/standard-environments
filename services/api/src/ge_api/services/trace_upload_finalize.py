"""Trace-group upload finalization: unlocked CAS publish, keepalive, and commit."""

from __future__ import annotations

import asyncio
import io
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import IO, NamedTuple
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    TraceFolder,
    TraceGroup,
    TraceGroupStatus,
    TraceSource,
    UploadSession,
    UploadSessionFile,
)
from ge_api.services import traces as trace_service
from ge_api.services.bundle_stream import MemberScan, UploadRefused
from ge_api.services.launch_gate import require_prepaid_launch_balance
from ge_api.services.live_changes import notify_trace_folder
from ge_api.services.local_transfer import LocalTransfer, record_upload
from ge_cli_core.trace_layout import (
    MAX_CODEX_META_LINE_BYTES,
    TraceGroupLayout,
    TraceLayoutError,
    validate_trace_group_links,
    validate_trace_group_paths,
)
from ge_core.layer_manifest import CONTENT_TYPE, LayerEntry, encode_layer_manifest
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.storage_stream import CorruptObject


class TraceUploadResult(NamedTuple):
    """The trace group a `trace_group` finalize created or returned on repeat."""

    group: TraceGroup
    created: bool


class NoOpScan:
    """No-op byte scanner for `trace_group` uploads (D4 masks at conversion)."""

    def feed(self, chunk: bytes) -> None:
        """Accept bytes without refusing credential shapes."""
        del chunk

    def close(self) -> bool:
        """Never flag trace upload bytes as a refusal."""
        return False


async def lock_trace_folder_for_finalize(
    session: AsyncSession, principal: Principal, peek: UploadSession
) -> TraceFolder:
    """Lock the target folder before the session row to match folder deletion order."""
    if peek.folder_id is not None:
        return await trace_service.require_owned_folder(
            session, principal, peek.folder_id
        )
    if peek.folder_name is not None:
        return await trace_service.get_or_create_trace_folder(
            session, principal, peek.folder_name
        )
    raise trace_service.TraceNotFound("Trace folder not found")


async def touch_session_activity(
    session: AsyncSession, session_id: UUID, *, lease_extension: timedelta
) -> None:
    """Refresh `last_active_at` and extend `expires_at` while unlocked I/O runs."""
    floor = datetime.now(UTC) + lease_extension
    await session.execute(
        sa.update(UploadSession)
        .where(
            UploadSession.session_id == session_id,
            UploadSession.finalized_at.is_(None),
        )
        .values(
            last_active_at=sa.func.now(),
            expires_at=sa.func.greatest(UploadSession.expires_at, floor),
        )
    )
    await session.commit()


# polling-allowed: lease-expiry with_activity_keepalive refreshes upload lease
async def with_activity_keepalive[T](
    session: AsyncSession,
    session_id: UUID,
    coro: Coroutine[object, object, T],
    *,
    interval_seconds: float,
    lease_extension: timedelta,
) -> T:
    """Run *coro* while refreshing `last_active_at` and `expires_at` on each tick."""
    task: asyncio.Task[T] = asyncio.create_task(coro)
    try:
        # Activity keepalive (CLAUDE.md Code rule 11): waits on *task* and only
        # refreshes the lease while unlocked storage I/O remains in flight.
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=interval_seconds)
            if done:
                return task.result()
            await touch_session_activity(
                session, session_id, lease_extension=lease_extension
            )
        return task.result()
    except BaseException:
        task.cancel()
        with suppress(BaseException):
            await task
        raise


def iter_bounded_utf8_lines(
    raw: IO[bytes], *, max_bytes: int | None = None
) -> Iterator[str]:
    """Yield UTF-8 lines from *raw*, refusing lines past `MAX_CODEX_META_LINE_BYTES`."""
    limit = MAX_CODEX_META_LINE_BYTES + 1
    reader: IO[bytes] = io.BufferedReader(raw) if isinstance(raw, io.RawIOBase) else raw
    total = 0
    try:
        while True:
            read_limit = limit
            if max_bytes is not None:
                remaining = max_bytes - total
                if remaining < 0:
                    raise TraceLayoutError("Codex rollout exceeds declared file size")
                read_limit = min(limit, remaining + 1)
            chunk = reader.readline(read_limit)
            if not chunk:
                break
            if len(chunk) > MAX_CODEX_META_LINE_BYTES:
                raise TraceLayoutError(
                    "Codex rollout line exceeds metadata record size limit"
                )
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise TraceLayoutError("Codex rollout exceeds declared file size")
            yield chunk.decode("utf-8", errors="replace")
    finally:
        reader.close()


async def finalized_trace_group(
    session: AsyncSession,
    row: UploadSession,
    *,
    not_found_error: Callable[[str], Exception],
) -> TraceUploadResult:
    """Return a finalized trace_group upload's group again on repeat finalize."""
    group = (
        None
        if row.trace_group_id is None
        else await session.get(TraceGroup, row.trace_group_id)
    )
    if group is None:
        raise not_found_error(f"upload {row.session_id}'s trace group is gone")
    return TraceUploadResult(group, False)


async def finalize_trace_group(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    peek: UploadSession,
    *,
    published_digests: set[str] | None = None,
    interval_seconds: float,
    lease_extension: timedelta,
    staged_name: Callable[[UUID, int], str],
    gone: Callable[[UploadSessionFile], Exception],
    read_and_publish: Callable[
        [
            ObjectStorage,
            UploadSession,
            list[UploadSessionFile],
            Callable[[str, int], MemberScan],
            set[str] | None,
        ],
        Awaitable[tuple[dict[str, str], set[str]]],
    ],
    layer_entries: Callable[[list[UploadSessionFile]], Sequence[LayerEntry]],
    owned_session: Callable[[AsyncSession, Principal, UUID], Awaitable[UploadSession]],
    drop_staged: Callable[[ObjectStorage, dict[str, str]], Awaitable[None]],
    finalized_lookup: Callable[
        [AsyncSession, UploadSession], Awaitable[TraceUploadResult]
    ],
) -> TraceUploadResult:
    """Verify and publish trace files unlocked, then lock folder and session."""
    if peek.folder_id is not None:
        owned_id = await session.scalar(
            sa.select(TraceFolder.folder_id).where(
                TraceFolder.folder_id == peek.folder_id,
                TraceFolder.owner_id == principal.user_id,
            )
        )
        if owned_id is None:
            raise trace_service.TraceNotFound("Trace folder not found")
    elif peek.folder_name is None:
        raise trace_service.TraceNotFound("Trace folder not found")
    # The folder is the caller's, and its owner pays for the conversion (STA-741).
    organization_id = await require_prepaid_launch_balance(
        session, user_id=principal.user_id
    )
    files = list(
        await session.scalars(
            sa.select(UploadSessionFile)
            .where(UploadSessionFile.session_id == peek.session_id)
            .order_by(UploadSessionFile.ordinal)
        )
    )
    # Refresh activity and extend expiry before unlocked storage I/O so neither
    # idle nor expiry eviction in `open_session` can reap a finalizing trace upload.
    await touch_session_activity(
        session, peek.session_id, lease_extension=lease_extension
    )

    async def _publish_trace_objects() -> tuple[
        TraceGroupLayout, dict[str, str], StoredObject
    ]:
        """Validate paths/links and publish trace files and manifest unlocked."""
        try:
            layout = await asyncio.to_thread(
                validate_trace_group_paths, [file.path for file in files]
            )
        except TraceLayoutError as exc:
            raise UploadRefused(str(exc)) from exc
        is_multi_codex = (
            layout.source == TraceSource.CODEX.value and layout.lane_count > 1
        )
        by_path = {file.path: file for file in files}
        if is_multi_codex:

            def _open_staged_codex_lines(path: str) -> Iterator[str]:
                """Stream byte-bounded UTF-8 lines from a staged Codex rollout."""
                file = by_path[path]
                try:
                    opened = storage.open_staged(
                        staged_name(peek.session_id, file.ordinal)
                    )
                except FileNotFoundError as exc:
                    raise gone(file) from exc
                return iter_bounded_utf8_lines(opened.stream, max_bytes=file.size)

            try:
                layout = await asyncio.to_thread(
                    validate_trace_group_links, layout, _open_staged_codex_lines
                )
            except (CorruptObject, FileNotFoundError) as exc:
                raise UploadRefused(
                    f"codex rollout changed during scan: {exc}"
                ) from exc
            except TraceLayoutError as exc:
                raise UploadRefused(str(exc)) from exc
        # D4: trace_group bytes skip credential refusal here; conversion masks them.
        # Review (PR 3446), declined: STA-172 D4 forbids upload-time secret refusal,
        # and STA-280/283 store pending uploads in shared CAS then retire the root.
        staged, _flagged = await read_and_publish(
            storage,
            peek,
            files,
            lambda _path, _size: NoOpScan(),
            published_digests,
        )
        if is_multi_codex:

            def _open_codex_lines(path: str) -> Iterator[str]:
                """Stream byte-bounded UTF-8 lines from a verified CAS rollout."""
                file = by_path[path]
                raw = storage.open_reader(file.digest, expected_size=file.size)
                return iter_bounded_utf8_lines(raw, max_bytes=file.size)

            try:
                layout = await asyncio.to_thread(
                    validate_trace_group_links, layout, _open_codex_lines
                )
            except (CorruptObject, FileNotFoundError) as exc:
                raise UploadRefused(
                    f"codex rollout could not be re-read: {exc}"
                ) from exc
            except TraceLayoutError as exc:
                raise UploadRefused(str(exc)) from exc
        entries = layer_entries(files)
        manifest = await storage.put_bytes(
            encode_layer_manifest(entries), content_type=CONTENT_TYPE
        )
        if published_digests is not None:
            published_digests.add(manifest.digest)
        return layout, staged, manifest

    layout, staged, manifest = await with_activity_keepalive(
        session,
        peek.session_id,
        _publish_trace_objects(),
        interval_seconds=interval_seconds,
        lease_extension=lease_extension,
    )
    # Lock trace_folders before upload_sessions only for the short commit step,
    # keeping storage I/O outside the folder lock and matching delete_trace_folder.
    folder = await lock_trace_folder_for_finalize(session, principal, peek)
    row = await owned_session(session, principal, peek.session_id)
    if row.finalized_at is not None:
        return await finalized_lookup(session, row)
    now = datetime.now(UTC)
    group = TraceGroup(
        group_id=uuid4(),
        folder_id=folder.folder_id,
        label=row.trace_label or layout.default_label,
        source=TraceSource(layout.source),
        status=TraceGroupStatus.UPLOADED,
        failure=None,
        upload_manifest_digest=manifest.digest,
        lead_path=layout.lead_path,
        uploaded_at=now,
        byte_count=sum(file.size for file in files),
        lane_count=layout.lane_count,
        organization_id=organization_id,
    )
    session.add(group)
    await session.flush()
    row.trace_group_id = group.group_id
    row.finalized_at = now
    await record_upload(
        session,
        principal.user_id,
        LocalTransfer.TRACE_PUSH,
        row.session_id,
        sum(file.size for file in files if file.needed),
        upload_id=row.session_id,
        organization_id=organization_id,
    )
    await notify_trace_folder(session, folder.folder_id)
    await session.commit()
    await drop_staged(storage, staged)
    return TraceUploadResult(group, True)
