"""Unit tests for `trace_group` finalize, D4 policy, Codex links, and CAS cleanup."""

from __future__ import annotations

import asyncio
import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi import HTTPException, Response
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    TraceFolder,
    TraceGroup,
    TraceGroupStatus,
    TraceSource,
    UploadSession,
    UploadSessionFile,
)
from ge_api.routers import uploads as uploads_router
from ge_api.routers.traces import TraceGroupRead
from ge_api.services import upload_sessions
from ge_api.services.upload_secrets import SecretsRefused
from ge_api.services.upload_sessions import UploadRefused, finalize
from ge_core.layer_manifest import (
    REGULAR_MODE,
    decode_layer_manifest,
    digest_bytes,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.storage_stream import CorruptObject
from ge_core.trace_layout import MAX_CODEX_META_LINE_BYTES, TraceLayoutError

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
SHAREE = Principal(user_id="sharee", role=Role.CONTRIBUTOR)
FOLDER_ID = UUID(int=10)
GROUP_ID = UUID(int=20)
SESSION_ID = UUID(int=30)
NOW = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)


class _OpenedStaged:
    """In-memory staged object handle matching `storage.open_staged()`."""

    def __init__(self, data: bytes, version: str = "v1") -> None:
        """Store staged bytes and version tag."""
        self.stream = io.BytesIO(data)
        self.version = version


class _FailingReadStream:
    """Staged stream that raises `FileNotFoundError` mid-scan (replaced object)."""

    def readline(self, _limit: int = -1) -> bytes:
        """Simulate GCS generation mismatch when a staged object is replaced."""
        raise FileNotFoundError("generation mismatch")

    def close(self) -> None:
        """No-op stream close."""


class _MemoryStorage:
    """Minimal in-memory `ObjectStorage` double for finalize unit tests."""

    def __init__(self, staged: dict[str, bytes] | None = None) -> None:
        """Initialize staged and published object maps."""
        self.staged: dict[str, bytes] = dict(staged or {})
        self.published: dict[str, bytes] = {}
        self.dropped: list[str] = []
        self.cleared: list[str] = []

    def open_staged(self, name: str) -> _OpenedStaged:
        """Open a staged file by name or raise `FileNotFoundError`."""
        if name not in self.staged:
            raise FileNotFoundError(name)
        return _OpenedStaged(self.staged[name])

    async def publish_staged(
        self, name: str, *, version: str, digest: str, size: int, md5: str
    ) -> None:
        """Copy staged bytes into the published CAS map."""
        del version, size, md5
        self.published[digest] = self.staged[name]

    async def put_bytes(self, data: bytes, *, content_type: str = "") -> StoredObject:
        """Store raw bytes (such as the layer manifest) and return its digest."""
        del content_type
        digest = digest_bytes(data)
        self.published[digest] = data
        return StoredObject(digest=digest, size_bytes=len(data))

    def open_reader(
        self, digest: str, *, expected_size: int | None = None
    ) -> io.BytesIO:
        """Return a readable stream for a published CAS digest."""
        del expected_size
        if digest not in self.published:
            raise FileNotFoundError(digest)
        return io.BytesIO(self.published[digest])

    def read_range(self, digest: str, start: int, end: int) -> bytes:
        """Read an inclusive byte slice from published CAS objects."""
        return self.published[digest][start : end + 1]

    async def drop_staged(self, name: str, *, version: str) -> None:
        """Record staged object cleanup."""
        del version
        self.dropped.append(name)

    async def clear_staged(self, prefix: str) -> None:
        """Record staged prefix cleanup on cancellation or failure."""
        self.cleared.append(prefix)


def _sql(statement: sa.ClauseElement) -> str:
    """Compile a SQLAlchemy clause to normalized PostgreSQL SQL with literals."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


def _task_session_row(owner: Principal = OWNER) -> UploadSession:
    """Build an open task `UploadSession` row owned by *owner*."""
    return UploadSession(
        session_id=SESSION_ID,
        owner_id=owner.user_id,
        kind="task",
        task_name="acme/demo",
        allow=[],
        expires_at=NOW + timedelta(hours=1),
        created_at=NOW,
        last_active_at=NOW,
    )


def _trace_session_row(
    *,
    owner: Principal = OWNER,
    folder_name: str | None = "My Traces",
    folder_id: UUID | None = None,
    trace_label: str | None = "Sprint run",
    finalized_at: datetime | None = None,
    trace_group_id: UUID | None = None,
) -> UploadSession:
    """Build a `trace_group` `UploadSession` row for finalize tests."""
    return UploadSession(
        session_id=SESSION_ID,
        owner_id=owner.user_id,
        kind="trace_group",
        folder_name=folder_name,
        folder_id=folder_id,
        trace_label=trace_label,
        trace_group_id=trace_group_id,
        allow=[],
        expires_at=NOW + timedelta(hours=1),
        finalized_at=finalized_at,
        created_at=NOW,
        last_active_at=NOW,
    )


async def test_finalize_skips_secret_refusal_only_for_trace_group() -> None:
    """Credential-shaped bytes pass trace_group finalize and fail task finalize."""
    secret_bytes = b'{"token": "ghp_1234567890abcdef1234567890abcdef1234"}\n'
    task_toml = b'[task]\nname = "acme/demo"\n'

    task_files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="task.toml",
            digest=digest_bytes(task_toml),
            size=len(task_toml),
            executable=False,
            needed=True,
        ),
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=1,
            path="notes.txt",
            digest=digest_bytes(secret_bytes),
            size=len(secret_bytes),
            executable=False,
            needed=True,
        ),
    ]
    task_storage = _MemoryStorage(
        {
            upload_sessions.staged_name(SESSION_ID, 0): task_toml,
            upload_sessions.staged_name(SESSION_ID, 1): secret_bytes,
        }
    )
    task_session = AsyncMock(spec=AsyncSession)
    task_session.scalar.return_value = _task_session_row(OWNER)
    task_session.scalars.return_value = task_files

    with pytest.raises(SecretsRefused):
        await finalize(
            task_session,
            cast(ObjectStorage, task_storage),
            OWNER,
            SESSION_ID,
            key_prefix="ge-sk-",
        )

    trace_files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="lead-session.jsonl",
            digest=digest_bytes(secret_bytes),
            size=len(secret_bytes),
            executable=False,
            needed=True,
        ),
    ]
    trace_storage = _MemoryStorage(
        {upload_sessions.staged_name(SESSION_ID, 0): secret_bytes}
    )
    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id=OWNER.user_id, name="My Traces", created_at=NOW
    )
    trace_row = _trace_session_row(owner=OWNER, folder_name="My Traces")
    trace_session = AsyncMock(spec=AsyncSession)
    trace_session.scalar.side_effect = [trace_row, folder, trace_row]
    trace_session.scalars.return_value = trace_files

    def assign_defaults(obj: object) -> None:
        """Populate server defaults normally assigned on DB flush."""
        if isinstance(obj, TraceGroup):
            if obj.group_id is None:
                obj.group_id = GROUP_ID
            if obj.uploaded_at is None:
                obj.uploaded_at = NOW

    trace_session.add.side_effect = assign_defaults
    result = await finalize(
        trace_session,
        cast(ObjectStorage, trace_storage),
        OWNER,
        SESSION_ID,
        key_prefix="ge-sk-",
    )
    assert isinstance(result, upload_sessions.TraceUploadResult)
    assert result.created is True
    assert result.group.folder_id == FOLDER_ID
    assert result.group.status == TraceGroupStatus.UPLOADED
    assert result.group.source == TraceSource.CLAUDE_CODE
    assert result.group.lane_count == 1
    assert result.group.byte_count == len(secret_bytes)
    assert result.group.upload_manifest_digest in trace_storage.published
    manifest_bytes = trace_storage.published[result.group.upload_manifest_digest]
    decoded = decode_layer_manifest(manifest_bytes)
    assert len(decoded) == 1
    assert decoded[0].path == "lead-session.jsonl"
    assert decoded[0].digest == digest_bytes(secret_bytes)
    assert decoded[0].size == len(secret_bytes)
    assert decoded[0].mode == REGULAR_MODE
    assert trace_storage.dropped == [upload_sessions.staged_name(SESSION_ID, 0)]


async def test_finalize_repeat_returns_200_trace_group_without_digests() -> None:
    """Repeating finalize on a trace_group returns 200 and omits CAS digests."""
    existing_group = TraceGroup(
        group_id=GROUP_ID,
        folder_id=FOLDER_ID,
        label="Sprint run",
        source=TraceSource.CLAUDE_CODE,
        status=TraceGroupStatus.UPLOADED,
        failure=None,
        upload_manifest_digest="sha256:" + "d" * 64,
        uploaded_at=NOW,
        byte_count=42,
        lane_count=1,
    )
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _trace_session_row(
        owner=OWNER, finalized_at=NOW, trace_group_id=GROUP_ID
    )
    session.get.return_value = existing_group
    # Start at the route's declared 201 so the test proves the router sets 200.
    response = Response(status_code=201)
    services = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-"))
    )

    body = await uploads_router.finalize_upload(
        session_id=SESSION_ID,
        principal=OWNER,
        session=session,
        storage=cast(ObjectStorage, _MemoryStorage()),
        services=services,  # type: ignore[arg-type]
        response=response,
        _slot=None,
    )
    assert response.status_code == 200
    assert isinstance(body, TraceGroupRead)
    assert body.group_id == GROUP_ID
    assert "upload_manifest_digest" not in body.model_dump()


async def test_finalize_codex_group_checks_parent_thread_id_and_cleanup() -> None:
    """Codex finalize validates `parent_thread_id` links and cleans up orphans."""
    lead_bytes = b'{"type":"session_meta","payload":{"id":"t-lead"}}\n'
    lane_bytes = (
        b'{"type":"session_meta","payload":'
        b'{"id":"t-lane","parent_thread_id":"t-lead"}}\n'
    )
    orphan_bytes = (
        b'{"type":"session_meta","payload":'
        b'{"id":"t-lane","parent_thread_id":"t-other"}}\n'
    )
    lead_path = "sessions/2026/12/04/rollout-lead.jsonl"
    lane_path = "sessions/2026/12/04/rollout-lane.jsonl"

    valid_files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path=lead_path,
            digest=digest_bytes(lead_bytes),
            size=len(lead_bytes),
            executable=False,
            needed=True,
        ),
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=1,
            path=lane_path,
            digest=digest_bytes(lane_bytes),
            size=len(lane_bytes),
            executable=False,
            needed=True,
        ),
    ]
    storage = _MemoryStorage(
        {
            upload_sessions.staged_name(SESSION_ID, 0): lead_bytes,
            upload_sessions.staged_name(SESSION_ID, 1): lane_bytes,
        }
    )
    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id=OWNER.user_id, name="Codex", created_at=NOW
    )
    codex_row = _trace_session_row(owner=OWNER, folder_name="Codex", trace_label=None)
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [codex_row, folder, codex_row]
    session.scalars.return_value = valid_files
    result = await finalize(
        session, cast(ObjectStorage, storage), OWNER, SESSION_ID, key_prefix="ge-sk-"
    )
    assert isinstance(result, upload_sessions.TraceUploadResult)
    assert result.group.source == TraceSource.CODEX
    assert result.group.lane_count == 2
    assert result.group.label == "rollout-lead"

    locked_stmts = [
        call.args[0]
        for call in session.scalar.await_args_list
        if "FOR UPDATE" in _sql(call.args[0])
    ]
    assert len(locked_stmts) == 2
    assert "FROM trace_folders" in _sql(locked_stmts[0])
    assert "FROM upload_sessions" in _sql(locked_stmts[1])
    assert locked_stmts[1].get_execution_options().get("populate_existing") is True

    orphan_files = [
        valid_files[0],
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=1,
            path=lane_path,
            digest=digest_bytes(orphan_bytes),
            size=len(orphan_bytes),
            executable=False,
            needed=True,
        ),
    ]
    orphan_storage = _MemoryStorage(
        {
            upload_sessions.staged_name(SESSION_ID, 0): lead_bytes,
            upload_sessions.staged_name(SESSION_ID, 1): orphan_bytes,
        }
    )
    orphan_row = _trace_session_row(owner=OWNER, folder_name="Codex")
    orphan_session = AsyncMock(spec=AsyncSession)
    orphan_session.scalar.side_effect = [orphan_row, None]
    orphan_session.scalars.return_value = orphan_files
    with pytest.raises(UploadRefused, match="parent_thread_id"):
        await finalize(
            orphan_session,
            cast(ObjectStorage, orphan_storage),
            OWNER,
            SESSION_ID,
            key_prefix="ge-sk-",
        )
    assert orphan_storage.cleared == [f"{SESSION_ID.hex}-"]
    assert orphan_storage.published == {}


async def test_finalize_refuses_missing_or_unowned_folder_id_and_cleans_up() -> None:
    """Finalize refuses a deleted or unowned folder_id (404) and clears staging."""
    lead_bytes = b'{"type":"user"}\n'
    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="lead.jsonl",
            digest=digest_bytes(lead_bytes),
            size=len(lead_bytes),
            executable=False,
            needed=True,
        )
    ]
    storage = _MemoryStorage({upload_sessions.staged_name(SESSION_ID, 0): lead_bytes})
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [
        _trace_session_row(owner=SHAREE, folder_name=None, folder_id=FOLDER_ID),
        None,
        None,
    ]
    session.scalars.return_value = files
    services = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-"))
    )
    with pytest.raises(HTTPException) as exc:
        await uploads_router.finalize_upload(
            SESSION_ID,
            SHAREE,
            session,
            cast(ObjectStorage, storage),
            services,
            Response(),
            None,
        )
    assert exc.value.status_code == 404
    assert exc.value.detail == "Trace folder not found"
    assert storage.cleared == [f"{SESSION_ID.hex}-"]


@pytest.mark.parametrize(
    "error_kind",
    ["corrupt", "missing", "staged_replaced", "oversized", "multibyte_oversized"],
)
async def test_finalize_codex_maps_storage_and_line_errors_to_refusal(
    error_kind: str,
) -> None:
    """Codex errors map to UploadRefused and register published CAS roots."""
    if error_kind == "oversized":
        lead_bytes = b"a" * (MAX_CODEX_META_LINE_BYTES + 16)
    elif error_kind == "multibyte_oversized":
        lead_bytes = ("🚀" * (MAX_CODEX_META_LINE_BYTES // 4 + 4)).encode("utf-8")
    else:
        lead_bytes = b'{"type":"session_meta","payload":{"id":"t-lead"}}\n'
    lane_bytes = (
        b'{"type":"session_meta","payload":'
        b'{"id":"t-lane","parent_thread_id":"t-lead"}}\n'
    )
    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="sessions/2026/12/04/rollout-lead.jsonl",
            digest=digest_bytes(lead_bytes),
            size=len(lead_bytes),
            executable=False,
            needed=True,
        ),
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=1,
            path="sessions/2026/12/04/rollout-lane.jsonl",
            digest=digest_bytes(lane_bytes),
            size=len(lane_bytes),
            executable=False,
            needed=True,
        ),
    ]
    storage = _MemoryStorage(
        {
            upload_sessions.staged_name(SESSION_ID, 0): lead_bytes,
            upload_sessions.staged_name(SESSION_ID, 1): lane_bytes,
        }
    )
    if error_kind == "corrupt":
        storage.open_reader = MagicMock(side_effect=CorruptObject("digest mismatch"))  # type: ignore[method-assign]
    elif error_kind == "missing":
        storage.open_reader = MagicMock(side_effect=FileNotFoundError("gone"))  # type: ignore[method-assign]
    elif error_kind == "staged_replaced":
        storage.open_staged = MagicMock(  # type: ignore[method-assign]
            return_value=SimpleNamespace(stream=_FailingReadStream(), version="v1")
        )

    row = _trace_session_row(owner=OWNER, folder_name="Codex")
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [row, None]
    session.scalars.return_value = files

    remembered: list[set[str]] = []

    async def capture_deleted(_db: AsyncSession, digests: set[str]) -> None:
        """Capture CAS roots passed to `remember_deleted_cas_roots`."""
        remembered.append(set(digests))

    with (
        patch.object(
            upload_sessions, "remember_deleted_cas_roots", side_effect=capture_deleted
        ),
        pytest.raises(UploadRefused),
    ):
        await finalize(
            session,
            cast(ObjectStorage, storage),
            OWNER,
            SESSION_ID,
            key_prefix="ge-sk-",
        )
    assert storage.cleared == [f"{SESSION_ID.hex}-"]
    if error_kind in ("corrupt", "missing"):
        assert remembered == [{file.digest for file in files}]
    else:
        assert remembered == []
        assert storage.published == {}


async def test_read_and_publish_files_closes_opened_streams_on_failure() -> None:
    """When one opener or check fails in a batch, every sibling stream is closed."""
    first_bytes = b'{"type":"user"}\n'
    second_bytes = b'{"type":"assistant"}\n'
    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="lead.jsonl",
            digest=digest_bytes(first_bytes),
            size=len(first_bytes),
            executable=False,
            needed=True,
        ),
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=1,
            path="lead/subagents/a.jsonl",
            digest=digest_bytes(second_bytes),
            size=len(second_bytes),
            executable=False,
            needed=True,
        ),
    ]
    opened_streams: list[io.BytesIO] = []
    storage = _MemoryStorage({upload_sessions.staged_name(SESSION_ID, 0): first_bytes})
    real_fetch = upload_sessions._fetch

    def tracking_fetch(
        store: ObjectStorage, file: UploadSessionFile, name: str
    ) -> upload_sessions._Source:
        """Record every opened stream returned by `_fetch`."""
        src = real_fetch(store, file, name)
        opened_streams.append(cast(io.BytesIO, src.stream))
        return src

    with (
        patch.object(upload_sessions, "_fetch", side_effect=tracking_fetch),
        pytest.raises(UploadRefused),
    ):
        await upload_sessions._read_and_publish_files(
            cast(ObjectStorage, storage),
            _trace_session_row(owner=OWNER),
            files,
            lambda _path, _size: upload_sessions._NoOpScan(),
        )
    assert len(opened_streams) == 1
    assert opened_streams[0].closed is True


async def test_finalize_antigravity_persists_lead_path_across_sorted_manifest() -> None:
    """Multi-file Antigravity finalize stores uploader lead even when sorted second."""
    lead_path = "brain/lead-0001/.system_generated/logs/transcript_full.jsonl"
    lane_path = "brain/lane-0002/.system_generated/logs/transcript_full.jsonl"
    lead_bytes = b'{"role":"user","text":"lead"}\n'
    lane_bytes = b'{"role":"user","text":"lane"}\n'
    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path=lead_path,
            digest=digest_bytes(lead_bytes),
            size=len(lead_bytes),
            executable=False,
            needed=True,
        ),
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=1,
            path=lane_path,
            digest=digest_bytes(lane_bytes),
            size=len(lane_bytes),
            executable=False,
            needed=True,
        ),
    ]
    storage = _MemoryStorage(
        {
            upload_sessions.staged_name(SESSION_ID, 0): lead_bytes,
            upload_sessions.staged_name(SESSION_ID, 1): lane_bytes,
        }
    )
    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id=OWNER.user_id, name="Agy", created_at=NOW
    )
    row = _trace_session_row(owner=OWNER, folder_name="Agy", trace_label="Custom label")
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [row, folder, row]
    session.scalars.return_value = files

    result = await finalize(
        session, cast(ObjectStorage, storage), OWNER, SESSION_ID, key_prefix="ge-sk-"
    )
    assert isinstance(result, upload_sessions.TraceUploadResult)
    assert result.group.source == TraceSource.ANTIGRAVITY
    assert result.group.lead_path == lead_path
    assert "lead_path" not in TraceGroupRead.model_fields


async def test_finalize_tracks_earlier_batch_digests_on_later_failure() -> None:
    """When batch 2 fails after batch 1 publishes, batch-1 digests are remembered."""
    payloads = [f'{{"idx":{i}}}\n'.encode() for i in range(9)]
    paths = ["lead.jsonl"] + [f"lead/subagents/agent-{i}.jsonl" for i in range(1, 9)]
    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=i,
            path=path,
            digest=digest_bytes(data),
            size=len(data),
            executable=False,
            needed=True,
        )
        for i, (path, data) in enumerate(zip(paths, payloads, strict=True))
    ]
    storage = _MemoryStorage(
        {upload_sessions.staged_name(SESSION_ID, i): payloads[i] for i in range(8)}
    )
    row = _trace_session_row(owner=OWNER, folder_name="Partial")
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [row, None]
    session.scalars.return_value = files

    remembered: list[set[str]] = []

    async def capture_deleted(_db: AsyncSession, digests: set[str]) -> None:
        """Capture CAS roots handed to `remember_deleted_cas_roots`."""
        remembered.append(set(digests))

    with (
        patch.object(
            upload_sessions, "remember_deleted_cas_roots", side_effect=capture_deleted
        ),
        pytest.raises(UploadRefused),
    ):
        await finalize(
            session,
            cast(ObjectStorage, storage),
            OWNER,
            SESSION_ID,
            key_prefix="ge-sk-",
        )
    assert len(storage.published) == 8
    assert remembered == [set(storage.published.keys())]
    assert storage.cleared == [f"{SESSION_ID.hex}-"]


async def test_finalize_trace_group_runs_storage_io_before_locking_folder() -> None:
    """Trace storage I/O finishes before acquiring `trace_folders FOR UPDATE`."""
    lead = b'{"type":"user","message":{"role":"user","content":"hi"}}\n'
    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="lead.jsonl",
            digest=digest_bytes(lead),
            size=len(lead),
            executable=False,
            needed=True,
        )
    ]
    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id=OWNER.user_id, name="Unlocked IO", created_at=NOW
    )
    row = _trace_session_row(owner=OWNER, folder_name=None, folder_id=FOLDER_ID)
    events: list[str] = []

    class _TrackingStorage(_MemoryStorage):
        """Record storage publication order relative to database row locks."""

        async def publish_staged(
            self, name: str, *, version: str, digest: str, size: int, md5: str
        ) -> None:
            """Record staged publish before delegating to `_MemoryStorage`."""
            events.append("storage:publish")
            await super().publish_staged(
                name, version=version, digest=digest, size=size, md5=md5
            )

        async def put_bytes(
            self, data: bytes, *, content_type: str = ""
        ) -> StoredObject:
            """Record manifest put before delegating to `_MemoryStorage`."""
            events.append("storage:manifest")
            return await super().put_bytes(data, content_type=content_type)

    storage = _TrackingStorage({upload_sessions.staged_name(SESSION_ID, 0): lead})
    responses = iter([row, FOLDER_ID, folder, row])

    async def tracked_scalar(stmt: sa.ClauseElement) -> object:
        """Record `FOR UPDATE` locks and return scripted scalar results."""
        sql = _sql(stmt)
        if "FOR UPDATE" in sql:
            if "FROM trace_folders" in sql:
                events.append("lock:trace_folders")
            elif "FROM upload_sessions" in sql:
                events.append("lock:upload_sessions")
        return next(responses)

    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = tracked_scalar
    session.scalars.return_value = files

    result = await finalize(
        session, cast(ObjectStorage, storage), OWNER, SESSION_ID, key_prefix="ge-sk-"
    )
    assert isinstance(result, upload_sessions.TraceUploadResult)
    assert events == [
        "storage:publish",
        "storage:manifest",
        "lock:trace_folders",
        "lock:upload_sessions",
    ]

    # If the folder is deleted during storage I/O, Phase 2 raises 404 and remembers
    # both the published file digest and the manifest digest for CAS reclamation.
    deleted_row = _trace_session_row(owner=OWNER, folder_name=None, folder_id=FOLDER_ID)
    deleted_storage = _MemoryStorage({upload_sessions.staged_name(SESSION_ID, 0): lead})
    deleted_session = AsyncMock(spec=AsyncSession)
    deleted_session.scalar.side_effect = [deleted_row, FOLDER_ID, None, None]
    deleted_session.scalars.return_value = files
    remembered: list[set[str]] = []

    async def capture_deleted(_db: AsyncSession, digests: set[str]) -> None:
        """Capture CAS roots handed to `remember_deleted_cas_roots`."""
        remembered.append(set(digests))

    with (
        patch.object(
            upload_sessions, "remember_deleted_cas_roots", side_effect=capture_deleted
        ),
        pytest.raises(upload_sessions.trace_service.TraceNotFound),
    ):
        await finalize(
            deleted_session,
            cast(ObjectStorage, deleted_storage),
            OWNER,
            SESSION_ID,
            key_prefix="ge-sk-",
        )
    assert len(deleted_storage.published) == 2
    assert remembered == [set(deleted_storage.published.keys())]
    assert deleted_storage.cleared == [f"{SESSION_ID.hex}-"]


def test_iter_bounded_utf8_lines_enforces_exact_max_byte_limit() -> None:
    """`_iter_bounded_utf8_lines` accepts an exact MAX line and rejects MAX+1 bytes."""
    requested_limits: list[int] = []

    class _BoundedReader(io.BytesIO):
        """Record `readline` byte limits requested by `_iter_bounded_utf8_lines`."""

        def readline(self, size: int | None = -1) -> bytes:
            """Record *size* before delegating to `io.BytesIO.readline`."""
            requested_limits.append(-1 if size is None else size)
            return super().readline(size)

    exact_line = b"a" * (MAX_CODEX_META_LINE_BYTES - 1) + b"\n"
    assert len(exact_line) == MAX_CODEX_META_LINE_BYTES
    lines = list(upload_sessions._iter_bounded_utf8_lines(_BoundedReader(exact_line)))
    assert lines == [exact_line.decode("utf-8")]
    assert requested_limits
    assert all(0 < size <= MAX_CODEX_META_LINE_BYTES + 1 for size in requested_limits)

    over_ascii = b"a" * (MAX_CODEX_META_LINE_BYTES + 1)
    with pytest.raises(TraceLayoutError, match="limit"):
        list(upload_sessions._iter_bounded_utf8_lines(io.BytesIO(over_ascii)))

    over_multibyte = ("🚀" * (MAX_CODEX_META_LINE_BYTES // 4 + 1)).encode("utf-8")
    assert len(over_multibyte) > MAX_CODEX_META_LINE_BYTES
    with pytest.raises(TraceLayoutError, match="limit"):
        list(upload_sessions._iter_bounded_utf8_lines(io.BytesIO(over_multibyte)))


async def test_finalize_trace_group_notifies_live_folder_before_commit() -> None:
    """`trace_group` finalize queues `notify_trace_folder` before committing."""
    lead = b'{"type":"user","message":{"role":"user","content":"live"}}\n'
    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="lead.jsonl",
            digest=digest_bytes(lead),
            size=len(lead),
            executable=False,
            needed=True,
        )
    ]
    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id=OWNER.user_id, name="Live", created_at=NOW
    )
    row = _trace_session_row(owner=OWNER, folder_name="Live")
    storage = _MemoryStorage({upload_sessions.staged_name(SESSION_ID, 0): lead})
    order: list[str] = []
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [row, folder, row]
    session.scalars.return_value = files

    async def record_execute(stmt: sa.ClauseElement) -> object:
        """Record `pg_notify` statements executed before commit."""
        sql = _sql(stmt)
        if "pg_notify" in sql and f"trace_folder:{FOLDER_ID}" in sql:
            order.append("notify")
        return MagicMock()

    async def record_commit() -> None:
        """Record session commit order relative to `pg_notify`."""
        order.append("commit")

    session.execute.side_effect = record_execute
    session.commit.side_effect = record_commit

    await finalize(
        session, cast(ObjectStorage, storage), OWNER, SESSION_ID, key_prefix="ge-sk-"
    )
    assert order[-2:] == ["notify", "commit"]


async def test_finalize_codex_prescan_caps_staged_reads_to_declared_size() -> None:
    """Staged Codex pre-scan stops once bytes read exceed the declared `file.size`."""
    lead_bytes = b'{"type":"session_meta","payload":{"id":"t-lead"}}\n'
    declared_lane = b'{"type":"event"}\n'
    oversized_staged = b'{"type":"event"}\n' * 500
    assert len(oversized_staged) > len(declared_lane) * 10
    bytes_read = 0

    class _CountingStream(io.BytesIO):
        """Count every byte read from the oversized staged rollout."""

        def readline(self, size: int | None = -1) -> bytes:
            """Accumulate bytes returned by `readline`."""
            nonlocal bytes_read
            chunk = super().readline(size)
            bytes_read += len(chunk)
            return chunk

    class _CountingStorage(_MemoryStorage):
        """Return `_CountingStream` for the oversized staged lane rollout."""

        def open_staged(self, name: str) -> _OpenedStaged:
            """Return a counting stream for ordinal 1."""
            if name == upload_sessions.staged_name(SESSION_ID, 1):
                opened = _OpenedStaged(b"")
                opened.stream = _CountingStream(oversized_staged)
                return opened
            return super().open_staged(name)

    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="sessions/2026/12/04/rollout-lead.jsonl",
            digest=digest_bytes(lead_bytes),
            size=len(lead_bytes),
            executable=False,
            needed=True,
        ),
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=1,
            path="sessions/2026/12/04/rollout-lane.jsonl",
            digest=digest_bytes(declared_lane),
            size=len(declared_lane),
            executable=False,
            needed=True,
        ),
    ]
    storage = _CountingStorage(
        {
            upload_sessions.staged_name(SESSION_ID, 0): lead_bytes,
            upload_sessions.staged_name(SESSION_ID, 1): oversized_staged,
        }
    )
    row = _trace_session_row(owner=OWNER, folder_name="Codex")
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [row, None]
    session.scalars.return_value = files

    with pytest.raises(UploadRefused, match="size"):
        await finalize(
            session,
            cast(ObjectStorage, storage),
            OWNER,
            SESSION_ID,
            key_prefix="ge-sk-",
        )
    assert bytes_read <= len(declared_lane) + 1
    assert storage.published == {}
    assert storage.cleared == [f"{SESSION_ID.hex}-"]


async def test_finalize_trace_group_refreshes_last_active_at_before_storage_io() -> (
    None
):
    """Trace finalize commits a `last_active_at` touch before unlocked storage I/O."""
    lead = b'{"type":"user","message":{"role":"user","content":"touch"}}\n'
    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="lead.jsonl",
            digest=digest_bytes(lead),
            size=len(lead),
            executable=False,
            needed=True,
        )
    ]
    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id=OWNER.user_id, name="Touch", created_at=NOW
    )
    row = _trace_session_row(owner=OWNER, folder_name="Touch")
    events: list[str] = []

    class _TouchTrackingStorage(_MemoryStorage):
        """Record when storage publish begins relative to the activity touch."""

        async def publish_staged(
            self, name: str, *, version: str, digest: str, size: int, md5: str
        ) -> None:
            """Record storage publish start before delegating."""
            events.append("storage:publish")
            await super().publish_staged(
                name, version=version, digest=digest, size=size, md5=md5
            )

    storage = _TouchTrackingStorage({upload_sessions.staged_name(SESSION_ID, 0): lead})
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [row, folder, row]
    session.scalars.return_value = files

    async def record_execute(stmt: sa.ClauseElement) -> object:
        """Record `UPDATE upload_sessions` touching `last_active_at`."""
        sql = _sql(stmt)
        if "UPDATE upload_sessions" in sql and "last_active_at" in sql:
            events.append("touch:last_active_at")
        return MagicMock()

    async def record_commit() -> None:
        """Record commits relative to the activity touch and storage I/O."""
        events.append("commit")

    session.execute.side_effect = record_execute
    session.commit.side_effect = record_commit

    await finalize(
        session, cast(ObjectStorage, storage), OWNER, SESSION_ID, key_prefix="ge-sk-"
    )
    assert events == ["touch:last_active_at", "commit", "storage:publish", "commit"]


async def test_finalize_trace_group_retry_returns_200_after_drop() -> None:
    """A retry whose staged file was dropped by a winner returns the finalized group."""
    lead = b'{"type":"user","message":{"role":"user","content":"race"}}\n'
    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="lead.jsonl",
            digest=digest_bytes(lead),
            size=len(lead),
            executable=False,
            needed=True,
        )
    ]
    existing_group = TraceGroup(
        group_id=GROUP_ID,
        folder_id=FOLDER_ID,
        label="Sprint run",
        source=TraceSource.CLAUDE_CODE,
        status=TraceGroupStatus.UPLOADED,
        failure=None,
        upload_manifest_digest="sha256:" + "e" * 64,
        uploaded_at=NOW,
        byte_count=len(lead),
        lane_count=1,
    )
    open_row = _trace_session_row(owner=OWNER, folder_name="Race")
    finalized_row = _trace_session_row(
        owner=OWNER, folder_name="Race", finalized_at=NOW, trace_group_id=GROUP_ID
    )
    # Staged storage is already empty because the winning finalize dropped it.
    storage = _MemoryStorage({})
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [open_row, finalized_row]
    session.scalars.return_value = files
    session.get.return_value = existing_group
    remembered: list[set[str]] = []

    async def capture_deleted(_db: AsyncSession, digests: set[str]) -> None:
        """Fail if a winning retry triggers CAS cleanup."""
        remembered.append(set(digests))

    with patch.object(
        upload_sessions, "remember_deleted_cas_roots", side_effect=capture_deleted
    ):
        result = await finalize(
            session,
            cast(ObjectStorage, storage),
            OWNER,
            SESSION_ID,
            key_prefix="ge-sk-",
        )
    assert isinstance(result, upload_sessions.TraceUploadResult)
    assert result.created is False
    assert result.group is existing_group
    assert remembered == []
    assert storage.cleared == []


@pytest.mark.parametrize("mismatch", ["size", "digest"])
async def test_finalize_trace_group_refuses_size_or_digest_mismatch(
    mismatch: str,
) -> None:
    """Staged trace bytes that mismatch declared size or digest are refused."""
    declared = b'{"type":"user","message":{"role":"user","content":"good"}}\n'
    if mismatch == "size":
        staged_bytes = declared + b"extra"
    else:
        staged_bytes = b'{"type":"user","message":{"role":"user","content":"evil"}}\n'
        assert len(staged_bytes) == len(declared)
    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="lead.jsonl",
            digest=digest_bytes(declared),
            size=len(declared),
            executable=False,
            needed=True,
        )
    ]
    storage = _MemoryStorage({upload_sessions.staged_name(SESSION_ID, 0): staged_bytes})
    row = _trace_session_row(owner=OWNER, folder_name="Tampered")
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [row, None]
    session.scalars.return_value = files

    with pytest.raises(UploadRefused):
        await finalize(
            session,
            cast(ObjectStorage, storage),
            OWNER,
            SESSION_ID,
            key_prefix="ge-sk-",
        )
    session.add.assert_not_called()
    assert storage.published == {}
    assert storage.cleared == [f"{SESSION_ID.hex}-"]


async def test_finalize_trace_group_refreshes_activity_during_single_slow_file() -> (
    None
):
    """Activity keepalive refreshes `last_active_at` during one long storage op."""
    lead = b'{"type":"user","message":{"role":"user","content":"slow"}}\n'
    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="lead.jsonl",
            digest=digest_bytes(lead),
            size=len(lead),
            executable=False,
            needed=True,
        )
    ]
    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id=OWNER.user_id, name="Slow", created_at=NOW
    )
    row = _trace_session_row(owner=OWNER, folder_name="Slow")
    touches = 0

    class _SlowSingleFileStorage(_MemoryStorage):
        """Hold one single-file publish longer than the patched keepalive interval."""

        async def publish_staged(
            self, name: str, *, version: str, digest: str, size: int, md5: str
        ) -> None:
            """Sleep past two keepalive ticks inside one file publish."""
            await asyncio.sleep(0.06)
            await super().publish_staged(
                name, version=version, digest=digest, size=size, md5=md5
            )

    slow_storage = _SlowSingleFileStorage(
        {upload_sessions.staged_name(SESSION_ID, 0): lead}
    )
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [row, folder, row]
    session.scalars.return_value = files

    async def count_touches(stmt: sa.ClauseElement) -> object:
        """Count `UPDATE upload_sessions` activity touches."""
        nonlocal touches
        sql = _sql(stmt)
        if "UPDATE upload_sessions" in sql and "last_active_at" in sql:
            touches += 1
        return MagicMock()

    session.execute.side_effect = count_touches

    with patch.object(upload_sessions, "ACTIVITY_REFRESH", timedelta(milliseconds=15)):
        await finalize(
            session,
            cast(ObjectStorage, slow_storage),
            OWNER,
            SESSION_ID,
            key_prefix="ge-sk-",
        )
    assert touches >= 3


async def test_finalize_trace_group_recovers_winner_on_all_errors_with_expiry() -> None:
    """Winner recovery runs on `TraceNotFound`/not-found too and checks `expires_at`."""
    lead = b'{"type":"user","message":{"role":"user","content":"race"}}\n'
    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="lead.jsonl",
            digest=digest_bytes(lead),
            size=len(lead),
            executable=False,
            needed=True,
        )
    ]
    existing_group = TraceGroup(
        group_id=GROUP_ID,
        folder_id=FOLDER_ID,
        label="Sprint run",
        source=TraceSource.CLAUDE_CODE,
        status=TraceGroupStatus.UPLOADED,
        failure=None,
        upload_manifest_digest="sha256:" + "f" * 64,
        uploaded_at=NOW,
        byte_count=len(lead),
        lane_count=1,
    )
    open_row = _trace_session_row(owner=OWNER, folder_name=None, folder_id=FOLDER_ID)
    finalized_row = _trace_session_row(
        owner=OWNER,
        folder_name=None,
        folder_id=FOLDER_ID,
        finalized_at=NOW,
        trace_group_id=GROUP_ID,
    )
    storage = _MemoryStorage({upload_sessions.staged_name(SESSION_ID, 0): lead})
    # Phase 1 sees open_row + FOLDER_ID; Phase 2 sees None (TraceNotFound);
    # recovery query returns finalized_row.
    recovery_sql: list[str] = []
    responses = iter([open_row, FOLDER_ID, None, finalized_row])

    async def tracked_scalar(stmt: sa.ClauseElement) -> object:
        """Capture SQL statements and return scripted scalar results."""
        sql = _sql(stmt)
        if "finalized_at IS NOT NULL" in sql:
            recovery_sql.append(sql)
        return next(responses)

    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = tracked_scalar
    session.scalars.return_value = files
    session.get.return_value = existing_group
    remembered: list[set[str]] = []

    async def capture_deleted(_db: AsyncSession, digests: set[str]) -> None:
        """Record any CAS root retirement attempts."""
        remembered.append(set(digests))

    with patch.object(
        upload_sessions, "remember_deleted_cas_roots", side_effect=capture_deleted
    ):
        result = await finalize(
            session,
            cast(ObjectStorage, storage),
            OWNER,
            SESSION_ID,
            key_prefix="ge-sk-",
        )
    assert isinstance(result, upload_sessions.TraceUploadResult)
    assert result.created is False
    assert result.group is existing_group
    assert remembered == []
    assert storage.cleared == []
    assert len(recovery_sql) == 1
    assert "expires_at >" in recovery_sql[0]


async def test_finalize_trace_group_cleans_up_when_session_disappears_mid_io() -> None:
    """If the upload session is cancelled mid-I/O, published CAS roots are retired."""
    lead = b'{"type":"user","message":{"role":"user","content":"cancelled"}}\n'
    files = [
        UploadSessionFile(
            session_id=SESSION_ID,
            ordinal=0,
            path="lead.jsonl",
            digest=digest_bytes(lead),
            size=len(lead),
            executable=False,
            needed=True,
        )
    ]
    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id=OWNER.user_id, name="Cancelled", created_at=NOW
    )
    open_row = _trace_session_row(owner=OWNER, folder_name="Cancelled")
    storage = _MemoryStorage({upload_sessions.staged_name(SESSION_ID, 0): lead})
    # Phase 1 sees open_row; Phase 2 locks folder, then _owned_session returns None
    # (session cancelled mid-I/O), and winner recovery returns None.
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [open_row, folder, None, None]
    session.scalars.return_value = files
    remembered: list[set[str]] = []

    async def capture_deleted(_db: AsyncSession, digests: set[str]) -> None:
        """Capture CAS roots handed to `remember_deleted_cas_roots`."""
        remembered.append(set(digests))

    with (
        patch.object(
            upload_sessions, "remember_deleted_cas_roots", side_effect=capture_deleted
        ),
        pytest.raises(upload_sessions.UploadSessionNotFound),
    ):
        await finalize(
            session,
            cast(ObjectStorage, storage),
            OWNER,
            SESSION_ID,
            key_prefix="ge-sk-",
        )
    assert len(storage.published) == 2
    assert remembered == [set(storage.published.keys())]
    assert storage.cleared == [f"{SESSION_ID.hex}-"]
