"""Unit tests for `trace_group` upload sessions, owner checks, D4 policy, and wakes."""

from __future__ import annotations

import asyncio
import importlib.util
import io
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import BinaryIO, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException, Response
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.schema import CreateTable

from ge_api.db.session import dispatch_wakes
from ge_api.db.tables import (
    TraceFolder,
    TraceGroup,
    TraceGroupStatus,
    TraceSource,
    UploadSession,
    UploadSessionFile,
)
from ge_api.deps import require_roles
from ge_api.routers import uploads as uploads_router
from ge_api.routers.traces import TraceGroupRead
from ge_api.schemas import UploadFileRef, UploadSessionCreate
from ge_api.services import upload_sessions
from ge_api.services.bundle_stream import staged_upload
from ge_api.services.upload_secrets import SecretsRefused
from ge_api.services.upload_sessions import (
    UploadForbidden,
    UploadRefused,
    close_session,
    finalize,
    needed_file,
    open_session,
    upload_targets,
)
from ge_core.layer_manifest import digest_bytes
from ge_core.ports.identity import Principal, Role, principal_has_any_role
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.storage_stream import CorruptObject
from ge_core.trace_layout import MAX_CODEX_META_LINE_BYTES

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
SHAREE = Principal(user_id="sharee", role=Role.CONTRIBUTOR)
LAB_USER = Principal(user_id="lab-user", role=Role.LAB)
ADMIN_USER = Principal(user_id="admin-user", role=Role.ADMIN)
DEV_USER = Principal(user_id="dev-user", role=Role.DEV)
FOLDER_ID = UUID(int=10)
GROUP_ID = UUID(int=20)
SESSION_ID = UUID(int=30)
NOW = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261204_trace_upload_sessions.py"
)


class _OpenedStaged:
    """In-memory staged object handle matching `storage.open_staged()`."""

    def __init__(self, data: bytes, version: str = "v1") -> None:
        """Store staged bytes and version tag."""
        self.stream = io.BytesIO(data)
        self.version = version


class _MemoryStorage:
    """Minimal in-memory `ObjectStorage` double for upload session unit tests."""

    def __init__(self, staged: dict[str, bytes] | None = None) -> None:
        """Initialize staged and published object maps."""
        self.staged: dict[str, bytes] = dict(staged or {})
        self.published: dict[str, bytes] = {}
        self.dropped: list[str] = []
        self.cleared: list[str] = []
        self.sign_urls = False

    def open_staged(self, name: str) -> _OpenedStaged:
        """Open a staged file by name or raise `FileNotFoundError`."""
        if name not in self.staged:
            raise FileNotFoundError(name)
        return _OpenedStaged(self.staged[name])

    async def put_staged(self, name: str, reader: BinaryIO, *, size: int) -> None:
        """Read *size* bytes from *reader* on a thread into the staged map."""
        data = await asyncio.to_thread(reader.read)
        if len(data) != size:
            raise CorruptObject(f"expected {size} bytes, got {len(data)}")
        self.staged[name] = data

    async def upload_url(self, name: str, *, size: int) -> str | None:
        """Return a signed URL only when `sign_urls` is enabled."""
        del size
        return f"https://storage.example/{name}" if self.sign_urls else None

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


def _file_ref(path: str, data: bytes) -> UploadFileRef:
    """Build an `UploadFileRef` matching *data*'s exact sha256 and byte length."""
    return UploadFileRef(path=path, digest=digest_bytes(data), size=len(data))


def _task_session_row(owner: Principal = LAB_USER) -> UploadSession:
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
    """Build a `trace_group` `UploadSession` row for unit tests."""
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


async def test_sharee_cannot_open_trace_upload_into_shared_folder() -> None:
    """A sharee holding a read grant gets 404 when opening an upload for that folder."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None
    storage = cast(ObjectStorage, _MemoryStorage())
    lead = b'{"type":"user","message":{"role":"user","content":"hi"}}\n'
    body = UploadSessionCreate(
        kind="trace_group",
        folder_id=FOLDER_ID,
        files=[_file_ref("lead-session.jsonl", lead)],
    )

    with pytest.raises(HTTPException) as refused:
        await uploads_router.create_upload(
            body=body,
            principal=SHAREE,
            session=session,
            storage=storage,
            _slot=None,
        )

    assert refused.value.status_code == 404
    session.add.assert_not_called()
    stmt = session.scalar.call_args.args[0]
    sql = _sql(stmt)
    assert f"trace_folders.folder_id = '{FOLDER_ID}'" in sql
    assert f"trace_folders.owner_id = '{SHAREE.user_id}'" in sql


@pytest.mark.parametrize("role", [Role.ADMIN, Role.DEV])
async def test_operators_get_404_on_trace_group_uploads(role: Role) -> None:
    """Admin and dev operators are refused 404 on every trace_group upload operation."""
    operator = Principal(user_id="op", role=role)
    session = AsyncMock(spec=AsyncSession)
    storage = cast(ObjectStorage, _MemoryStorage())
    lead = b'{"type":"user","message":{"role":"user","content":"hi"}}\n'
    body = UploadSessionCreate(
        kind="trace_group",
        folder="Private",
        files=[_file_ref("lead-session.jsonl", lead)],
    )

    with pytest.raises(HTTPException) as open_err:
        await uploads_router.create_upload(
            body=body, principal=operator, session=session, storage=storage, _slot=None
        )
    assert open_err.value.status_code == 404

    session.scalar.return_value = _trace_session_row(owner=operator)
    with pytest.raises(HTTPException) as target_err:
        await uploads_router.list_targets(
            session_id=SESSION_ID,
            principal=operator,
            session=session,
            storage=storage,
            _slot=None,
        )
    assert target_err.value.status_code == 404


async def test_lab_role_refused_403_on_every_task_upload_operation() -> None:
    """`Role.LAB` is refused 403 on every task-kind upload route after moving auth."""
    session = AsyncMock(spec=AsyncSession)
    storage = cast(ObjectStorage, _MemoryStorage())
    toml = b'[task]\nname = "demo"\n'
    body = UploadSessionCreate(files=[_file_ref("task.toml", toml)])

    with pytest.raises(HTTPException) as open_err:
        await uploads_router.create_upload(
            body=body, principal=LAB_USER, session=session, storage=storage, _slot=None
        )
    assert open_err.value.status_code == 403
    session.add.assert_not_called()

    session.scalar.return_value = _task_session_row(LAB_USER)
    with pytest.raises(UploadForbidden):
        await upload_targets(session, storage, LAB_USER, SESSION_ID, start=0)
    with pytest.raises(UploadForbidden):
        await needed_file(session, storage, LAB_USER, SESSION_ID, 0)
    with pytest.raises(UploadForbidden):
        await finalize(session, storage, LAB_USER, SESSION_ID, key_prefix="ge-sk-")
    with pytest.raises(UploadForbidden):
        await close_session(session, storage, LAB_USER, SESSION_ID)


async def test_finalize_skips_secret_refusal_only_for_trace_group() -> None:
    """Credential-shaped bytes pass trace_group finalize and fail task finalize."""
    secret_bytes = b'{"token": "ghp_1234567890abcdef1234567890abcdef1234"}\n'
    task_toml = b'[task]\nname = "acme/demo"\n'

    # 1. Task upload with the same secret-shaped bytes MUST raise SecretsRefused.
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

    # 2. Trace group upload with the exact same secret-shaped bytes succeeds (D4).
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
    response = Response()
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


def test_dispatch_wakes_registers_trace_group_status() -> None:
    """Step 5 conversion wakes through `dispatch_wakes()` on `TraceGroup.status`."""
    wakes = dispatch_wakes()
    assert TraceGroup in wakes
    assert wakes[TraceGroup] == frozenset({"status"})


def test_upload_session_create_validates_kind_and_folder_exclusivity() -> None:
    """`trace_group` requires folder XOR folder_id, rejects NULs, and forbids task."""
    ref = _file_ref("trajectory.json", b"{}")
    with pytest.raises(ValidationError):
        UploadSessionCreate(kind="trace_group", files=[ref])
    with pytest.raises(ValidationError):
        UploadSessionCreate(
            kind="trace_group", folder="A", folder_id=FOLDER_ID, files=[ref]
        )
    with pytest.raises(ValidationError):
        UploadSessionCreate(
            kind="trace_group", folder="A", task="acme/demo", files=[ref]
        )
    with pytest.raises(ValidationError):
        UploadSessionCreate(kind="task", folder="A", files=[ref])
    with pytest.raises(ValidationError, match="NUL"):
        UploadSessionCreate(kind="trace_group", folder="bad\x00name", files=[ref])
    with pytest.raises(ValidationError, match="NUL"):
        UploadSessionCreate(
            kind="trace_group", folder="Ok", label="bad\x00label", files=[ref]
        )


async def test_open_trace_session_for_lab_user_marks_all_files_needed() -> None:
    """`Role.LAB` can open a `trace_group` session and skips no files via task dedup."""
    lead = b'{"type":"user","message":{"role":"user","content":"hi"}}\n'
    lane = b'{"type":"assistant","message":{"role":"assistant","content":"ok"}}\n'
    body = UploadSessionCreate(
        kind="trace_group",
        folder="Lab traces",
        label="My group",
        files=[
            _file_ref("sess.jsonl", lead),
            _file_ref("sess/subagents/agent-1.jsonl", lane),
        ],
    )
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = 0
    session.scalars.return_value = []

    def assign_session_id(obj: object) -> None:
        """Assign a synthetic session id when adding the `UploadSession` row."""
        if isinstance(obj, UploadSession) and obj.session_id is None:
            obj.session_id = uuid4()

    session.add.side_effect = assign_session_id
    opened = await open_session(
        session, cast(ObjectStorage, _MemoryStorage()), LAB_USER, body
    )
    assert opened.file_count == 2
    assert opened.needed_count == 2
    assert opened.needed_bytes == len(lead) + len(lane)


def test_upload_session_ddl_and_migration_chain_on_sta_280() -> None:
    """UploadSession DDL and migration enforce kind/folder checks on `a4c8e2f6b9d1`."""
    ddl = str(
        CreateTable(UploadSession.__table__).compile(dialect=postgresql.dialect())
    )
    assert "kind IN ('task', 'trace_group')" in ddl
    assert "ck_upload_sessions_trace_fields_match_kind" in ddl
    assert "REFERENCES trace_folders (folder_id) ON DELETE SET NULL" in ddl
    assert "REFERENCES trace_groups (group_id) ON DELETE SET NULL" in ddl

    spec = importlib.util.spec_from_file_location(
        "migration_20261204_trace_upload_sessions", _MIGRATION_PATH
    )
    assert spec is not None and spec.loader is not None
    module: ModuleType = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.down_revision == "df449a680077"

    actions: list[tuple[str, tuple[object, ...]]] = []
    fake_op = MagicMock()
    fake_op.f.side_effect = lambda name: name
    fake_op.add_column.side_effect = lambda t, c: actions.append(
        ("add_column", (t, c.name))
    )
    fake_op.create_check_constraint.side_effect = lambda n, t, cond, **kw: (
        actions.append(("check", (n, t, cond, kw.get("postgresql_not_valid"))))
    )
    fake_op.create_foreign_key.side_effect = lambda n, s, r, lc, rc, **kw: (
        actions.append(
            (
                "fk",
                (
                    n,
                    s,
                    r,
                    tuple(lc),
                    tuple(rc),
                    kw.get("ondelete"),
                    kw.get("postgresql_not_valid"),
                ),
            )
        )
    )
    fake_op.execute.side_effect = lambda sql: actions.append(("execute", (str(sql),)))
    fake_op.drop_constraint.side_effect = lambda n, t, **_kw: actions.append(
        ("drop_constraint", (n, t))
    )
    fake_op.drop_column.side_effect = lambda t, c: actions.append(
        ("drop_column", (t, c))
    )
    with patch.object(module, "op", fake_op):
        module.upgrade()
        module.downgrade()
    added = [args for kind, args in actions if kind == "add_column"]
    assert added == [
        ("trace_groups", "lead_path"),
        ("upload_sessions", "kind"),
        ("upload_sessions", "folder_name"),
        ("upload_sessions", "folder_id"),
        ("upload_sessions", "trace_label"),
        ("upload_sessions", "trace_group_id"),
    ]
    checks = [(args[0], args[3]) for kind, args in actions if kind == "check"]
    assert checks == [
        ("ck_upload_sessions_kind_allowed", True),
        ("ck_upload_sessions_trace_fields_match_kind", True),
    ]
    fks = [args for kind, args in actions if kind == "fk"]
    assert fks == [
        (
            "fk_upload_sessions_folder_id",
            "upload_sessions",
            "trace_folders",
            ("folder_id",),
            ("folder_id",),
            "SET NULL",
            True,
        ),
        (
            "fk_upload_sessions_trace_group_id",
            "upload_sessions",
            "trace_groups",
            ("trace_group_id",),
            ("group_id",),
            "SET NULL",
            True,
        ),
    ]
    validated = [args[0] for kind, args in actions if kind == "execute"]
    prefix = "ALTER TABLE upload_sessions VALIDATE CONSTRAINT "
    assert validated == [
        f"{prefix}fk_upload_sessions_folder_id",
        f"{prefix}fk_upload_sessions_trace_group_id",
        f"{prefix}ck_upload_sessions_kind_allowed",
        f"{prefix}ck_upload_sessions_trace_fields_match_kind",
    ]
    dropped_constraints = [
        args[0] for kind, args in actions if kind == "drop_constraint"
    ]
    assert set(dropped_constraints) == {
        "ck_upload_sessions_kind_allowed",
        "ck_upload_sessions_trace_fields_match_kind",
        "fk_upload_sessions_folder_id",
        "fk_upload_sessions_trace_group_id",
    }


async def test_router_maps_role_and_trace_errors_for_all_upload_endpoints() -> None:
    """Router maps Role.LAB task uploads to 403 and operator traces to 404."""
    storage = cast(ObjectStorage, _MemoryStorage())
    services = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-"))
    )

    # Role.LAB gets HTTP 403 across all 5 endpoints on task uploads.
    task_body = UploadSessionCreate(
        task="acme/demo", files=[_file_ref("task.toml", b"[task]\n")]
    )
    with pytest.raises(HTTPException) as exc:
        await uploads_router.create_upload(
            task_body, LAB_USER, AsyncMock(spec=AsyncSession), storage, None
        )
    assert exc.value.status_code == 403

    for call_name in ("targets", "put", "finalize", "cancel"):
        session = AsyncMock(spec=AsyncSession)
        session.scalar.return_value = _task_session_row(LAB_USER)
        with pytest.raises(HTTPException) as exc:
            if call_name == "targets":
                await uploads_router.list_targets(
                    SESSION_ID, LAB_USER, session, storage, None
                )
            elif call_name == "put":
                await uploads_router.put_upload_file(
                    SESSION_ID, 0, MagicMock(), LAB_USER, session, storage, None
                )
            elif call_name == "finalize":
                await uploads_router.finalize_upload(
                    SESSION_ID, LAB_USER, session, storage, services, Response(), None
                )
            else:
                await uploads_router.cancel_upload(
                    SESSION_ID, LAB_USER, session, storage
                )
        assert exc.value.status_code == 403

    # Operators (ADMIN and DEV) get HTTP 404 on every trace_group upload route.
    trace_body = UploadSessionCreate(
        kind="trace_group",
        folder="Demo",
        files=[_file_ref("lead.jsonl", b'{"type":"user"}\n')],
    )
    for operator in (ADMIN_USER, DEV_USER):
        with pytest.raises(HTTPException) as exc:
            await uploads_router.create_upload(
                trace_body, operator, AsyncMock(spec=AsyncSession), storage, None
            )
        assert exc.value.status_code == 404
        assert exc.value.detail == "Trace folder not found"

        for call_name in ("targets", "put", "finalize", "cancel"):
            session = AsyncMock(spec=AsyncSession)
            session.scalar.return_value = _trace_session_row(owner=operator)
            with pytest.raises(HTTPException) as exc:
                if call_name == "targets":
                    await uploads_router.list_targets(
                        SESSION_ID, operator, session, storage, None
                    )
                elif call_name == "put":
                    await uploads_router.put_upload_file(
                        SESSION_ID, 0, MagicMock(), operator, session, storage, None
                    )
                elif call_name == "finalize":
                    await uploads_router.finalize_upload(
                        SESSION_ID,
                        operator,
                        session,
                        storage,
                        services,
                        Response(),
                        None,
                    )
                else:
                    await uploads_router.cancel_upload(
                        SESSION_ID, operator, session, storage
                    )
            assert exc.value.status_code == 404
            assert exc.value.detail == "Trace folder not found"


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

    # Verify lock order matches delete_trace_folder: trace_folders FOR UPDATE
    # precedes upload_sessions FOR UPDATE, and upload_sessions refreshes state.
    locked_stmts = [
        call.args[0]
        for call in session.scalar.await_args_list
        if "FOR UPDATE" in _sql(call.args[0])
    ]
    assert len(locked_stmts) == 2
    assert "FROM trace_folders" in _sql(locked_stmts[0])
    assert "FROM upload_sessions" in _sql(locked_stmts[1])
    assert locked_stmts[1].get_execution_options().get("populate_existing") is True

    # Orphaned Codex child rollout MUST be refused and clear staged files.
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
    orphan_session.scalar.side_effect = [orphan_row, folder, orphan_row]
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
    # Invalid Codex links are rejected before publishing any blob to CAS.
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


async def test_open_session_refuses_invalid_trace_group_layout() -> None:
    """Opening a trace_group upload with invalid relative paths fails with 422."""
    bad_body = UploadSessionCreate(
        kind="trace_group",
        folder="Demo",
        files=[_file_ref("task.toml", b"[task]\n")],
    )
    session = AsyncMock(spec=AsyncSession)
    with pytest.raises(UploadRefused, match="unsupported trace group layout"):
        await open_session(
            session, cast(ObjectStorage, _MemoryStorage()), LAB_USER, bad_body
        )
    assert not session.commit.called


def test_principal_has_any_role_shared_by_require_roles() -> None:
    """`ge_core.ports.identity.principal_has_any_role` is shared without deps import."""
    dep = require_roles(Role.CONTRIBUTOR)
    for allowed in (OWNER, ADMIN_USER, DEV_USER):
        assert principal_has_any_role(allowed, (Role.CONTRIBUTOR,)) is True
        assert dep(allowed) == allowed
    assert principal_has_any_role(LAB_USER, (Role.CONTRIBUTOR,)) is False
    with pytest.raises(HTTPException) as exc:
        dep(LAB_USER)
    assert exc.value.status_code == 403
    assert upload_sessions.principal_has_any_role is principal_has_any_role
    source = Path(upload_sessions.__file__).read_text(encoding="utf-8")
    assert "ge_api.deps" not in source


async def test_trace_upload_transfer_stages_end_to_end() -> None:
    """`Role.LAB` runs open -> targets -> needed_file -> staged_upload -> finalize."""
    lead = b'{"type":"user","message":{"role":"user","content":"hi"}}\n'
    lane = b'{"type":"assistant","message":{"role":"assistant","content":"ok"}}\n'
    body = UploadSessionCreate(
        kind="trace_group",
        folder="Lab runs",
        label="E2E trace",
        files=[
            _file_ref("sess.jsonl", lead),
            _file_ref("sess/subagents/agent-1.jsonl", lane),
        ],
    )
    storage = _MemoryStorage()
    added_rows: list[object] = []
    open_db = AsyncMock(spec=AsyncSession)
    open_db.scalar.return_value = 0
    open_db.scalars.return_value = []

    def record_add(obj: object) -> None:
        """Assign synthetic IDs and retain added ORM rows for later stages."""
        if isinstance(obj, UploadSession) and obj.session_id is None:
            obj.session_id = SESSION_ID
        added_rows.append(obj)

    open_db.add.side_effect = record_add
    open_db.add_all.side_effect = added_rows.extend
    opened = await open_session(open_db, cast(ObjectStorage, storage), LAB_USER, body)
    assert opened.session_id == SESSION_ID
    session_row = next(r for r in added_rows if isinstance(r, UploadSession))
    file_rows = [r for r in added_rows if isinstance(r, UploadSessionFile)]
    assert len(file_rows) == 2

    targets_db = AsyncMock(spec=AsyncSession)
    targets_db.scalar.return_value = session_row
    targets_db.scalars.return_value = file_rows
    page = await upload_targets(
        targets_db, cast(ObjectStorage, storage), LAB_USER, SESSION_ID, start=0
    )
    assert [t.ordinal for t in page.items] == [0, 1]
    assert all(t.protocol == "put" for t in page.items)

    async def _chunks(payload: bytes) -> AsyncIterator[bytes]:
        """Yield *payload* as one async body chunk."""
        yield payload

    for file_row, payload in zip(file_rows, (lead, lane), strict=True):
        put_db = AsyncMock(spec=AsyncSession)
        put_db.scalar.return_value = session_row
        put_db.get.return_value = file_row
        name, size = await needed_file(
            put_db, cast(ObjectStorage, storage), LAB_USER, SESSION_ID, file_row.ordinal
        )
        await staged_upload(
            cast(ObjectStorage, storage), name, _chunks(payload), size=size
        )

    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id=LAB_USER.user_id, name="Lab runs", created_at=NOW
    )
    fin_db = AsyncMock(spec=AsyncSession)
    fin_db.scalar.side_effect = [session_row, folder, session_row]
    fin_db.scalars.return_value = file_rows
    result = await finalize(
        fin_db, cast(ObjectStorage, storage), LAB_USER, SESSION_ID, key_prefix="ge-sk-"
    )
    assert isinstance(result, upload_sessions.TraceUploadResult)
    assert result.created is True
    assert result.group.source == TraceSource.CLAUDE_CODE
    assert result.group.lane_count == 2
    assert result.group.byte_count == len(lead) + len(lane)


@pytest.mark.parametrize(
    "error_kind", ["corrupt", "missing", "oversized", "multibyte_oversized"]
)
async def test_finalize_codex_maps_storage_and_line_errors_to_refusal(
    error_kind: str,
) -> None:
    """Codex link check maps CAS read errors and oversized lines to UploadRefused."""
    if error_kind == "oversized":
        lead_bytes = b"a" * (MAX_CODEX_META_LINE_BYTES + 16)
    elif error_kind == "multibyte_oversized":
        # 4-byte UTF-8 emojis stay under 1M chars while exceeding 1 MiB raw bytes.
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

    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id=OWNER.user_id, name="Codex", created_at=NOW
    )
    row = _trace_session_row(owner=OWNER, folder_name="Codex")
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [row, folder, row]
    session.scalars.return_value = files

    with pytest.raises(UploadRefused):
        await finalize(
            session,
            cast(ObjectStorage, storage),
            OWNER,
            SESSION_ID,
            key_prefix="ge-sk-",
        )
    assert storage.cleared == [f"{SESSION_ID.hex}-"]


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
    # Only the first staged file exists; opening the second raises UploadNotSent.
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


async def test_get_or_create_trace_folder_upserts_and_reuses_owner_name() -> None:
    """`get_or_create_trace_folder` issues ON CONFLICT DO NOTHING then locks the row."""
    from ge_api.services.traces import get_or_create_trace_folder

    existing = TraceFolder(
        folder_id=FOLDER_ID, owner_id=OWNER.user_id, name="Shared Name", created_at=NOW
    )
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = existing

    first = await get_or_create_trace_folder(session, OWNER, "Shared Name")
    second = await get_or_create_trace_folder(session, OWNER, "Shared Name")
    assert first is existing
    assert second is existing
    assert session.execute.await_count == 2
    insert_sql = _sql(session.execute.await_args_list[0].args[0])
    assert "INSERT INTO trace_folders" in insert_sql
    assert "ON CONFLICT (owner_id, name) DO NOTHING" in insert_sql
    lock_stmt = session.scalar.await_args_list[0].args[0]
    assert "FOR UPDATE" in _sql(lock_stmt)
    assert lock_stmt.get_execution_options().get("populate_existing") is True
