"""Published tree and file reads release database checkouts before decoder waits."""

import asyncio
import json
import threading
from contextlib import suppress
from time import perf_counter
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_task_tree_api import AUTHOR, STRANGER, _published_task

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import User
from ge_api.deps import get_session
from ge_api.services import task_tree
from ge_api.testing import as_user
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("surface", ["tree", "file"])
async def test_blocked_task_decoder_leaves_pool_available(
    api_app, client, isolated_engine, bundle_storage, tmp_path, monkeypatch, surface
):
    """Two authorized requests cannot monopolize a two-connection API pool."""
    engine = create_async_engine(
        isolated_engine.url, pool_size=2, max_overflow=0, pool_timeout=1
    )
    factory = async_sessionmaker(
        engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    async with factory() as session:
        session.add(User(user_id=AUTHOR, role=Role.CONTRIBUTOR, display_name=AUTHOR))
        await session.flush()
        task = await _published_task(
            session,
            bundle_storage,
            tmp_path,
            visibility=TaskVisibility.PRIVATE,
            provenance=TaskProvenance.CONTRIBUTED,
        )
        task_id = task.task_id
        await session.commit()
    api_app.dependency_overrides.pop(get_session)
    api_app.state.sessionmaker = factory
    entered, release = threading.Event(), threading.Event()
    queued = asyncio.Event()
    started = 0
    decode, read = task_tree._decode_entries, task_tree._read_manifest

    def blocked(*args):
        """Hold the real decoder while the other request waits for admission."""
        entered.set()
        assert release.wait(10)
        return decode(*args)

    async def observed(*args, **kwargs):
        """Mark requests after task authorization, before shared admission."""
        nonlocal started
        started += 1
        if started == 2:
            queued.set()
        return await read(*args, **kwargs)

    monkeypatch.setattr(task_tree, "_decode_entries", blocked)
    monkeypatch.setattr(task_tree, "_read_manifest", observed)
    params = {"path": "instruction.md"} if surface == "file" else {}
    pending = [
        asyncio.create_task(
            client.get(
                f"/tasks/{task_id}/{surface}", params=params, headers=as_user(AUTHOR)
            )
        )
        for _ in range(2)
    ]
    probe = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        await asyncio.wait_for(queued.wait(), 5)
        checked_out = engine.pool.checkedout()
        start = perf_counter()
        with suppress(TimeoutError):
            probe = await asyncio.wait_for(
                client.get(f"/tasks/{uuid4()}/tree", headers=as_user(AUTHOR)), 0.5
            )
        print(
            json.dumps(
                {
                    "surface": surface,
                    "queued_requests": started,
                    "pool_capacity": 2,
                    "checked_out_while_decoder_blocked": checked_out,
                    "unrelated_request_status": probe.status_code if probe else None,
                    "unrelated_request_seconds": round(perf_counter() - start, 4),
                }
            )
        )
        assert probe is not None, "decoder wait starved an unrelated database request"
        assert probe.status_code == 404, probe.text
        assert checked_out == 0
        forbidden = await asyncio.wait_for(
            client.get(
                f"/tasks/{task_id}/{surface}",
                params=params,
                headers=as_user(STRANGER),
            ),
            0.5,
        )
        assert forbidden.status_code == 404, forbidden.text
    finally:
        release.set()
        responses = await asyncio.wait_for(asyncio.gather(*pending), 10)
        await engine.dispose()
    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].json() == responses[1].json()
    body = responses[0].json()
    if surface == "file":
        assert body["content"] == "Do the thing.\n"
    else:
        assert body["total"] == 4


@pytest.mark.parametrize(
    "path", ["../instruction.md", "/instruction.md", "tests//run.sh", "tests\\run.sh"]
)
async def test_file_validates_path_before_task_authorization(client, path):
    """Malformed paths retain their validation error even for an unknown task."""
    response = await client.get(
        f"/tasks/{uuid4()}/file", params={"path": path}, headers=as_user(AUTHOR)
    )
    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "task has no file at that path"


async def test_shared_manifest_reader_keeps_callers_pending_writes(
    session, users, bundle_storage, tmp_path
):
    """Shared service readers neither close nor commit a caller's transaction."""
    task = await _published_task(session, bundle_storage, tmp_path)
    task.title = "Uncommitted caller change"
    principal = Principal(user_id=AUTHOR, role=Role.CONTRIBUTOR)
    entries = await task_tree.read_visible_task_manifest(
        session, bundle_storage, principal, task.task_id
    )
    assert len(entries) == 4
    assert task in session.dirty
    assert session.in_transaction()
