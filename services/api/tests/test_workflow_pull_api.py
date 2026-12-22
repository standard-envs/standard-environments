"""Authorization and storage boundaries for saved workflow downloads."""

import asyncio
import hashlib
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from ge_api import deps
from ge_api.routers import workflows
from ge_api.services import trace_reads
from ge_api.services.trace_reads import ResolvedSavedRun
from ge_api.services.traces import TraceNotFound
from ge_cli import _push
from ge_cli._workflow_pull import pull_run
from ge_core.gcp_batch.objects import NamedObjectMissing
from ge_core.ports.identity import Principal, Role

WORKFLOW = UUID(int=1)
RUN = UUID(int=2)
PREFIX = f"users/owner/workflows/{WORKFLOW}/review/2026-12-22-run/"
ATIF = "atif/codex/session.json"
MANIFEST = json.dumps(
    {"seats": [{"sessions": [{"atif": ATIF, "sha256": "a" * 64}]}]}
).encode()


class Store:
    """Record named-object access while serving made-up run data."""

    def __init__(self) -> None:
        """Start with a saved manifest and a single file."""
        self.opened: list[str] = []
        self.saved = True

    async def read(self, name: str) -> bytes:
        """Return the manifest or report that this run is not saved."""
        assert name == PREFIX + "run.json"
        if not self.saved:
            raise NamedObjectMissing(name)
        return MANIFEST

    def open_read(self, name: str) -> io.BytesIO:
        """Record the requested file and return its bytes."""
        self.opened.append(name)
        return io.BytesIO(b"saved ATIF")


@pytest.mark.asyncio
async def test_only_manifest_named_files_are_streamed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A readable run streams named files and never opens another object."""
    run = ResolvedSavedRun("owner", "review", "2026-12-22-run", datetime.now(UTC))
    monkeypatch.setattr(
        workflows.trace_reads, "resolve_saved_run", AsyncMock(return_value=run)
    )
    session = SimpleNamespace(commit=AsyncMock(), close=AsyncMock())
    store = Store()
    response = await workflows.download_workflow_run_file(
        WORKFLOW, RUN, ATIF, object(), session, store
    )
    assert b"".join([chunk async for chunk in response.body_iterator]) == b"saved ATIF"
    assert store.opened == [PREFIX + ATIF]
    session.close.assert_awaited_once()
    assert response.headers["cache-control"] == "private, no-store"

    manifest = await workflows.download_workflow_run_file(
        WORKFLOW, RUN, "run.json", object(), session, store
    )
    assert b"".join([chunk async for chunk in manifest.body_iterator]) == MANIFEST

    with pytest.raises(HTTPException) as error:
        await workflows.download_workflow_run_file(
            WORKFLOW, RUN, "atif/codex/other.json", object(), session, store
        )
    assert error.value.status_code == 404
    assert store.opened == [PREFIX + ATIF]

    with pytest.raises(HTTPException) as error:
        await workflows.download_workflow_run_file(
            WORKFLOW, RUN, "atif/../live/secret", object(), session, store
        )
    assert error.value.status_code == 404
    assert store.opened == [PREFIX + ATIF]


@pytest.mark.asyncio
async def test_run_access_and_save_states(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing access, open runs and unsaved runs give their specified statuses."""
    resolver = AsyncMock(side_effect=TraceNotFound)
    monkeypatch.setattr(workflows.trace_reads, "resolve_saved_run", resolver)
    session = SimpleNamespace(commit=AsyncMock(), close=AsyncMock())
    store = Store()
    with pytest.raises(HTTPException) as error:
        await workflows.download_workflow_run_file(
            WORKFLOW, RUN, "run.json", object(), session, store
        )
    assert error.value.status_code == 404
    resolver.side_effect = None
    resolver.return_value = ResolvedSavedRun("owner", "review", "2026-12-22-run", None)
    with pytest.raises(HTTPException) as error:
        await workflows.download_workflow_run_file(
            WORKFLOW, RUN, "run.json", object(), session, store
        )
    assert error.value.status_code == 409
    assert error.value.detail == "run has not ended"
    resolver.return_value = ResolvedSavedRun(
        "owner", "review", "2026-12-22-run", datetime.now(UTC)
    )
    store.saved = False
    with pytest.raises(HTTPException) as error:
        await workflows.download_workflow_run_file(
            WORKFLOW, RUN, "run.json", object(), session, store
        )
    assert error.value.status_code == 409
    assert error.value.detail == "run not saved"


@pytest.mark.asyncio
async def test_saved_run_uses_existing_reader_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stranger is rejected before run metadata is queried."""
    reader = AsyncMock(return_value=set())
    monkeypatch.setattr(trace_reads, "readable_trace_folders", reader)
    session = SimpleNamespace(execute=AsyncMock())
    stranger = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
    with pytest.raises(TraceNotFound):
        await trace_reads.resolve_saved_run(session, stranger, WORKFLOW, RUN)
    reader.assert_awaited_once_with(session, stranger, {WORKFLOW})
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_saved_run_location_comes_from_authorized_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A readable workflow resolves the stored owner, lane and run folder."""
    monkeypatch.setattr(
        trace_reads, "readable_trace_folders", AsyncMock(return_value={WORKFLOW})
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The pull and real route preserve a dot, space and percent in a session ID."""
    manifest = json.dumps(
        {
            "lane": "review",
            "folder": "2026-12-22-run",
            "seats": [
                {
                    "sessions": [
                        {
                            "atif": name,
                            "sha256": hashlib.sha256(b"saved ATIF").hexdigest(),
                        }
                    ]
                }
            ],
        }
    ).encode()
    store = Store()

    async def read_manifest(path: str) -> bytes:
        """Return the manifest written with the encoded filename."""
        assert path == PREFIX + "run.json"
        return manifest

    store.read = read_manifest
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
    app.dependency_overrides[deps.get_current_user] = lambda: Principal(
        user_id="owner", role=Role.CONTRIBUTOR
    )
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
    assert (target / name).read_bytes() == b"saved ATIF"
    assert store.opened == [PREFIX + name]
