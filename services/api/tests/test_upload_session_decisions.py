"""Mocked decisions for upload session lifecycle, read-back and finalization."""

from __future__ import annotations

import base64
import hashlib
import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import OWNER, Result, Scalars, Session, task
from selected_reads_support import passes
from sqlalchemy.sql import operators

from ge_api.db.tables import (
    Task,
    UploadSession,
    UploadSessionFile,
    User,
    ValidityGateResult,
)
from ge_api.schemas import UploadFileRef, UploadSessionCreate
from ge_api.services import upload_sessions as uploads
from ge_api.services.bundles import IngestResult
from ge_core.bundle import LegacyTarballBundle
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    REGULAR_MODE,
    LayerEntry,
    LayerManifestError,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
)
from ge_core.ports.storage import StagedObject, StoredObject
from ge_core.storage_stream import CorruptObject, VerifyingReader

NOW = datetime(2026, 12, 8, tzinfo=UTC)
SESSION = UUID(int=100)
DATA = b"ordinary file\n"


class MemoryUploads:
    """Storage keyed by staging name/version and CAS digest, with recorded calls."""

    def __init__(self, timeline=None):
        """Initialize independent staged, stored and signed-target maps."""
        self.staged = {}
        self.objects = {}
        self.signed = {}
        self.fail_clear = set()
        self.fail_drop = set()
        self.log = []
        self.timeline = timeline

    def record(self, event):
        """Record storage calls in the local and shared transaction sequence."""
        self.log.append(event)
        if self.timeline is not None:
            self.timeline.append(event)

    def keep(self, data):
        """Store ordinary bytes by digest."""
        digest = digest_bytes(data)
        self.objects[digest] = data
        return digest

    def open_reader(
        self, digest, *, expected_size, chunk_bytes=uploads.STREAM_CHUNK_BYTES
    ):
        """Open the given stored object, checking its size and address."""
        self.record(("read", digest, expected_size))
        data = self.objects.get(digest)
        if data is None:
            raise FileNotFoundError(digest)
        return io.BufferedReader(
            VerifyingReader(
                lambda start, end: data[start : end + 1],
                digest=digest,
                size=expected_size,
                chunk_bytes=chunk_bytes,
            )
        )

    def read_range(self, digest, start, end):
        """Read exactly the requested inclusive preview range."""
        self.record(("range", digest, start, end))
        if digest not in self.objects:
            raise FileNotFoundError(digest)
        return self.objects[digest][start : end + 1]

    def open_staged(self, name):
        """Open the current staged version by name."""
        self.record(("open", name))
        if name not in self.staged:
            raise FileNotFoundError(name)
        version, content = self.staged[name]
        return StagedObject(io.BytesIO(content), version)

    async def upload_url(self, name, *, size, expires_seconds=900):
        """Return a configured target for this name and size, or the API fallback."""
        self.record(("target", name, size))
        return self.signed.get((name, size))

    async def put_bytes(self, data, *, content_type=None):
        """Keep a content-addressed object and record its type."""
        digest = self.keep(data)
        self.record(("put", digest, content_type))
        return StoredObject(digest=digest, size_bytes=len(data))

    async def publish_staged(self, name, *, version, digest, size, md5):
        """Publish only the read version and check its described bytes."""
        if name not in self.staged:
            raise CorruptObject("missing staged object")
        actual, content = self.staged[name]
        if (version, digest, size, md5) != (
            actual,
            digest_bytes(content),
            len(content),
            base64.b64encode(
                hashlib.md5(content, usedforsecurity=False).digest()
            ).decode(),
        ):
            raise CorruptObject("staged object changed")
        self.record(("publish", name, version, digest))
        self.objects[digest] = content
        return StoredObject(digest=digest, size_bytes=size)

    async def drop_staged(self, name, *, version):
        """Delete the named version unless storage reports a failure."""
        self.record(("drop", name, version))
        if name in self.fail_drop:
            raise OSError("temporary storage failure")
        if name in self.staged and self.staged[name][0] == version:
            del self.staged[name]

    async def clear_staged(self, prefix):
        """Clear only names with this prefix unless storage fails."""
        self.record(("clear", prefix))
        if prefix in self.fail_clear:
            raise OSError("temporary storage failure")
        for name in list(self.staged):
            if name.startswith(prefix):
                del self.staged[name]


class UploadRows(Session):
    """Answer actual ORM selectors and writes against transient synthetic rows."""

    def __init__(self, *rows, log=None):
        """Keep the rows and one sequence of reads, locks and writes."""
        super().__init__()
        self.rows = list(rows)
        self.log = [] if log is None else log
        self.statements = []

    def selected(self, statement):
        """Filter and order the selected table before counting or projecting."""
        (table,) = statement.get_final_froms()
        (column,) = statement.column_descriptions
        rows = [
            row
            for row in self.rows
            if type(row).__table__.compare(table) and passes(row, statement)
        ]
        for order in reversed(statement._order_by_clauses):
            desc = getattr(order, "modifier", None) is operators.desc_op
            expr = order.element if desc else order
            rows.sort(key=lambda row: getattr(row, expr.key), reverse=desc)
        if statement._limit_clause is not None:
            rows = rows[: statement._limit_clause.value]
        if column["name"] == "count":
            assert column["expr"].name == "count"
            return [len(rows)]
        return [
            row if column["expr"] is type(row) else getattr(row, column["expr"].key)
            for row in rows
        ]

    async def scalars(self, statement):
        """Return the actual selection and retain its lock flags."""
        self.statements.append(statement)
        self.log.append(("select", statement.column_descriptions[0]["name"]))
        return Scalars(self.selected(statement))

    async def scalar(self, statement):
        """Return the first actual selected value."""
        values = await self.scalars(statement)
        return values[0] if values else None

    async def execute(self, statement):
        """Select a user, delete matching sessions or update the selected activity."""
        self.statements.append(statement)
        if isinstance(statement, sa.Select):
            self.log.append(("select", statement.column_descriptions[0]["name"]))
            return Result([(value,) for value in self.selected(statement)])
        assert statement.table.compare(UploadSession.__table__)
        matching = [
            row
            for row in self.rows
            if isinstance(row, UploadSession)
            and passes(row, sa.select(UploadSession).where(statement.whereclause))
        ]
        if isinstance(statement, sa.Delete):
            self.log.append(("delete", tuple(row.session_id for row in matching)))
            for row in matching:
                self.rows.remove(row)
            ids = {row.session_id for row in matching}
            self.rows = [
                row
                for row in self.rows
                if not isinstance(row, UploadSessionFile) or row.session_id not in ids
            ]
        else:
            assert isinstance(statement, sa.Update)
            assert len(statement._values) == 1
            ((field, value),) = statement._values.items()
            assert field.key == "last_active_at" and value.name == "now"
            self.log.append(("activity", tuple(row.session_id for row in matching)))
            for row in matching:
                row.last_active_at = NOW
        return Result(rowcount=len(matching))

    async def get(self, model, key):
        """Read by the actual primary key."""
        self.log.append(("get", model, key))
        for row in self.rows:
            if type(row) is model:
                keys = tuple(
                    getattr(row, col.key) for col in sa.inspect(model).primary_key
                )
                if key == (keys[0] if len(keys) == 1 else keys):
                    return row
        return None

    def add(self, row):
        """Persist new rows in the fake session."""
        self.log.append(("add", type(row)))
        self.rows.append(row)
        super().add(row)

    def add_all(self, rows):
        """Keep every added row."""
        for row in rows:
            self.add(row)

    async def flush(self):
        """Assign generated identities using the common fake."""
        self.log.append("flush")
        await super().flush()

    async def commit(self):
        """Record committing the transaction."""
        self.log.append("commit")

    async def rollback(self):
        """Record rollback before the refusal cleanup transaction."""
        self.log.append("rollback")


def upload_row(**changes):
    """One persisted task upload with deterministic lifetime."""
    return UploadSession(
        **(
            dict(
                session_id=SESSION,
                owner_id=OWNER.user_id,
                kind=uploads.UploadSessionKind.TASK,
                task_name="acme/demo",
                allow=[],
                created_at=NOW - timedelta(hours=1),
                expires_at=NOW + timedelta(hours=1),
                last_active_at=NOW - timedelta(minutes=1),
            )
            | changes
        )
    )


def upload_file(row, ordinal=0, path="task.toml", data=DATA, **changes):
    """A file-list row shaped as open_session writes it."""
    return UploadSessionFile(
        **(
            dict(
                session_id=row.session_id,
                ordinal=ordinal,
                path=path,
                digest=digest_bytes(data),
                size=len(data),
                needed=True,
                executable=False,
            )
            | changes
        )
    )


def ref(path="task.toml", data=DATA, **changes):
    """One declared file shaped as the upload request."""
    return UploadFileRef(
        **(dict(path=path, digest=digest_bytes(data), size=len(data)) | changes)
    )


@pytest.fixture
def frozen(monkeypatch):
    """Freeze only the module's wall clock."""
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(uploads, "datetime", clock)


@pytest.mark.parametrize(
    "case,expected",
    [
        ("entries", "more than 1 entries"),
        ("bytes", "unpacks past 1 bytes"),
        ("duplicate", "names a path twice"),
        ("path-refused", "unsafe path"),
        ("nested", "nested below a file"),
        ("tree", "with its folders"),
        ("missing-metadata", "no task.toml"),
        ("metadata-refused", "metadata too large"),
    ],
    ids=[
        "entries",
        "bytes",
        "duplicate",
        "path-refused",
        "nested",
        "tree",
        "missing-metadata",
        "metadata-refused",
    ],
)
def test_file_list_refusals(monkeypatch, case, expected):
    """Refuse ordinary list conflicts and preclassified validation failures."""
    files = [ref(), ref("notes.txt")]
    if case == "entries":
        monkeypatch.setattr(uploads, "MAX_BUNDLE_ENTRIES", 1)
    elif case == "bytes":
        monkeypatch.setattr(uploads, "MAX_BUNDLE_DECOMPRESSED_BYTES", 1)
    elif case == "duplicate":
        files = [ref(), ref()]
    elif case == "path-refused":
        checker = Mock(side_effect=lambda path: path == "notes.txt")
        monkeypatch.setattr(uploads, "unsafe_path", checker)
    elif case == "nested":
        files = [ref(), ref("notes"), ref("notes/readme.txt")]
    elif case == "tree":
        files = [ref(), ref("notes/readme.txt")]
        monkeypatch.setattr(uploads, "MAX_TREE_ENTRIES", 2)
    elif case == "missing-metadata":
        files = [ref("notes.txt")]
    else:
        checker = Mock(return_value="metadata too large")
        monkeypatch.setattr(uploads, "task_toml_refusal", checker)
    with pytest.raises(uploads.UploadRefused, match=expected):
        uploads._check_files(UploadSessionCreate(files=files))
    if case == "path-refused":
        checker.assert_called_with("notes.txt")
    if case == "metadata-refused":
        checker.assert_called_once_with(files[0].size)


async def test_owned_digest_selection(monkeypatch):
    """Select only the newest versions of the named task, handling absent manifests."""
    store = MemoryUploads()
    selected = []
    manifests = {}
    for version in range(1, 8):
        archive = digest_bytes(f"archive {version}".encode())
        selected.append(task("demo", version=version, archive_digest=archive))
        entry = LayerEntry(
            f"file-{version}",
            digest_bytes(f"file {version}".encode()),
            6,
            mode=REGULAR_MODE,
        )
        manifests[archive] = [entry, LayerEntry("folder", directory=True)]
    manifests[selected[3].archive_digest] = LegacyTarballBundle("legacy")
    manifests[selected[4].archive_digest] = LayerManifestError("invalid")
    manifests[selected[5].archive_digest] = FileNotFoundError("missing")
    # These are ordinary unrelated versions in the synthetic catalog.
    others = [
        task("different", version=99, archive_digest=digest_bytes(b"other name")),
        task(
            "demo", org="other", version=99, archive_digest=digest_bytes(b"other org")
        ),
        task(
            "demo",
            contributor_id="another",
            version=99,
            archive_digest=digest_bytes(b"other owner"),
        ),
        task("demo", version=99, archive_digest=None),
    ]
    db = UploadRows(*selected, *others)

    async def entries(storage, digest):
        """Return the manifest associated with the supplied digest."""
        assert storage is store
        result = manifests[digest]
        if isinstance(result, Exception):
            raise result
        return result

    lookup = AsyncMock(side_effect=entries)
    monkeypatch.setattr(uploads, "bundle_entries", lookup)
    got = await uploads._owned_digests(db, store, OWNER, "acme/demo")
    assert got == {digest_bytes(b"file 3"), digest_bytes(b"file 7")}
    assert [call.args[1] for call in lookup.await_args_list] == [
        row.archive_digest for row in reversed(selected[2:])
    ]
    assert await uploads._owned_digests(db, store, OWNER, None) == set()
    assert await uploads._owned_digests(db, store, OWNER, "demo") == set()
    assert lookup.await_count == 5


@pytest.mark.parametrize("idle", [False, True], ids=["active-cap", "replace-idle"])
async def test_open_at_cap(monkeypatch, frozen, idle):
    """An active session is kept; replace only the oldest idle session at capacity."""
    first = upload_row(last_active_at=NOW - timedelta(minutes=30) if idle else NOW)
    second = upload_row(
        session_id=UUID(int=101),
        last_active_at=NOW - timedelta(minutes=20) if idle else NOW,
    )
    decoy = upload_row(
        session_id=UUID(int=102),
        owner_id="another",
        last_active_at=NOW - timedelta(hours=2),
    )
    expired = upload_row(
        session_id=UUID(int=103), expires_at=NOW - timedelta(seconds=1)
    )
    db = UploadRows(first, second, decoy, expired, User(user_id=OWNER.user_id))
    store = MemoryUploads(db.log)
    names = [uploads.staged_name(row.session_id, 0) for row in (first, second, decoy)]
    store.staged.update({name: ("v1", DATA) for name in names})
    first_ref, second_ref = ref(), ref("notes.txt", b"new notes")
    owned = AsyncMock(return_value={first_ref.digest})
    org_check = AsyncMock(return_value=None)
    monkeypatch.setattr(uploads, "_owned_digests", owned)
    monkeypatch.setattr(uploads, "org_refusal", org_check)
    request = UploadSessionCreate(task="acme/demo", files=[first_ref, second_ref])
    if not idle:
        with pytest.raises(uploads.UploadSessionLimit, match="at most 2") as exc:
            await uploads.open_session(db, store, OWNER, request)
        assert exc.value.retry_after == 60
        assert not db.added and not store.log
        assert first in db.rows and second in db.rows
    else:
        result = await uploads.open_session(db, store, OWNER, request)
        assert result.expires_at == NOW + timedelta(hours=24)
        assert (result.file_count, result.needed_count, result.needed_bytes) == (
            2,
            1,
            second_ref.size,
        )
        assert first not in db.rows and second in db.rows and decoy in db.rows
        row, a, b = db.added
        assert result.session_id == row.session_id
        assert [(f.session_id, f.ordinal, f.path, f.needed) for f in (a, b)] == [
            (row.session_id, 0, "task.toml", False),
            (row.session_id, 1, "notes.txt", True),
        ]
        assert set(store.staged) == set(names[1:])
        assert store.log == [("clear", first.session_id.hex + "-")]
        assert db.log[-2:] == ["commit", ("clear", first.session_id.hex + "-")]
    owned.assert_awaited_once_with(db, store, OWNER, "acme/demo")
    org_check.assert_awaited_once_with(db, OWNER.user_id, "acme", "demo", claim=False)
    assert expired not in db.rows
    first_lock = db.statements[0]._for_update_arg
    assert first_lock.key_share and not first_lock.read
    idle_lock = db.statements[3]._for_update_arg
    assert idle_lock.skip_locked
    assert db.log[0] == ("select", "user_id")


@pytest.mark.parametrize("role", ["contributor", "admin"])
async def test_open_session_refuses_unknown_org_before_creating_session(
    monkeypatch, frozen, role
):
    """An unknown org is refused at POST /uploads before any file or session row."""
    from ge_api.services.bundles import TaskOrgRefused
    from ge_core.ports.identity import Principal, Role

    actor = Principal(user_id="u-actor", role=Role(role))
    db = UploadRows(User(user_id=actor.user_id, role=role))
    store = MemoryUploads(db.log)
    owned = AsyncMock(return_value=set())
    monkeypatch.setattr(uploads, "_owned_digests", owned)
    org_check = AsyncMock(
        return_value=(
            "Org 'missing' does not exist. Create it under Settings, Task orgs, "
            "or leave the org out to publish under your own."
        )
    )
    monkeypatch.setattr(uploads, "org_refusal", org_check)

    request = UploadSessionCreate(task="missing/demo", files=[ref()])
    with pytest.raises(TaskOrgRefused, match="Org 'missing' does not exist"):
        await uploads.open_session(db, store, actor, request)

    org_check.assert_awaited_once_with(
        db, actor.user_id, "missing", "demo", claim=False
    )
    owned.assert_not_awaited()
    assert not db.added and not store.log


@pytest.mark.parametrize(
    ("case", "allowed"),
    [
        ("exact-owned-archive", True),
        ("reshaped-renamed", False),
        ("reshaped-deleted", False),
        ("reshaped-mode", False),
        ("other-users-archive", False),
        ("modified-bytes", False),
    ],
)
async def test_open_session_preserves_deduplicated_reupload_after_membership_loss(
    monkeypatch, frozen, case, allowed
):
    """Exact-manifest re-uploads of the caller's own existing version still reach
    finalize after membership loss; reshaped, modified, or foreign manifests 409."""
    from ge_api.services.bundles import TaskOrgRefused

    toml = ref("task.toml", b'[task]\nname = "acme/demo"\n')
    extra = ref("notes.txt", b"hello\n")
    original_manifest = digest_bytes(
        encode_layer_manifest(uploads._layer_entries([toml, extra]))
    )
    rows: list[object] = [
        User(user_id=OWNER.user_id),
        task(
            "demo",
            org="acme",
            contributor_id=(
                "another-user" if case == "other-users-archive" else OWNER.user_id
            ),
            archive_digest=original_manifest,
        ),
    ]
    if case == "exact-owned-archive":
        files = [toml, extra]
    elif case == "reshaped-renamed":
        files = [toml, ref("other.txt", b"hello\n")]
    elif case == "reshaped-deleted":
        files = [toml]
    elif case == "reshaped-mode":
        files = [toml, ref("notes.txt", b"hello\n", executable=True)]
    elif case == "other-users-archive":
        files = [toml, extra]
    else:
        files = [toml, ref("notes.txt", b"changed\n")]

    db = UploadRows(*rows)
    store = MemoryUploads(db.log)
    owned = AsyncMock(return_value={toml.digest, extra.digest})
    monkeypatch.setattr(uploads, "_owned_digests", owned)
    monkeypatch.setattr(
        uploads,
        "org_refusal",
        AsyncMock(
            return_value=(
                "acme/demo belongs to another author: publish under an org of yours, "
                "or ask an owner of 'acme' to add you"
            )
        ),
    )

    request = UploadSessionCreate(task="acme/demo", files=files)
    if allowed:
        opened = await uploads.open_session(db, store, OWNER, request)
        assert opened.file_count == 2
        assert opened.needed_count == 0
        owned.assert_awaited_once_with(db, store, OWNER, "acme/demo")
    else:
        with pytest.raises(TaskOrgRefused, match="belongs to another author"):
            await uploads.open_session(db, store, OWNER, request)
        owned.assert_not_awaited()
        assert not db.added and not store.log


async def test_open_session_qualifies_bare_name_and_checks_own_org_read_only(
    monkeypatch, frozen
):
    """A bare task name checks the user's own org with claim=False and opens."""
    db = UploadRows(User(user_id=OWNER.user_id))
    store = MemoryUploads(db.log)
    owned = AsyncMock(return_value=set())
    org_check = AsyncMock(return_value=None)
    monkeypatch.setattr(uploads, "_owned_digests", owned)
    monkeypatch.setattr(uploads, "org_refusal", org_check)

    opened = await uploads.open_session(
        db, store, OWNER, UploadSessionCreate(task="demo", files=[ref()])
    )

    org_check.assert_awaited_once_with(
        db, OWNER.user_id, OWNER.user_id, "demo", claim=False
    )
    owned.assert_awaited_once_with(db, store, OWNER, f"{OWNER.user_id}/demo")
    assert opened.needed_count == 1
    assert [type(row).__name__ for row in db.added] == [
        "UploadSession",
        "UploadSessionFile",
    ]


@pytest.mark.parametrize(
    ("role", "has_org", "allowed"),
    [
        ("admin", True, True),
        ("admin", False, False),
        ("contributor", False, False),
    ],
)
async def test_open_session_uses_real_org_refusal_for_admin_and_missing_orgs(
    monkeypatch, frozen, role, has_org, allowed
):
    """Real `orgs.org_refusal(..., claim=False)` lets admins into existing orgs
    while refusing missing orgs for admins and contributors alike."""
    from ge_api.db.tables import Org
    from ge_api.services.bundles import TaskOrgRefused
    from ge_core.ports.identity import Principal, Role

    actor = Principal(user_id="u-actor", role=Role(role))
    store = MemoryUploads()
    owned = AsyncMock(return_value=set())
    monkeypatch.setattr(uploads, "_owned_digests", owned)

    class OrgCheckRows(UploadRows):
        """Extend UploadRows to answer `orgs.org_refusals`'s task/org/member reads."""

        async def scalars(self, statement):
            """Answer org existence and membership queries beside upload rows."""
            if "UNION" in str(statement):
                return Scalars([])
            if any(
                table.compare(Org.__table__) for table in statement.get_final_froms()
            ):
                return Scalars(["acme"] if has_org else [])
            return await super().scalars(statement)

        async def execute(self, statement):
            """Answer task-version queries empty and delegate session writes."""
            if isinstance(statement, sa.Select) and any(
                table.compare(Task.__table__) for table in statement.get_final_froms()
            ):
                return SimpleNamespace(tuples=lambda: iter(()))
            return await super().execute(statement)

    db = OrgCheckRows(
        User(user_id=actor.user_id, role=role),
        *([Org(name="acme", created_by="someone")] if has_org else []),
    )
    request = UploadSessionCreate(task="acme/demo", files=[ref()])
    if allowed:
        opened = await uploads.open_session(db, store, actor, request)
        assert opened.needed_count == 1
        assert [type(row).__name__ for row in db.added] == [
            "UploadSession",
            "UploadSessionFile",
        ]
    else:
        with pytest.raises(TaskOrgRefused, match="Org 'acme' does not exist"):
            await uploads.open_session(db, store, actor, request)
        owned.assert_not_awaited()
        assert not db.added


@pytest.mark.parametrize("failure", [False, True], ids=["clear-all", "partial-failure"])
async def test_clear_staged_visits_named_sessions(caplog, failure):
    """A failed clear leaves just that session's staging for the sweep."""
    store = MemoryUploads()
    first, second, other = UUID(int=1), UUID(int=2), UUID(int=3)
    names = [f"{sid.hex}-0" for sid in (first, second, other)]
    store.staged.update({name: ("v1", DATA) for name in names})
    if failure:
        store.fail_clear.add(first.hex + "-")
    await uploads._clear_staged(store, [first, second])
    assert set(store.staged) == ({names[0], names[2]} if failure else {names[2]})
    assert set(store.log) == {("clear", first.hex + "-"), ("clear", second.hex + "-")}
    assert ("left 1 ended uploads" in caplog.text) is failure


@pytest.mark.parametrize(
    "state",
    ["finalized", "missing", "not-needed", "signed", "api"],
    ids=["finalized", "missing", "not-needed", "signed", "api"],
)
async def test_needed_file_decisions(frozen, state):
    """Return the requested needed file only for an open API-backed upload."""
    row = upload_row(finalized_at=NOW if state == "finalized" else None)
    file = upload_file(row, ordinal=4, path="notes.txt", needed=state != "not-needed")
    decoy = upload_file(row, ordinal=5)
    db = UploadRows(row, decoy, *([] if state == "missing" else [file]))
    store = MemoryUploads()
    name = uploads.staged_name(row.session_id, 4)
    if state == "signed":
        store.signed[name, file.size] = "https://example.invalid/target"
    if state in ("finalized", "missing", "not-needed"):
        message = "finalized" if state == "finalized" else "needs no file 4"
        with pytest.raises(uploads.UploadSessionNotFound, match=message):
            await uploads.needed_file(db, store, OWNER, row.session_id, 4)
        assert not store.log
    elif state == "signed":
        with pytest.raises(uploads.UploadRefused, match="signed URL"):
            await uploads.needed_file(db, store, OWNER, row.session_id, 4)
    else:
        assert await uploads.needed_file(db, store, OWNER, row.session_id, 4) == (
            name,
            file.size,
        )
    if state != "finalized":
        assert row.last_active_at == NOW
        assert db.log[-1] == ("get", UploadSessionFile, (row.session_id, 4))
    if state in ("signed", "api"):
        assert store.log == [("target", name, file.size)]
    query = db.statements[0]
    assert query._for_update_arg is not None
    assert query.get_execution_options()["populate_existing"]


async def test_finalized_upload_does_not_issue_targets(frozen):
    """A finalized upload no longer has upload targets."""
    row = upload_row(finalized_at=NOW)
    db, store = UploadRows(row), MemoryUploads()
    with pytest.raises(uploads.UploadSessionNotFound, match="finalized"):
        await uploads.upload_targets(db, store, OWNER, row.session_id, start=0)
    assert not store.log and "commit" not in db.log


async def test_stream_activity_is_refreshed_at_interval(monkeypatch):
    """A chunk crossing the activity deadline updates just its own session."""
    row, other = upload_row(), upload_row(session_id=UUID(int=101))
    db = UploadRows(row, other)
    monotonic = Mock(side_effect=[0, 10, 120, 120, 121])
    monkeypatch.setattr(uploads, "time", SimpleNamespace(monotonic=monotonic))

    async def body():
        """Yield ordinary chunks without any real wait."""
        for value in (b"a", b"b", b"c"):
            yield value

    assert [
        chunk async for chunk in uploads.keeping_active(db, row.session_id, body())
    ] == [b"a", b"b", b"c"]
    assert row.last_active_at == NOW
    assert other.last_active_at == NOW - timedelta(minutes=1)
    assert db.log == [("activity", (row.session_id,)), "commit"]


@pytest.mark.parametrize("present", [False, True], ids=["absent", "present"])
async def test_close_session(frozen, present):
    """Close and clear only an existing open session."""
    row, other = upload_row(), upload_row(session_id=UUID(int=101))
    db = UploadRows(other, *([row] if present else []))
    store = MemoryUploads(db.log)
    first, second = (uploads.staged_name(item.session_id, 0) for item in (row, other))
    store.staged.update({first: ("v1", DATA), second: ("v2", DATA)})
    if present:
        await uploads.close_session(db, store, OWNER, row.session_id)
        assert db.rows == [other]
        assert db.log == [
            ("select", "UploadSession"),
            ("delete", (row.session_id,)),
            "commit",
            ("clear", row.session_id.hex + "-"),
        ]
        assert set(store.staged) == {second}
        assert store.log == [("clear", row.session_id.hex + "-")]
    else:
        with pytest.raises(uploads.UploadSessionNotFound, match="no open upload"):
            await uploads.close_session(db, store, OWNER, row.session_id)
        assert set(store.staged) == {first, second}
        assert not store.log
    lock = db.statements[0]._for_update_arg
    assert lock is not None and not lock.read and not lock.key_share


def version_and_gate():
    """Create the task and gate rows returned by a successful indexing call."""
    version = task("demo", archive_digest=digest_bytes(b"earlier archive"))
    gate = ValidityGateResult(
        task_id=version.task_id, digest=version.digest, schema_valid=True
    )
    return version, gate


@pytest.mark.parametrize(
    "state",
    ["absent", "gone-task", "gone-gate", "done"],
    ids=["absent", "gone-task", "gone-gate", "done"],
)
async def test_indexed_result(frozen, state):
    """Repeat finalize reconstructs its listed archive or reports a missing result."""
    version, gate = version_and_gate()
    row = upload_row(
        finalized_at=NOW, task_id=None if state == "gone-task" else version.task_id
    )
    file = upload_file(row, path="task.toml")
    extra = upload_file(upload_row(session_id=UUID(int=101)), path="notes.txt")
    db = UploadRows(
        extra,
        file,
        *([] if state == "absent" else [row, version]),
        *([gate] if state == "done" else []),
    )
    store = MemoryUploads()
    if state != "done":
        with pytest.raises(
            uploads.UploadSessionNotFound,
            match="no open upload" if state == "absent" else "task is gone",
        ):
            await uploads.finalize(
                db, store, OWNER, row.session_id, key_prefix="synthetic"
            )
    else:
        result = await uploads.finalize(
            db, store, OWNER, row.session_id, key_prefix="synthetic"
        )
        expected_archive = digest_bytes(
            encode_layer_manifest(
                [LayerEntry(file.path, file.digest, file.size, mode=REGULAR_MODE)]
            )
        )
        assert (
            result.task,
            result.gate,
            result.digest,
            result.archive_digest,
            result.size_bytes,
            result.created,
        ) == (version, gate, version.digest, expected_archive, file.size, False)
        assert result.archive_digest != version.archive_digest
    assert not store.log


@pytest.mark.parametrize("created", [True, False], ids=["created", "reused"])
async def test_task_finalize_records_manifest_and_result(monkeypatch, frozen, created):
    """Store the selected files, check the manifest, index, commit and drop staging."""
    row = upload_row()
    content = b"[task]\nname = 'demo'\n"
    first = upload_file(row, data=content)
    second = upload_file(row, ordinal=1, path="notes.txt", needed=False)
    extra = upload_file(upload_row(session_id=UUID(int=101)), path="other.txt")
    db = UploadRows(row, second, extra, first)
    store = MemoryUploads(db.log)
    name = uploads.staged_name(row.session_id, first.ordinal)
    store.staged[name] = ("v8", content)
    store.keep(DATA)
    version, gate = version_and_gate()
    prepared = SimpleNamespace()
    result = IngestResult(
        version,
        version.digest,
        version.archive_digest,
        len(content) + len(DATA),
        created,
        gate,
    )
    expected_entries = (
        LayerEntry("notes.txt", second.digest, second.size, mode=REGULAR_MODE),
        LayerEntry("task.toml", first.digest, first.size, mode=REGULAR_MODE),
    )
    checked = []

    async def check(storage, streamed, *, allow):
        """Require the actual stored benign manifest before indexing."""
        assert storage is store and allow == []
        assert streamed.entries == expected_entries
        assert streamed.unpacked_bytes == first.size + second.size
        assert not streamed.flagged
        assert (
            decode_layer_manifest(store.objects[streamed.manifest.digest])
            == expected_entries
        )
        checked.append(streamed.manifest.digest)

    async def prepare(storage, digest, *, unpacked_bytes, uploader_id):
        """Require the checked manifest and listed size."""
        assert storage is store and checked == [digest]
        assert uploader_id == OWNER.user_id
        assert unpacked_bytes == first.size + second.size
        prepared.archive_digest = digest
        return prepared

    index = AsyncMock(return_value=result)
    follow = AsyncMock()
    record = AsyncMock()
    monkeypatch.setattr(uploads, "check_upload_secrets", check)
    monkeypatch.setattr(uploads, "prepare_stored_bundle", prepare)
    monkeypatch.setattr(uploads, "index_prepared_bundle", index)
    monkeypatch.setattr(uploads, "follow_pushed_version", follow)
    monkeypatch.setattr(uploads, "record_upload", record)
    got = await uploads.finalize(
        db, store, OWNER, row.session_id, key_prefix="synthetic"
    )
    assert got is result
    index.assert_awaited_once_with(db, OWNER, prepared)
    if created:
        follow.assert_awaited_once_with(db, OWNER, version)
    else:
        follow.assert_not_awaited()
    assert (row.task_id, row.finalized_at) == (version.task_id, NOW)
    record.assert_awaited_once_with(
        db,
        OWNER.user_id,
        uploads.LocalTransfer.TASK_PUSH,
        version.task_id,
        len(content),
        upload_id=row.session_id,
    )
    assert db.log[-2:] == ["commit", ("drop", name, "v8")]
    assert not store.staged
    assert store.log[-1] == ("drop", name, "v8")
    assert ("publish", name, "v8", first.digest) in store.log
    assert ("put", checked[0], CONTENT_TYPE) in store.log


@pytest.mark.parametrize(
    "state", ["already-finalized", "refused"], ids=["already-finalized", "refused"]
)
async def test_finalize_rechecks_locked_session(monkeypatch, frozen, state):
    """A completed task returns its result; a refused open ends with cleanup."""
    row = upload_row()
    version, gate = version_and_gate()
    file = upload_file(row)
    db = UploadRows(row, version, gate, file)
    store = MemoryUploads()
    name = uploads.staged_name(row.session_id, 0)
    store.staged[name] = ("v1", DATA)
    original = uploads._owned_session

    async def locked(session, principal, identity):
        """Simulate a completion between the ordinary peek and row lock."""
        selected = await original(session, principal, identity)
        if state == "already-finalized":
            selected.finalized_at, selected.task_id = NOW, version.task_id
        return selected

    monkeypatch.setattr(uploads, "_owned_session", locked)
    fail = AsyncMock(side_effect=uploads.UploadRefused("ordinary validation failed"))
    monkeypatch.setattr(uploads, "_finalize", fail)
    if state == "already-finalized":
        result = await uploads.finalize(
            db, store, OWNER, row.session_id, key_prefix="synthetic"
        )
        assert result.task is version and not result.created
        fail.assert_not_awaited()
        assert db.rows[0] is row
    else:
        with pytest.raises(uploads.UploadRefused, match="ordinary validation failed"):
            await uploads.finalize(
                db, store, OWNER, row.session_id, key_prefix="synthetic"
            )
        fail.assert_awaited_once_with(db, store, OWNER, row, "synthetic")
        assert db.log[-3:] == ["rollback", ("delete", (row.session_id,)), "commit"]
        assert row not in db.rows and not store.staged
        assert store.log[-1] == ("clear", row.session_id.hex + "-")


def test_group_small_files_around_large_files(monkeypatch):
    """A large file is alone and small files stay ordered in bounded groups."""
    monkeypatch.setattr(uploads, "_SMALL_FILE_BYTES", 10)
    monkeypatch.setattr(uploads, "_READ_TOGETHER", 2)
    row = upload_row()
    files = [
        upload_file(row, ordinal=i, size=size)
        for i, size in enumerate([1, 11, 2, 10, 3, 12, 1])
    ]
    assert list(uploads._batches(files)) == [
        [files[0]],
        [files[1]],
        [files[2], files[3]],
        [files[4]],
        [files[5]],
        [files[6]],
    ]


@pytest.mark.parametrize("needed", [True, False], ids=["staged", "held"])
def test_missing_file_reports_origin(needed):
    """A missing staged or previously held object reports the listed file."""
    file = upload_file(upload_row(), path="notes.txt", needed=needed)
    with pytest.raises(
        uploads.UploadNotSent, match="was not uploaded" if needed else "earlier version"
    ) as exc:
        uploads._open(MemoryUploads(), file, "missing")
    assert "notes.txt" in str(exc.value)
    assert isinstance(exc.value.__cause__, FileNotFoundError)


@pytest.mark.parametrize(
    "case",
    ["corrupt", "staged-gone", "held-gone"],
    ids=["corrupt", "staged-gone", "held-gone"],
)
def test_read_error_translation(case):
    """Translate a preclassified storage read exception without losing its cause."""
    file = upload_file(upload_row(), path="notes.txt", needed=case != "held-gone")
    error = (
        CorruptObject("bad content")
        if case == "corrupt"
        else FileNotFoundError("unavailable")
    )
    expected = uploads.UploadNotSent if case == "held-gone" else uploads.UploadRefused
    text = {
        "corrupt": "stored bytes differ",
        "staged-gone": "upload changed",
        "held-gone": "earlier version",
    }[case]
    with pytest.raises(expected, match=text) as exc, uploads._read_errors(file):
        raise error
    assert exc.value.__cause__ is error
    assert "notes.txt" in str(exc.value)


@pytest.mark.parametrize(
    "case", ["published", "changed", "held"], ids=["published", "changed", "held"]
)
async def test_publish_tracks_exact_read_version(case):
    """A read-back publishes only its own staging version and records its digest."""
    row = upload_row()
    file = upload_file(row, needed=case != "held")
    store = MemoryUploads()
    name = uploads.staged_name(row.session_id, 0)
    if case == "held":
        store.keep(DATA)
    else:
        store.staged[name] = ("v1", DATA)
    read = uploads._ReadBack(
        base64.b64encode(hashlib.md5(DATA, usedforsecurity=False).digest()).decode(),
        False,
        None if case == "held" else "v1",
    )
    published = set()
    if case == "held":
        assert await uploads._publish(store, file, name, read, published) is None
        assert not published and not store.log and not store.staged
        assert store.objects == {file.digest: DATA}
    elif case == "changed":
        store.staged[name] = ("v2", DATA)
        with pytest.raises(uploads.UploadRefused, match="upload changed"):
            await uploads._publish(store, file, name, read, published)
        assert not published and not store.objects
    else:
        await uploads._publish(store, file, name, read, published)
        assert published == {file.digest}
        assert store.objects == {file.digest: DATA}
        assert store.log == [("publish", name, "v1", file.digest)]


async def test_drop_staged_keeps_failed_copy(caplog, monkeypatch):
    """Delete the requested versions; report only actual failed drops."""
    monkeypatch.setattr(uploads, "_DROP_BATCH", 1)
    store = MemoryUploads()
    store.staged.update({"a": ("v1", DATA), "b": ("v2", DATA), "c": ("v3", DATA)})
    store.fail_drop.add("a")
    await uploads._drop_staged(store, {"a": "v1", "b": "v2", "c": "earlier"})
    assert set(store.staged) == {"a", "c"}
    assert store.log == [
        ("drop", "a", "v1"),
        ("drop", "b", "v2"),
        ("drop", "c", "earlier"),
    ]
    assert "left 1 staged upload files" in caplog.text


@pytest.mark.parametrize(
    ("name", "qualified"),
    [("fixture/compose", "fixture/compose"), ("compose", "owner-1/compose")],
)
async def test_team_finalize_retry_returns_the_prepared_manifest(
    monkeypatch, frozen, bundle_storage, name, qualified
):
    """A lost response must not turn the original upload into the download receipt."""
    row = upload_row()
    version, gate = version_and_gate()
    contents = {
        "task.toml": (
            f'[task]\nname="{name}"\n'
            '[[metadata.team.plugins]]\nsource="team/plugins/sample"\n'
        ).encode(),
        "instruction.md": b"Do the thing.\n",
        "environment/Dockerfile": b"FROM scratch\n",
        "team/plugins/sample/a": b"first",
    }
    files = []
    for index, (path, data) in enumerate(contents.items()):
        files.append(upload_file(row, ordinal=index, path=path, data=data))
        await bundle_storage.put_staged(
            uploads.staged_name(row.session_id, index), io.BytesIO(data), size=len(data)
        )
    db = UploadRows(row, version, gate, *files)

    async def index_task(session, principal, prepared):
        """Return the task identity and the upload's own prepared archive."""
        assert prepared.metadata.qualified_name == qualified
        version.digest = prepared.digest
        return IngestResult(
            version,
            version.digest,
            prepared.archive_digest,
            prepared.stored.size_bytes,
            False,
            gate,
        )

    monkeypatch.setattr(uploads, "index_prepared_bundle", index_task)
    record = AsyncMock()
    monkeypatch.setattr(uploads, "record_upload", record)
    first = await uploads.finalize(
        db, bundle_storage, OWNER, row.session_id, key_prefix="synthetic"
    )
    again = await uploads.finalize(
        db, bundle_storage, OWNER, row.session_id, key_prefix="synthetic"
    )
    assert first.size_bytes > sum(map(len, contents.values()))
    assert again.archive_digest == first.archive_digest
    assert again.size_bytes == first.size_bytes
    assert record.await_count == 1
    assert record.await_args.args[4] == sum(map(len, contents.values()))


async def test_history_reuses_first_staged_content(monkeypatch):
    """Two trial paths share one staged blob and both reach history projection."""
    from ge_api.services import task_history

    version, gate = version_and_gate()
    row = upload_row(history_task_id=version.task_id)
    first = upload_file(row, path="jobs/job/a/result.json", data=b"{}")
    other = upload_file(
        row, ordinal=1, path="jobs/job/b/result.json", data=b"{}", needed=False
    )
    db = UploadRows(row, version, gate, first, other)
    store = MemoryUploads()
    store.staged[uploads.staged_name(row.session_id, 0)] = ("v1", b"{}")
    project = AsyncMock(return_value={"imported": 2})
    monkeypatch.setattr(task_history, "import_history", project)
    monkeypatch.setattr(uploads, "_history_target", AsyncMock(return_value=version))
    await uploads._finalize(db, store, OWNER, row, "synthetic")
    assert store.objects == {first.digest: b"{}"}
    assert not any(event[0] == "read" for event in store.log)
    assert [e.path for e in project.await_args.args[-1] if e.digest] == [
        first.path,
        other.path,
    ]


@pytest.mark.parametrize(
    "template_first,held", [(False, False), (True, False), (False, True)]
)
@pytest.mark.parametrize(
    "name,data",
    [
        (".env.example", b"API_KEY=violet-maple-41"),
        (".npmrc", b"//registry.example.org/:_authToken=violet-maple-41"),
    ],
)
async def test_history_scans_each_sensitive_alias(
    monkeypatch, template_first, held, name, data
):
    """A stored or staged file needs the verdict for each name, in either order."""
    from ge_api.services import task_history
    from ge_api.services.upload_secrets import SecretsRefused

    version, gate = version_and_gate()
    row = upload_row(history_task_id=version.task_id, task_name=None)
    template = f"jobs/job/t/workspace/{name}"
    plain = "jobs/job/t/artifacts/copy.txt"
    paths = [template, plain] if template_first else [plain, template]
    store = MemoryUploads()
    marker = upload_file(row, path="jobs/job/t/result.json", data=b"{}")
    store.staged[uploads.staged_name(row.session_id, 0)] = ("v0", b"{}")
    if held:
        store.keep(data)
    else:
        store.staged[uploads.staged_name(row.session_id, 1)] = ("v1", data)
    files = [
        upload_file(row, ordinal=i, path=path, data=data, needed=i == 1 and not held)
        for i, path in enumerate(paths, 1)
    ]
    project = AsyncMock(return_value={"imported": 1})
    monkeypatch.setattr(task_history, "import_history", project)
    monkeypatch.setattr(uploads, "_history_target", AsyncMock(return_value=version))
    with pytest.raises(SecretsRefused) as error:
        await uploads._finalize(
            UploadRows(row, version, gate, marker, *files),
            store,
            OWNER,
            row,
            "synthetic",
        )
    assert template in str(error.value)
    assert plain not in str(error.value)
    project.assert_not_awaited()
