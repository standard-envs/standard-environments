"""Unit tests for `trace_group` upload sessions, owner checks, D4 policy, and wakes."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import threading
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

from ge_api.db.tables import (
    TraceFolder,
    TraceSource,
    UploadSession,
    UploadSessionFile,
)
from ge_api.deps import require_roles
from ge_api.routers import uploads as uploads_router
from ge_api.schemas import UploadFileRef, UploadSessionCreate
from ge_api.services import trace_upload_finalize, upload_sessions
from ge_api.services.bundle_stream import staged_upload
from ge_api.services.upload_sessions import (
    UploadForbidden,
    UploadRefused,
    close_session,
    finalize,
    needed_file,
    open_session,
    upload_targets,
)
from ge_core.layer_manifest import (
    REGULAR_MODE,
    decode_layer_manifest,
    digest_bytes,
)
from ge_core.ports.identity import Principal, Role, principal_has_any_role
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.storage_stream import CorruptObject

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
SHAREE = Principal(user_id="sharee", role=Role.CONTRIBUTOR)
LAB_USER = Principal(user_id="lab-user", role=Role.LAB)
ADMIN_USER = Principal(user_id="admin-user", role=Role.ADMIN)
DEV_USER = Principal(user_id="dev-user", role=Role.DEV)
FOLDER_ID = UUID(int=10)
GROUP_ID = UUID(int=20)
SESSION_ID = UUID(int=30)
EVENT_ID = UUID(int=50)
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


@pytest.mark.parametrize("operator", [ADMIN_USER, DEV_USER])
async def test_operator_can_cancel_own_trace_upload(operator: Principal) -> None:
    """Cancel deletes only the operator's open session and clears its staging."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _trace_session_row(owner=operator)
    storage = _MemoryStorage()
    await uploads_router.cancel_upload(
        SESSION_ID, operator, session, cast(ObjectStorage, storage)
    )
    assert f"upload_sessions.owner_id = '{operator.user_id}'" in _sql(
        session.execute.await_args.args[0]
    )
    assert storage.cleared == [f"{SESSION_ID.hex}-"]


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
    assert module.down_revision == "b8c3d5e7f901"

    actions: list[tuple[str, tuple[object, ...]]] = []
    fake_op = MagicMock()
    fake_op.f.side_effect = lambda name: name
    fake_op.add_column.side_effect = lambda t, c, **kw: actions.append(
        ("add_column", (t, c.name, kw.get("if_not_exists")))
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
        ("trace_groups", "lead_path", True),
        ("upload_sessions", "kind", True),
        ("upload_sessions", "folder_name", True),
        ("upload_sessions", "folder_id", True),
        ("upload_sessions", "trace_label", True),
        ("upload_sessions", "trace_group_id", True),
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
    executed = [args[0] for kind, args in actions if kind == "execute"]
    drop_prefix = "ALTER TABLE upload_sessions DROP CONSTRAINT IF EXISTS "
    val_prefix = "ALTER TABLE upload_sessions VALIDATE CONSTRAINT "
    names = (
        "fk_upload_sessions_folder_id",
        "fk_upload_sessions_trace_group_id",
        "ck_upload_sessions_kind_allowed",
        "ck_upload_sessions_trace_fields_match_kind",
    )
    assert executed == [f"{drop_prefix}{n}" for n in names] + [
        f"{val_prefix}{n}" for n in names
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
    dropped_columns = [args for kind, args in actions if kind == "drop_column"]
    assert dropped_columns == [
        ("upload_sessions", "trace_group_id"),
        ("upload_sessions", "trace_label"),
        ("upload_sessions", "folder_id"),
        ("upload_sessions", "folder_name"),
        ("upload_sessions", "kind"),
        ("trace_groups", "lead_path"),
    ]


async def test_router_maps_role_and_trace_errors_for_all_upload_endpoints() -> None:
    """Router maps Role.LAB task uploads to 403 and foreign trace uploads to 404."""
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

    # An operator cannot target another owner’s folder or upload session.
    trace_body = UploadSessionCreate(
        kind="trace_group",
        folder_id=FOLDER_ID,
        files=[_file_ref("lead.jsonl", b'{"type":"user"}\n')],
    )
    for operator in (ADMIN_USER, DEV_USER):
        session = AsyncMock(spec=AsyncSession)
        session.scalar.return_value = None
        with pytest.raises(HTTPException) as exc:
            await uploads_router.create_upload(
                trace_body, operator, session, storage, None
            )
        assert exc.value.status_code == 404
        assert exc.value.detail == "Trace folder not found"
        assert f"trace_folders.owner_id = '{operator.user_id}'" in _sql(
            session.scalar.await_args.args[0]
        )

        for call_name in ("targets", "put", "finalize", "cancel"):
            session = AsyncMock(spec=AsyncSession)
            session.scalar.return_value = None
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
            assert exc.value.detail.startswith(f"no open upload {SESSION_ID}")
            assert f"upload_sessions.owner_id = '{operator.user_id}'" in _sql(
                session.scalar.await_args.args[0]
            )
            session.execute.assert_not_awaited()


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


@pytest.mark.parametrize("owner", [LAB_USER, ADMIN_USER, DEV_USER])
@pytest.mark.parametrize("admitted_org", [UUID(int=41), None])
async def test_trace_upload_transfer_stages_end_to_end(
    owner: Principal, admitted_org: UUID | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owners can upload to a named folder through every transfer stage."""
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
    opened = await open_session(open_db, cast(ObjectStorage, storage), owner, body)
    assert opened.session_id == SESSION_ID
    session_row = next(r for r in added_rows if isinstance(r, UploadSession))
    assert session_row.owner_id == owner.user_id
    file_rows = [r for r in added_rows if isinstance(r, UploadSessionFile)]
    assert len(file_rows) == 2

    targets_db = AsyncMock(spec=AsyncSession)
    targets_db.scalar.return_value = session_row
    targets_db.scalars.return_value = file_rows
    page = await upload_targets(
        targets_db, cast(ObjectStorage, storage), owner, SESSION_ID, start=0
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
            put_db, cast(ObjectStorage, storage), owner, SESSION_ID, file_row.ordinal
        )
        await staged_upload(
            cast(ObjectStorage, storage), name, _chunks(payload), size=size
        )

    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id=owner.user_id, name="Lab runs", created_at=NOW
    )
    fin_db = AsyncMock(spec=AsyncSession)
    fin_db.scalar.side_effect = [session_row, folder, session_row, EVENT_ID]
    fin_db.scalars.return_value = file_rows
    monkeypatch.setattr(
        trace_upload_finalize,
        "admit_launch",
        AsyncMock(return_value=admitted_org),
    )
    result = await finalize(
        fin_db, cast(ObjectStorage, storage), owner, SESSION_ID, key_prefix="ge-sk-"
    )
    assert isinstance(result, upload_sessions.TraceUploadResult)
    assert result.created is True
    assert result.group.source == TraceSource.CLAUDE_CODE
    assert result.group.lane_count == 2
    assert result.group.byte_count == len(lead) + len(lane)
    transfer = (
        fin_db.scalar.await_args.args[0].compile(dialect=postgresql.dialect()).params
    )
    assert (transfer["feature"], transfer["subject_kind"]) == (
        "trace_push",
        "upload_session",
    )
    assert transfer["subject_id"] == str(SESSION_ID)
    assert result.group.organization_id == admitted_org
    assert transfer["organization_id"] == (
        str(admitted_org) if admitted_org is not None else None
    )
    assert not any(
        "launch_organization" in _sql(call.args[0])
        for call in fin_db.scalar.await_args_list
    )
    assert transfer["bytes"] == len(lead) + len(lane)
    assert not {"cost_micros", "charge_micros"} & transfer.keys()
    assert result.group.upload_manifest_digest is not None
    entries = decode_layer_manifest(
        storage.published[result.group.upload_manifest_digest]
    )
    file_entries = [entry for entry in entries if not entry.directory]
    assert [(e.path, e.digest, e.size, e.mode) for e in file_entries] == [
        ("sess.jsonl", digest_bytes(lead), len(lead), REGULAR_MODE),
        ("sess/subagents/agent-1.jsonl", digest_bytes(lane), len(lane), REGULAR_MODE),
    ]


@pytest.mark.parametrize("owner", [OWNER, ADMIN_USER, DEV_USER])
async def test_owned_folder_id_open_and_finalize_succeeds(owner: Principal) -> None:
    """Owner opens and finalizes a `trace_group` targeting an existing `folder_id`."""
    lead = b'{"type":"user","message":{"role":"user","content":"owned"}}\n'
    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id=owner.user_id, name="Existing", created_at=NOW
    )
    body = UploadSessionCreate(
        kind="trace_group",
        folder_id=FOLDER_ID,
        label="Into existing",
        files=[_file_ref("lead.jsonl", lead)],
    )
    storage = _MemoryStorage()
    added_rows: list[object] = []
    open_db = AsyncMock(spec=AsyncSession)
    open_db.scalar.side_effect = [folder, 0]
    open_db.scalars.return_value = []

    def record_add(obj: object) -> None:
        """Assign synthetic session ID and keep added ORM rows."""
        if isinstance(obj, UploadSession) and obj.session_id is None:
            obj.session_id = SESSION_ID
        added_rows.append(obj)

    open_db.add.side_effect = record_add
    open_db.add_all.side_effect = added_rows.extend
    opened = await open_session(open_db, cast(ObjectStorage, storage), owner, body)
    assert opened.session_id == SESSION_ID
    session_row = next(r for r in added_rows if isinstance(r, UploadSession))
    assert session_row.folder_id == FOLDER_ID
    assert session_row.folder_name is None

    file_rows = [r for r in added_rows if isinstance(r, UploadSessionFile)]
    storage.staged[upload_sessions.staged_name(SESSION_ID, 0)] = lead
    fin_db = AsyncMock(spec=AsyncSession)
    fin_db.scalar.side_effect = [
        session_row,
        FOLDER_ID,
        folder,
        session_row,
        EVENT_ID,
    ]
    fin_db.scalars.return_value = file_rows
    result = await finalize(
        fin_db, cast(ObjectStorage, storage), owner, SESSION_ID, key_prefix="ge-sk-"
    )
    assert isinstance(result, upload_sessions.TraceUploadResult)
    assert result.group.folder_id == FOLDER_ID
    assert result.group.label == "Into existing"
    assert result.group.source == TraceSource.CLAUDE_CODE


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


def test_upload_session_kind_column_is_enum_typed() -> None:
    """`UploadSession.kind` decodes and validates `UploadSessionKind` enum values."""
    from ge_api.db.tables.uploads import UploadSessionKind

    col_type = UploadSession.__table__.c.kind.type
    assert isinstance(col_type, sa.TypeDecorator)
    dialect = postgresql.dialect()
    assert col_type.process_result_value("trace_group", dialect) is (
        UploadSessionKind.TRACE_GROUP
    )
    assert col_type.process_bind_param(UploadSessionKind.TASK, dialect) == "task"
    assert col_type.process_bind_param("trace_group", dialect) == "trace_group"
    with pytest.raises(ValueError):
        col_type.process_bind_param("unknown_kind", dialect)


async def test_trace_layout_validation_runs_off_event_loop() -> None:
    """`validate_trace_group_paths` runs in a worker thread on open and finalize."""
    lead = b'{"type":"user","message":{"role":"user","content":"hi"}}\n'
    body = UploadSessionCreate(
        kind="trace_group",
        folder="Offloop",
        files=[_file_ref("lead.jsonl", lead)],
    )
    on_main_thread: list[bool] = []
    real_validate = upload_sessions.validate_trace_group_paths

    def spy_validate(paths: list[str]) -> object:
        """Record whether path validation ran on the event-loop thread."""
        on_main_thread.append(threading.current_thread() is threading.main_thread())
        return real_validate(paths)

    open_db = AsyncMock(spec=AsyncSession)
    open_db.scalar.return_value = 0
    open_db.scalars.return_value = []
    added: list[object] = []

    def record(obj: object) -> None:
        """Assign synthetic ID and keep added rows."""
        if isinstance(obj, UploadSession) and obj.session_id is None:
            obj.session_id = SESSION_ID
        added.append(obj)

    open_db.add.side_effect = record
    open_db.add_all.side_effect = added.extend
    storage = _MemoryStorage()

    from ge_api.services import trace_upload_finalize

    with (
        patch.object(
            upload_sessions, "validate_trace_group_paths", side_effect=spy_validate
        ),
        patch.object(
            trace_upload_finalize,
            "validate_trace_group_paths",
            side_effect=spy_validate,
        ),
    ):
        await open_session(open_db, cast(ObjectStorage, storage), OWNER, body)
        session_row = next(r for r in added if isinstance(r, UploadSession))
        file_rows = [r for r in added if isinstance(r, UploadSessionFile)]
        storage.staged[upload_sessions.staged_name(SESSION_ID, 0)] = lead
        folder = TraceFolder(
            folder_id=FOLDER_ID, owner_id=OWNER.user_id, name="Offloop", created_at=NOW
        )
        fin_db = AsyncMock(spec=AsyncSession)
        fin_db.scalar.side_effect = [session_row, folder, session_row, EVENT_ID]
        fin_db.scalars.return_value = file_rows
        await finalize(
            fin_db, cast(ObjectStorage, storage), OWNER, SESSION_ID, key_prefix="ge-sk-"
        )

    assert on_main_thread == [False, False]
