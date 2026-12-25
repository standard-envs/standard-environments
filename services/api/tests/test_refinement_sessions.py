"""The admins' page of the sessions collected of everybody's refinement jobs."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from refinement_store_support import Store

from ge_api import deps
from ge_api.db.tables import TraceFolder, TraceRun
from ge_api.routers import refinement_sessions
from ge_api.services import refinement_collected
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.ports.identity import Principal, Role

COLLECTED, THEIRS, RUN, THEIR_RUN = (UUID(int=n) for n in range(1, 5))


async def test_an_admin_alone_turns_collecting_on_and_downloads_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run of a person's own workflow is not to be had here, whoever asks, and a dev
    is refused all of it."""
    monkeypatch.setattr(refinement_collected, "notify_refinement_sessions", AsyncMock())
    folder = TraceFolder(folder_id=COLLECTED, keeps_refinement=True, collecting=False)
    rows = Store(
        folder,
        TraceFolder(folder_id=THEIRS, owner_id="ann", keeps_refinement=False),
        TraceRun(run_id=RUN, workflow_id=COLLECTED, lane="tests", folder="a"),
        TraceRun(run_id=THEIR_RUN, workflow_id=THEIRS, lane="tests", folder="a"),
    )
    files = LocalNamedObjectStore(tmp_path)
    await files.write_new(f"users/app/workflows/{COLLECTED}/tests/a/run.json", b"{}")
    app = FastAPI()
    app.include_router(refinement_sessions.router)
    app.dependency_overrides[deps.get_session] = lambda: rows
    app.dependency_overrides[deps.get_workflow_trace_store] = lambda: files
    app.dependency_overrides[deps.require_session] = lambda: None

    async def ask(
        role: Role, method: str, path: str = "", **more: object
    ) -> httpx.Response:
        """The app's answer to an account with *role*."""
        app.dependency_overrides[deps.get_current_user] = lambda: Principal(
            user_id="ann", role=role
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://api"
        ) as client:
            return await client.request(method, f"/refinement-sessions{path}", **more)

    archive, on = f"/runs/{RUN}/archive", {"json": {"collecting": True}}
    dev = [
        await ask(Role.DEV, "GET"),
        await ask(Role.DEV, "PUT", **on),
        await ask(Role.DEV, "GET", archive),
    ]
    assert [answer.status_code for answer in dev] == [403] * 3
    assert folder.collecting is False

    turned = await ask(Role.ADMIN, "PUT", **on)
    assert turned.json() == {"collecting": True, "workflow_id": str(COLLECTED)}
    assert (await ask(Role.ADMIN, "GET")).json() == turned.json()
    zipped = await ask(Role.ADMIN, "GET", archive)
    with zipfile.ZipFile(io.BytesIO(zipped.content)) as opened:
        assert opened.namelist() == [f"run-{RUN}/run.json"]
    theirs = await ask(Role.ADMIN, "GET", f"/runs/{THEIR_RUN}/archive")
    assert theirs.status_code == 404
