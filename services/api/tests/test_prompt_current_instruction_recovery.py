"""Current linked draft instructions remain editable after supported file deletion."""

import asyncio
from uuid import UUID

import pytest
from prompt_workspace_helpers import _files, _linked, _listing, _put
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_new_task_authoring import SCHEMA_DIGEST
from test_prompt_instruction_saves_api import FOLDER, STEPS, _step_instructions
from test_prompt_lock_order import session as session
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import OWNER, STRANGER

from ge_api.db.tables import TaskDraft
from ge_api.deps import get_session
from ge_api.services import authoring, prompt_instruction_recovery
from ge_api.testing import as_user


@pytest.fixture
async def deleted_current_step(
    client, session, users, repo, api_app, isolated_engine, monkeypatch
):
    """Delete a declared step through the real compile API beside another saved edit."""
    _step_instructions(repo, with_root=False)
    benchmark, _ = await _linked(client, repo, manifest=None)
    saved = await _put(
        client, benchmark, f"{FOLDER}/{STEPS[1]}", b"Preserve other step.\n"
    )
    assert saved.status_code == 200, saved.text
    draft_id = saved.json()["draft_id"]
    removed = await client.post(
        f"/drafts/{draft_id}/compile",
        headers=as_user(OWNER),
        json={
            "expected_revision_id": saved.json()["revision_id"],
            "schema_digest": SCHEMA_DIGEST,
            "file_mutations": [{"op": "delete", "path": STEPS[0]}],
        },
    )
    assert removed.status_code == 200, removed.text
    revision_id = removed.json()["draft"]["current"]["revision_id"]
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    return benchmark, draft_id, revision_id, factory


@pytest.mark.parametrize("operation", ["read", "save", "discard"])
async def test_deleted_current_step_can_be_opened_recreated_or_reset(
    client, deleted_current_step, operation
):
    """Only the linked current deletion is recovered; another edit stays intact."""
    benchmark, draft_id, revision_id, factory = deleted_current_step
    path = f"{FOLDER}/{STEPS[0]}"
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    alpha = next(task for task in listing.json()["tasks"] if task["folder"] == FOLDER)
    assert path in alpha["instruction_paths"] and alpha["draft_id"] == draft_id
    assert (
        await client.get(_files(benchmark, path), headers=as_user(STRANGER))
    ).status_code == 404
    if operation == "save":
        response = await _put(
            client, benchmark, path, b"Recreated current instruction.\n"
        )
        assert response.status_code == 200, response.text
        expected = "Recreated current instruction.\n"
    elif operation == "discard":
        response = await client.delete(_files(benchmark, path), headers=as_user(OWNER))
        assert response.status_code == 204, response.text
        expected = f"Original {STEPS[0]}.\n"
    else:
        expected = ""
    opened = await client.get(_files(benchmark, path), headers=as_user(OWNER))
    assert opened.status_code == 200 and opened.text == expected, opened.text
    other = await client.get(
        f"/drafts/{draft_id}/files/{STEPS[1]}", headers=as_user(OWNER)
    )
    assert other.json()["content"] == "Preserve other step.\n"
    async with factory() as check:
        draft = await check.get_one(TaskDraft, UUID(draft_id))
        assert (str(draft.current_revision_id) == revision_id) == (operation == "read")


async def test_missing_current_instruction_restore_keeps_revision_cas(
    client, deleted_current_step, monkeypatch
):
    """A competing authoring write waits for restoration and refuses its stale CAS."""
    benchmark, draft_id, revision_id, factory = deleted_current_step
    original = prompt_instruction_recovery.write_draft_file
    lock_identity = authoring.lock_task_identity
    attempted = asyncio.Event()
    competing = None

    async def observed_lock(*args, **kwargs):
        """Observe the competing request reaching the existing identity lock."""
        attempted.set()
        return await lock_identity(*args, **kwargs)

    async def concurrent_write(*args, **kwargs):
        """Start a real stale authoring request while restoration owns the lock."""
        nonlocal competing
        assert str(kwargs["expected_revision"]) == revision_id
        monkeypatch.setattr(authoring, "lock_task_identity", observed_lock)
        competing = asyncio.create_task(
            client.put(
                f"/drafts/{draft_id}/files/{STEPS[0]}",
                headers=as_user(OWNER),
                json={
                    "content": "Other tab stale write.\n",
                    "expected_revision_id": revision_id,
                },
            )
        )
        await asyncio.wait_for(attempted.wait(), 5)
        assert not competing.done()
        return await original(*args, **kwargs)

    monkeypatch.setattr(
        prompt_instruction_recovery, "write_draft_file", concurrent_write
    )
    try:
        response = await _put(
            client, benchmark, f"{FOLDER}/{STEPS[0]}", b"Restored instruction.\n"
        )
        assert response.status_code == 200, response.text
        assert competing is not None
        refused = await asyncio.wait_for(competing, 5)
        assert refused.status_code == 409, refused.text
        current = await client.get(
            f"/drafts/{draft_id}/files/{STEPS[0]}", headers=as_user(OWNER)
        )
        assert current.json()["content"] == "Restored instruction.\n"
        async with factory() as check:
            draft = await check.get_one(TaskDraft, UUID(draft_id))
            assert str(draft.current_revision_id) == response.json()["revision_id"]
    finally:
        if competing is not None and not competing.done():
            competing.cancel()
            await asyncio.gather(competing, return_exceptions=True)
