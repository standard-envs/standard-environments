"""Authorization and storage boundaries for saved workflow downloads."""

import asyncio
import hashlib
import io
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from ge_api import deps
from ge_api.routers import workflows
from ge_api.services import local_transfer, trace_reads, transfer_metering
from ge_api.services.trace_reads import ResolvedSavedRun
from ge_api.services.traces import TraceNotFound
from ge_api.services.transfer_metering import TransferMeta
from ge_cli import _push
from ge_cli._workflow_pull import pull_run
from ge_core.gcp_batch.objects import NamedObjectMissing
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CeilingDecision, SpendRefused

WORKFLOW = UUID(int=1)
RUN = UUID(int=2)
PAYER = UUID(int=3)
READER = Principal(user_id="reader", role=Role.CONTRIBUTOR)
PREFIX = f"users/owner/workflows/{WORKFLOW}/review/2026-12-22-run/"
ATIF = "atif/codex/session.json"
ATIF_BYTES = b'{"session_id":"session","steps":[{"step_id":1}]}'
MANIFEST = json.dumps(
    {
        "lane": "review",
        "folder": "2026-12-22-run",
        "seats": [
            {
                "cli": "codex",
                "sessions": [
                    {
                        "id": "session",
                        "atif": ATIF,
                        "sha256": hashlib.sha256(ATIF_BYTES).hexdigest(),
                        "batches": 1,
                        "steps": 1,
                    }
                ],
            }
        ],
    }
).encode()


class Reader(io.BytesIO):
    """Reject unbounded reads and reads on the event loop."""

    def __init__(self, data: bytes, loop_thread: int) -> None:
        """Remember which thread serves requests."""
        super().__init__(data)
        self.loop_thread = loop_thread

    def read(self, size: int | None = -1) -> bytes:
        """Serve a sized read from a worker thread."""
        assert threading.get_ident() != self.loop_thread
        assert size is not None and size > 0
        return super().read(size)


class Store:
    """Record object reads while serving files from a single run."""

    def __init__(self, files: dict[str, bytes]) -> None:
        """Expose only the supplied objects under the authorized prefix."""
        self.files = files
        self.loop_thread = threading.get_ident()
        self.opened: list[str] = []
        self.handles: list[Reader] = []
        self.read = AsyncMock(side_effect=self._bytes)

    def _bytes(self, name: str) -> bytes:
        """Serve the same object to either storage method."""
        if name not in self.files:
            raise NamedObjectMissing(name)
        return self.files[name]

    def open_read(self, name: str) -> Reader:
        """Open a stream off the event loop or report the missing file."""
        assert threading.get_ident() != self.loop_thread
        self.opened.append(name)
        handle = Reader(self._bytes(name), self.loop_thread)
        self.handles.append(handle)
        return handle


@pytest.fixture(autouse=True)
def admission(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Resolve the reader's payer without a database."""
    admit = AsyncMock(return_value=PAYER)
    monkeypatch.setattr(local_transfer, "admit_launch", admit)
    return admit


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["run.json", ATIF])
async def test_download_requires_credit_before_open(
    monkeypatch: pytest.MonkeyPatch, admission: AsyncMock, path: str
) -> None:
    """A refused reader cannot start a manifest or ATIF download."""
    run = ResolvedSavedRun("owner", "review", "2026-12-22-run", datetime.now(UTC))
    monkeypatch.setattr(
        workflows.trace_reads, "resolve_saved_run", AsyncMock(return_value=run)
    )
    admission.side_effect = SpendRefused(
        CeilingDecision(allowed=False, estimated_usd=0)
    )
    session = SimpleNamespace(commit=AsyncMock(), close=AsyncMock())
    store = Store({PREFIX + "run.json": MANIFEST, PREFIX + ATIF: ATIF_BYTES})
    with pytest.raises(HTTPException) as error:
        await workflows.download_workflow_run_file(
            WORKFLOW, RUN, path, READER, session, store
        )
    assert error.value.status_code == 402
    assert store.opened == []
    store.read.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "data"),
    [
        ("run.json", MANIFEST),
        ("run.json", MANIFEST[:-1]),
        (ATIF, ATIF_BYTES),
        ("atif/codex/other.json", ATIF_BYTES),
    ],
    ids=["manifest", "malformed", "atif", "previous-atif"],
)
async def test_streams_only_requested_object(
    monkeypatch: pytest.MonkeyPatch, path: str, data: bytes
) -> None:
    """Stream one object even for an ATIF omitted from the latest save."""
    run = ResolvedSavedRun("owner", "review", "2026-12-22-run", datetime.now(UTC))
    monkeypatch.setattr(
        workflows.trace_reads, "resolve_saved_run", AsyncMock(return_value=run)
    )
    session = SimpleNamespace(commit=AsyncMock(), close=AsyncMock())
    store = Store({PREFIX + "run.json": MANIFEST, PREFIX + path: data})
    response = await workflows.download_workflow_run_file(
        WORKFLOW, RUN, path, READER, session, store
    )
    assert b"".join([chunk async for chunk in response.body_iterator]) == data
    store.read.assert_not_called()
    assert store.opened == [PREFIX + path]
    assert store.handles[0].closed
    session.close.assert_awaited_once()
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["atif/../live/secret", "atif/../secret", "live/id/batches/1.jsonl", "other.json"],
)
async def test_rejects_paths_outside_saved_files(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Other run objects and traversal attempts never reach storage."""
    run = ResolvedSavedRun("owner", "review", "2026-12-22-run", datetime.now(UTC))
    monkeypatch.setattr(
        workflows.trace_reads, "resolve_saved_run", AsyncMock(return_value=run)
    )
    session = SimpleNamespace(commit=AsyncMock(), close=AsyncMock())
    store = Store({})
    with pytest.raises(HTTPException) as error:
        await workflows.download_workflow_run_file(
            WORKFLOW, RUN, path, READER, session, store
        )
    assert error.value.status_code == 404
    store.read.assert_not_called()
    assert store.opened == []


@pytest.mark.asyncio
async def test_run_access_and_save_states(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing access, open runs and unsaved runs give their specified statuses."""
    resolver = AsyncMock(side_effect=TraceNotFound)
    monkeypatch.setattr(workflows.trace_reads, "resolve_saved_run", resolver)
    session = SimpleNamespace(commit=AsyncMock(), close=AsyncMock())
    store = Store({})
    with pytest.raises(HTTPException) as error:
        await workflows.download_workflow_run_file(
            WORKFLOW, RUN, "run.json", READER, session, store
        )
    assert error.value.status_code == 404
    resolver.side_effect = None
    resolver.return_value = ResolvedSavedRun("owner", "review", "2026-12-22-run", None)
    with pytest.raises(HTTPException) as error:
        await workflows.download_workflow_run_file(
            WORKFLOW, RUN, "run.json", READER, session, store
        )
    assert error.value.status_code == 409
    assert error.value.detail == "run has not ended"
    resolver.return_value = ResolvedSavedRun(
        "owner", "review", "2026-12-22-run", datetime.now(UTC)
    )
    assert store.opened == []
    store.read.assert_not_called()
    with pytest.raises(HTTPException) as error:
        await workflows.download_workflow_run_file(
            WORKFLOW, RUN, "run.json", READER, session, store
        )
    assert error.value.status_code == 409
    assert error.value.detail == "run not saved"
    with pytest.raises(HTTPException) as error:
        await workflows.download_workflow_run_file(
            WORKFLOW, RUN, ATIF, READER, session, store
        )
    assert error.value.status_code == 404
    assert store.opened == [PREFIX + "run.json", PREFIX + ATIF]
    store.read.assert_not_called()


@pytest.mark.asyncio
async def test_saved_run_uses_existing_reader_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stranger is rejected before run metadata is queried."""
    reader = AsyncMock(return_value=[])
    monkeypatch.setattr(trace_reads, "readable_workflow_owners", reader)
    session = SimpleNamespace(execute=AsyncMock())
    stranger = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
    with pytest.raises(TraceNotFound):
        await trace_reads.resolve_saved_run(session, stranger, WORKFLOW, RUN)
    reader.assert_awaited_once_with(session, stranger, WORKFLOW)
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_saved_run_location_comes_from_authorized_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A readable workflow resolves the stored owner, lane and run folder."""
    monkeypatch.setattr(
        trace_reads,
        "readable_workflow_owners",
        AsyncMock(return_value=[("owner", WORKFLOW)]),
    )
    ended = datetime(2026, 12, 22, tzinfo=UTC)
    result = SimpleNamespace(
        one_or_none=lambda: ("owner", "review", "saved-folder", ended)
    )
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    owner = Principal(user_id="owner", role=Role.CONTRIBUTOR)
    resolved = await trace_reads.resolve_saved_run(session, owner, WORKFLOW, RUN)
    assert resolved == ResolvedSavedRun("owner", "review", "saved-folder", ended)
    statement = session.execute.await_args.args[0]
    params = statement.compile().params
    assert WORKFLOW in params.values()
    assert RUN in params.values()


@pytest.mark.parametrize(
    "name",
    [
        "atif/codex/dot%2Espace%20percent%25.json",
        "atif/codex/" + "a" * 64 + ".sha256.json",
    ],
)
def test_http_route_keeps_encoded_session_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, admission: AsyncMock
) -> None:
    """The pull and real route preserve a dot, space and percent in a session ID."""
    manifest = MANIFEST.replace(ATIF.encode(), name.encode())
    store = Store({PREFIX + "run.json": manifest, PREFIX + name: ATIF_BYTES})
    monkeypatch.setattr(
        workflows.trace_reads,
        "resolve_saved_run",
        AsyncMock(
            return_value=ResolvedSavedRun(
                "owner", "review", "2026-12-22-run", datetime.now(UTC)
            )
        ),
    )
    session = SimpleNamespace(commit=AsyncMock(), close=AsyncMock())
    app = FastAPI()
    app.include_router(workflows.router)
    record = AsyncMock()
    monkeypatch.setattr(transfer_metering, "_record_best_effort", record)
    app.dependency_overrides[deps.get_current_user] = lambda: READER
    app.dependency_overrides[deps.get_session] = lambda: session
    app.dependency_overrides[deps.get_workflow_trace_store] = lambda: store

    class AsgiTransport(httpx.BaseTransport):
        """Bridge the sync CLI to an ASGI scope with one path decode."""

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            """Run the real application route and return its response."""

            async def send() -> httpx.Response:
                """Use the standard ASGI transport's decoded path."""
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app)
                ) as client:
                    response = await client.request(
                        request.method, str(request.url), headers=request.headers
                    )
                    return httpx.Response(
                        response.status_code,
                        headers=response.headers,
                        content=response.content,
                    )

            return asyncio.run(send())

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=AsgiTransport())
    )
    target = pull_run(
        f"http://testserver/workflows/{WORKFLOW}/runs/{RUN}/files",
        "made-up-key",
        tmp_path,
    )
    assert (target / name).read_bytes() == ATIF_BYTES
    assert store.opened == [PREFIX + "run.json", PREFIX + name]
    store.read.assert_not_called()
    meta = TransferMeta(
        "reader", str(PAYER), "artifact_download", "upload_session", str(RUN)
    )
    assert record.await_args_list == [
        call(meta, len(manifest), None),
        call(meta, len(ATIF_BYTES), None),
    ]
    assert admission.await_args_list == [call(session, user_id="reader")] * 2
