"""Live workflow batches: numbering, crash recovery, masking, ends and who may send."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from google.api_core.exceptions import Forbidden, NotFound
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql.dml import Insert

from ge_api import deps
from ge_api.db.tables import TraceRun, TraceSession
from ge_api.main import _validation_error_without_echo
from ge_api.routers import workflows
from ge_api.services import trace_ingest
from ge_api.services.live_changes import readable_subjects
from ge_api.services.trace_ingest import (
    BatchRefused,
    RunEnd,
    RunNotFound,
    SessionBatch,
    WorkflowGone,
    run_folder,
)
from ge_core.config import Settings, StorageBackend
from ge_core.gcp_batch.objects import GcsNamedObjectStore, LocalNamedObjectStore
from ge_core.live_relay import (
    _BATCH_NAME,
    LiveRelayReader,
    workflow_batch_name,
    workflow_run_prefix,
)
from ge_core.live_trajectory import LiveStepBatch
from ge_core.ports.identity import Principal, Role

WORKFLOW = UUID(int=1)
OWNER = "owner"
KEY = "ge-sk-abc123.secret"
CREDENTIAL = "sk-ant-api03-" + "A1b2C3d4" * 11 + "-abcdefAA"


class Database:
    """One workflow's rows in memory, answering the service's statements by table."""

    def __init__(self) -> None:
        """Start with an empty workflow and no open connection."""
        self.exists = True
        self.run: TraceRun | None = None
        self.taken_folder: str | None = None
        self.session: TraceSession | None = None
        self.subjects: list[str] = []
        self.uploads: list[int] = []
        self.open = 0

    @asynccontextmanager
    async def __call__(self):
        """Lend a session and count it as open until it is given back."""
        self.open += 1
        try:
            yield self
        finally:
            self.open -= 1

    @asynccontextmanager
    async def begin(self):
        """A transaction: the statements act at once, so there is nothing to do."""
        yield self

    begin_nested = begin

    async def flush(self) -> None:
        """Rows are the live objects, so a flush changes nothing."""

    async def execute(self, statement: Any) -> Any:
        """Record a notice, or answer the one-query read of where a batch belongs."""
        compiled = statement.compile(dialect=postgresql.dialect())
        if "pg_notify" in str(compiled):
            for value in compiled.params.values():
                self.subjects.extend(value if isinstance(value, list) else [])
            return None
        run = self._run(compiled.params)
        one = self.session if run else None
        row = (
            OWNER,
            run and run.run_id,
            run and run.folder,
            one and one.session_id,
            one and one.last_batch,
            one and one.step_count,
        )
        return SimpleNamespace(one_or_none=lambda: row if self.exists else None)

    def _run(self, params: dict[str, Any]) -> TraceRun | None:
        """The run, unless the statement asks for one in another lane."""
        lanes = [value for key, value in params.items() if key.startswith("lane")]
        return None if self.run and lanes and self.run.lane not in lanes else self.run

    async def scalar(self, statement: Any) -> Any:
        """Insert a missing row, or return the row or column a select names."""
        if isinstance(statement, Insert):
            compiled = statement.compile(dialect=postgresql.dialect())
            values = dict(compiled.params)
            if statement.table.name == "trace_runs":
                if values["folder"] == self.taken_folder:
                    if "ON CONFLICT DO NOTHING" not in str(compiled):
                        raise IntegrityError(None, None, Exception("folder is taken"))
                    return None
                if self.run is not None:
                    return None
                self.run = TraceRun(**values)
                return self.run.run_id
            if self.session is not None:
                return None
            self.session = TraceSession(
                **values, last_batch=0, step_count=0, byte_count=0
            )
            return self.session.session_id
        wanted = statement.column_descriptions[0]
        if wanted["entity"] is TraceRun:
            run = self._run(statement.compile(dialect=postgresql.dialect()).params)
            whole = wanted["name"] == "TraceRun"
            return run if whole or run is None else run.run_id
        if wanted["entity"] is TraceSession:
            return self.session
        return OWNER if self.exists else None

    async def scalars(self, _statement: Any) -> list[TraceSession]:
        """The run's sessions."""
        return [self.session] if self.session is not None else []


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Database:
    """A workflow with no runs, whose recorded upload volume is kept."""
    database = Database()

    async def record(_session, _user, _transfer, _subject, n_bytes, **_kwargs) -> None:
        """Keep the bytes one upload event would record."""
        database.uploads.append(n_bytes)

    async def folder(session: Database, folder_id: UUID) -> None:
        """Name the runs-list notice without the reader query behind it."""
        session.subjects.append(f"trace_folder:{folder_id}")

    monkeypatch.setattr(trace_ingest, "record_upload", record)
    monkeypatch.setattr("ge_api.services.live_changes.notify_trace_folder", folder)
    return database


@pytest.fixture
def store(tmp_path: Path) -> LocalNamedObjectStore:
    """The local batch store."""
    return LocalNamedObjectStore(tmp_path)


def _batch(number: int, *step_ids: int, text: str = "hi", **more: Any) -> SessionBatch:
    """Batch *number* of the one test session, holding *step_ids*."""
    steps = [{"step_id": i, "source": "agent", "message": text} for i in step_ids]
    return SessionBatch(
        run="r", cli="claude-code", session="s", batch=number, steps=steps, **more
    )


async def _add(database: Database, store: Any, batch: SessionBatch) -> Any:
    """Send *batch* as a request of 100 bytes."""
    return await trace_ingest.add_batch(
        database,  # type: ignore[arg-type]
        store,
        WORKFLOW,
        batch,
        n_bytes=100,
    )


def _live(database: Database) -> str:
    """The reader's prefix for the one run, from its own row."""
    run = database.run
    assert run is not None
    return f"{workflow_run_prefix(OWNER, WORKFLOW, run.lane, run.folder)}live/"


async def _names(store: LocalNamedObjectStore) -> list[str]:
    """Every stored batch's file name."""
    return [name.rsplit("/", 1)[-1] async for name in store.names("")]


async def test_a_crash_before_the_row_takes_steps_from_the_stored_object(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """The retry holds a third step the stored object lacks: a row that counted it
    would make the sender skip a step no reader ever gets."""
    await _add(database, store, _batch(1, 1, 2))
    assert database.session is not None
    database.session.last_batch = database.session.step_count = 0
    database.session.byte_count = 0

    receipt = await _add(database, store, _batch(1, 1, 2, 3))

    assert (receipt.stored, receipt.last_batch, receipt.last_step_id) == (False, 1, 2)
    assert database.session.step_count == 2
    assert database.session.byte_count == 100


async def test_batches_read_back_through_the_live_reader(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """An empty first batch, then steps, come back whole and in order."""
    await _add(database, store, _batch(1))
    await _add(database, store, _batch(2, 1, 2))
    receipt = await _add(database, store, _batch(3, 3))

    reader = LiveRelayReader(store, prefix=_live(database))
    steps, reached = await reader.steps(
        str(receipt.session_id), after_sequence=0, after_step=0
    )

    assert [step["step_id"] for step in steps] == [1, 2, 3]
    assert reached == 3


async def test_a_batch_lands_in_its_lane_and_dated_run_folder(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """The layout rex-agent-teams saves runs in, which the finished logs join."""
    batch = _batch(1, 1, lane="mac", parent_session="0b0f6f0e-77aa")
    receipt = await _add(database, store, batch)

    assert database.run is not None
    folder = f"{database.run.started_at:%Y-%m-%d-%H%M%S}-0b0f6f0e"
    assert [name async for name in store.names("")] == [
        f"users/{OWNER}/workflows/{WORKFLOW}/mac/{folder}/live/"
        f"{receipt.session_id}/batches/00000001.jsonl"
    ]


@pytest.mark.parametrize(
    ("lead", "ending"),
    [
        ("0b0f6f0e-77aa-4c1d", "0b0f6f0e"),
        ("lead", "lead"),
        ("../../etc", "00000000"),
        ("0b0f6f0e-77/aa", "00000000"),
        ("séance-1", "00000000"),
        (None, "00000000"),
    ],
)
def test_a_run_folder_is_its_utc_start_and_its_lead_session(
    lead: str | None, ending: str
) -> None:
    """An id that is missing or not plain gives way to the run's own."""
    start = datetime(2026, 12, 23, 1, 2, 3, tzinfo=timezone(timedelta(hours=2)))

    assert run_folder(start, UUID(int=9), lead) == f"2026-12-22-230203-{ending}"


async def test_a_run_whose_folder_is_taken_is_named_by_its_own_id(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two runs one session starts within a second must not share a folder, nor may
    the second be refused for ever."""
    now = datetime(2026, 12, 22, 1, 2, 3, tzinfo=UTC)
    monkeypatch.setattr(
        trace_ingest, "datetime", SimpleNamespace(now=lambda _zone: now)
    )
    database.taken_folder = "2026-12-22-010203-s"

    receipt = await _add(database, store, _batch(1, 1))

    assert database.run is not None
    assert database.run.folder == f"2026-12-22-010203-{str(receipt.run_id)[:8]}"


async def test_one_run_name_in_two_lanes_is_two_runs(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A batch or an end for one lane must not reach the other lane's run."""
    await _add(database, store, _batch(1, 1, lane="mac"))

    with pytest.raises(BatchRefused) as refused:
        await _add(database, store, _batch(2, 2, lane="server"))
    with pytest.raises(RunNotFound):
        await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]
    ended = await trace_ingest.end_run(database, WORKFLOW, "r", lane="mac")  # type: ignore[arg-type]

    assert (refused.value.last_batch, refused.value.last_step_id) == (0, 0)
    assert database.run is not None and ended.run_id == database.run.run_id


def test_a_sender_that_names_no_lane_uses_the_default_one() -> None:
    """A batch and an end must agree, or the end would miss the run."""
    assert _batch(1).lane == RunEnd(run="r").lane == "default"


@pytest.mark.parametrize(
    "lane", [".", "..", "a/b", "/a", "a\\b", "a\nb", " ", "é" * 128]
)
def test_a_lane_that_is_not_one_folder_is_invalid(lane: str) -> None:
    """A lane is a folder of the stored path, so it may not climb out or nest."""
    with pytest.raises(ValidationError):
        _batch(1, lane=lane)
    with pytest.raises(ValidationError):
        RunEnd(run="r", lane=lane)


async def test_a_repeated_batch_changes_nothing(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A repeat, even one asking to reopen, stores, counts and announces nothing."""
    await _add(database, store, _batch(1, 1))
    await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]
    database.subjects.clear()

    receipt = await _add(database, store, _batch(1, 1, 2, reopen=True))

    assert (receipt.stored, receipt.last_step_id) == (False, 1)
    assert database.session is not None and database.session.byte_count == 100
    assert database.session.ended_at is not None
    assert database.subjects == []


@pytest.mark.parametrize(
    ("batch", "code"), [(_batch(3, 2), "batch_gap"), (_batch(2, 3), "step_gap")]
)
async def test_a_gap_is_refused_with_the_counters_to_resume_from(
    database: Database, store: LocalNamedObjectStore, batch: SessionBatch, code: str
) -> None:
    """A later batch must not be stored: the reader would pass over the hole."""
    await _add(database, store, _batch(1, 1))

    with pytest.raises(BatchRefused) as refused:
        await _add(database, store, batch)

    held = (refused.value.code, refused.value.last_batch, refused.value.last_step_id)
    assert held == (code, 1, 1)
    assert await _names(store) == ["00000001.jsonl"]


async def test_an_unseen_session_that_skips_ahead_creates_nothing(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """Batch 2 of a session the server never saw makes no run and no session."""
    with pytest.raises(BatchRefused) as refused:
        await _add(database, store, _batch(2, 1))

    assert (refused.value.last_batch, refused.value.last_step_id) == (0, 0)
    assert database.run is None and database.session is None


async def test_the_server_masks_what_the_sender_missed(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A credential in a step never reaches the stored bytes."""
    receipt = await _add(database, store, _batch(1, 1, text=f"key {CREDENTIAL} end"))

    prefix = _live(database)
    stored = await store.read(f"{prefix}{receipt.session_id}/batches/00000001.jsonl")
    assert CREDENTIAL.encode() not in stored
    assert LiveStepBatch.model_validate_json(stored).steps[0]["message"] != ""


async def test_no_connection_is_held_during_the_object_write(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow bucket must not drain the database pool every page shares."""
    held: list[int] = []
    write = store.write_new

    async def watched(name: str, data: bytes) -> bool:
        """Note the open connections, then write."""
        held.append(database.open)
        return await write(name, data)

    monkeypatch.setattr(store, "write_new", watched)
    await _add(database, store, _batch(1, 1))

    assert held == [0]


async def test_a_workflow_deleted_during_the_write_leaves_no_object(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deletion has already swept the prefix, so this write cleans up itself."""
    write = store.write_new

    async def deleting(name: str, data: bytes) -> bool:
        """Write, while another request deletes the workflow and its rows."""
        wrote = await write(name, data)
        database.exists, database.run, database.session = False, None, None
        return wrote

    monkeypatch.setattr(store, "write_new", deleting)
    with pytest.raises(WorkflowGone):
        await _add(database, store, _batch(1, 1))

    assert await _names(store) == []


async def test_an_object_swept_with_its_workflow_is_a_deleted_workflow(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a deletion removes a stored batch, so its loss is a 403 and not a 500."""

    async def taken(_name: str, _data: bytes) -> bool:
        """Another sender's object held the name, and is gone before it is read."""
        return False

    monkeypatch.setattr(store, "write_new", taken)
    with pytest.raises(WorkflowGone):
        await _add(database, store, _batch(1, 1))


async def test_a_batch_another_request_recorded_first_is_not_counted_twice(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two requests with one number: the later one leaves the row as it found it."""
    write = store.write_new

    async def beaten(name: str, data: bytes) -> bool:
        """Write, while the other request moves the row on to the same batch."""
        wrote = await write(name, data)
        assert database.session is not None
        database.session.last_batch = database.session.step_count = 1
        database.session.byte_count = 100
        database.subjects.clear()
        return wrote

    monkeypatch.setattr(store, "write_new", beaten)
    receipt = await _add(database, store, _batch(1, 1))

    assert (receipt.stored, receipt.last_batch, receipt.last_step_id) == (False, 1, 1)
    assert database.session is not None and database.session.byte_count == 100
    assert database.subjects == []


async def test_ending_one_session_leaves_its_run_open(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """Other seats may still be sending to the run, and the runs list need not know."""
    await _add(database, store, _batch(1, 1))
    database.subjects.clear()

    await trace_ingest.end_run(
        database,  # type: ignore[arg-type]
        WORKFLOW,
        "r",
        cli="claude-code",
        cli_session_id="s",
    )

    assert database.session is not None and database.session.ended_at is not None
    assert database.run is not None and database.run.ended_at is None
    assert f"trace_folder:{WORKFLOW}" not in database.subjects


@pytest.mark.parametrize("may_read", [True, False])
async def test_a_runs_notice_follows_the_right_to_read_its_workflow(
    monkeypatch: pytest.MonkeyPatch, may_read: bool
) -> None:
    """A run's id alone must not let a stranger hear when its agents work."""
    run_id = UUID(int=7)

    async def readable(_session, _principal, folder_ids: set[UUID]) -> set[UUID]:
        """The folder rule, for a viewer who may or may not read this workflow."""
        return folder_ids & ({WORKFLOW} if may_read else set())

    monkeypatch.setattr("ge_api.services.traces.readable_trace_folders", readable)
    session = AsyncMock()
    session.execute.return_value = [(run_id, WORKFLOW)]
    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)

    heard = await readable_subjects(session, viewer, [f"trace_run:{run_id}"])

    assert heard == ({f"trace_run:{run_id}"} if may_read else set())


async def test_ending_twice_keeps_the_first_time_and_records_volume_once(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """The second end is a harmless repeat, and wakes nobody."""
    await _add(database, store, _batch(1, 1))
    await _add(database, store, _batch(2, 2))
    database.subjects.clear()

    first = await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]
    told = list(database.subjects)
    second = await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]

    assert second.ended_at == first.ended_at
    assert database.uploads == [200]
    assert database.session is not None and database.subjects == told
    assert told == [
        f"trace_run:{first.run_id}",
        f"trace_session:{database.session.session_id}",
        f"trace_folder:{WORKFLOW}",
    ]


@pytest.mark.parametrize("reopen", [False, True])
async def test_only_a_reopening_batch_clears_the_end(
    database: Database, store: LocalNamedObjectStore, reopen: bool
) -> None:
    """A late batch is kept under an ended run; a resumed session opens it again."""
    await _add(database, store, _batch(1, 1))
    await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]
    database.subjects.clear()

    receipt = await _add(database, store, _batch(2, reopen=reopen))

    assert receipt.stored and database.run is not None and database.session is not None
    assert (database.run.ended_at is None) is reopen
    assert (database.session.ended_at is None) is reopen
    assert (f"trace_folder:{WORKFLOW}" in database.subjects) is reopen


@pytest.mark.parametrize(
    "change",
    [
        {"run": " "},
        {"run": "a\x00b"},
        {"seat": "a\nb"},
        {"run": "é" * 1301},
        {"cli": "c" * 1301, "session": "s" * 1300},
        {"lane": "l" * 101, "run": "r" * 2500},
        {"steps": [{"step_id": 1}, {"step_id": 3}]},
        {"steps": [{"message": "no id"}]},
        {"steps": [{"step_id": True}]},
        {"batch": 0},
        {"device": 7},
    ],
)
def test_a_batch_the_database_or_reader_cannot_take_is_invalid(change: dict) -> None:
    """Each would be a 500 the sender retries for ever, or a hole in the stream."""
    good = {"run": "r", "cli": "c", "session": "s", "batch": 1, "steps": []}
    SessionBatch.model_validate(good)
    with pytest.raises(ValidationError):
        SessionBatch.model_validate(good | change)


@pytest.fixture
def client(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> httpx.AsyncClient:
    """The two routes, signed in as the owner, whose key opens only WORKFLOW."""
    app = FastAPI()
    app.include_router(workflows.router)
    app.add_exception_handler(RequestValidationError, _validation_error_without_echo)
    app.state.sessionmaker = database
    app.state.services = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-")),
        runner=None,
        runners={},
    )

    async def opens(_session, _key, _key_prefix, workflow_id: UUID) -> str | None:
        """The key's mapping: this workflow and no other."""
        return "abc123" if workflow_id == WORKFLOW else None

    async def session():
        """Lend the request its session."""
        yield database

    monkeypatch.setattr(workflows, "key_opens_workflow", opens)
    app.dependency_overrides[deps.get_current_user] = lambda: Principal(
        user_id=OWNER, role=Role.CONTRIBUTOR
    )
    app.dependency_overrides[deps.get_workflow_trace_store] = lambda: store
    app.dependency_overrides[deps.get_session] = session
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://api")


async def test_another_workflows_key_is_refused_before_the_body_is_read(
    client: httpx.AsyncClient, database: Database
) -> None:
    """The refusal costs no parsing, and neither route writes a row."""
    read: list[bytes] = []

    async def body():
        """A body that notes when the route asks for it."""
        read.append(b"{}")
        yield b"{}"

    headers = {"Authorization": f"Bearer {KEY}"}
    other = f"/workflows/{UUID(int=2)}"
    sent = await client.post(f"{other}/batches", content=body(), headers=headers)
    ended = await client.post(f"{other}/end", json={"run": "r"}, headers=headers)

    assert (sent.status_code, ended.status_code) == (403, 403)
    assert read == [] and database.run is None


async def test_a_signed_in_browser_may_end_but_not_send(
    client: httpx.AsyncClient, database: Database, store: LocalNamedObjectStore
) -> None:
    """The End run button works for the owner alone; steps come only from a key."""
    await _add(database, store, _batch(1, 1, lane="mac"))
    batch, end = _batch(2, 2, lane="mac").model_dump(), {"run": "r", "lane": "mac"}

    sent = await client.post(f"/workflows/{WORKFLOW}/batches", json=batch)
    ended = await client.post(f"/workflows/{WORKFLOW}/end", json=end)
    client._transport.app.dependency_overrides[deps.get_current_user] = lambda: (  # type: ignore[attr-defined]
        Principal(user_id="sharee", role=Role.CONTRIBUTOR)
    )
    refused = await client.post(f"/workflows/{WORKFLOW}/end", json=end)

    assert (sent.status_code, ended.status_code, refused.status_code) == (403, 200, 404)


async def test_the_batch_route_answers_a_sender_it_can_resume(
    client: httpx.AsyncClient,
) -> None:
    """The stored, gap and malformed answers a sender decides its next step from."""
    url = f"/workflows/{WORKFLOW}/batches"
    headers = {"Authorization": f"Bearer {KEY}"}

    good = await client.post(url, json=_batch(1, 1).model_dump(), headers=headers)
    gap = await client.post(url, json=_batch(5, 2).model_dump(), headers=headers)
    broken = await client.post(url, content=b"\xff{", headers=headers)

    assert good.status_code == 200 and good.json()["stored"] is True
    assert gap.status_code == 409
    detail = gap.json()["detail"]
    assert detail.pop("message")
    assert detail == {"code": "batch_gap", "last_batch": 1, "last_step_id": 1}
    assert broken.status_code == 422


async def test_a_batch_masking_makes_too_large_to_read_is_refused(
    client: httpx.AsyncClient,
    database: Database,
    store: LocalNamedObjectStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader stops for good at an object over its limit, so none is stored."""
    batch = _batch(1, 1)
    size = len(trace_ingest._stored_form(batch, 0)[1])
    url, headers = f"/workflows/{WORKFLOW}/batches", {"Authorization": f"Bearer {KEY}"}

    monkeypatch.setattr(trace_ingest, "MAX_LIVE_STREAM_BYTES", size - 1)
    over = await client.post(url, json=batch.model_dump(), headers=headers)
    held = (database.run, await _names(store))
    monkeypatch.setattr(trace_ingest, "MAX_LIVE_STREAM_BYTES", size)
    fits = await client.post(url, json=batch.model_dump(), headers=headers)

    assert (over.status_code, held) == (413, (None, []))
    assert fits.status_code == 200


@pytest.mark.parametrize("backend", list(StorageBackend))
async def test_the_storage_backend_alone_picks_where_batches_go(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: StorageBackend
) -> None:
    """A local app with a bucket configured still writes no batch to the cloud, and a
    cloud app writes none to the CAS bucket, which the Batch runner account reads."""
    settings = Settings(
        data_dir=tmp_path,
        storage={
            "backend": backend,
            "bucket": "cas",
            "project": "p",
            "signing_service_account": "signer",
        },
    )
    opened: list[str] = []

    def cloud(bucket: str, **_options: object) -> LocalNamedObjectStore:
        """Record the bucket a cloud store was asked for."""
        opened.append(bucket)
        return LocalNamedObjectStore(tmp_path / "cloud")

    monkeypatch.setattr(deps, "GcsNamedObjectStore", cloud)

    await deps.build_workflow_trace_store(settings).write_new("a", b"1")

    in_cloud = backend is StorageBackend.GCS
    assert opened == (["p-workflow-traces"] if in_cloud else [])
    assert (tmp_path / "workflow-traces" / "a").exists() is not in_cloud


@pytest.mark.parametrize("outage", [NotFound("no bucket"), Forbidden("no access")])
async def test_a_batch_waits_out_a_missing_or_refused_bucket(
    client: httpx.AsyncClient,
    database: Database,
    store: LocalNamedObjectStore,
    outage: Exception,
) -> None:
    """The sender gets a 503 it retries, the batch goes nowhere else, and the same batch
    is stored once the bucket answers."""
    cloud = MagicMock()
    upload = cloud.bucket.return_value.blob.return_value.upload_from_string
    upload.side_effect = outage
    refused = GcsNamedObjectStore("p-workflow-traces", project="p", client=cloud)
    overrides = client._transport.app.dependency_overrides  # type: ignore[attr-defined]
    url, headers = f"/workflows/{WORKFLOW}/batches", {"Authorization": f"Bearer {KEY}"}

    overrides[deps.get_workflow_trace_store] = lambda: refused
    down = await client.post(url, json=_batch(1, 1).model_dump(), headers=headers)
    assert database.session is not None
    held = (database.session.last_batch, await _names(store))
    overrides[deps.get_workflow_trace_store] = lambda: store
    again = await client.post(url, json=_batch(1, 1).model_dump(), headers=headers)

    assert (down.status_code, held) == (503, (0, []))
    assert "bucket" not in down.text and "access" not in down.text
    cloud.bucket.assert_called_once_with("p-workflow-traces")
    assert (again.status_code, again.json()["stored"]) == (200, True)


def test_a_batch_number_past_eight_digits_is_invalid() -> None:
    """The reader would skip its object, and the session's stream would stop there."""
    last = 99_999_999

    assert _batch(last).batch == last
    with pytest.raises(ValidationError):
        _batch(last + 1)


def test_every_whole_number_a_batch_carries_has_a_maximum() -> None:
    """A new count with none would pass here and fail its column after the store."""
    fields = SessionBatch.model_json_schema()["properties"]
    whole = {
        name: kind.get("maximum")
        for name, field in fields.items()
        for kind in field.get("anyOf", [field])
        if kind.get("type") == "integer"
    }

    assert {"batch", "total_tokens"} <= whole.keys()
    assert [name for name, maximum in whole.items() if maximum is None] == []


def test_the_largest_batch_number_has_a_name_the_reader_takes() -> None:
    """A stored batch the reader skips would stop the session's stream for good."""
    last = SessionBatch.model_json_schema()["properties"]["batch"]["maximum"]
    name = workflow_batch_name(OWNER, WORKFLOW, "mac", "run", UUID(int=2), last)

    assert _BATCH_NAME.fullmatch(name.partition(f"{UUID(int=2)}/")[2])


def test_a_step_id_past_its_column_is_invalid() -> None:
    """Stored first, it would fail the row and leave every retry on that object."""
    last = 2**31 - 1

    assert _batch(1, last).steps[0]["step_id"] == last
    with pytest.raises(ValidationError):
        _batch(1, last, last + 1)
