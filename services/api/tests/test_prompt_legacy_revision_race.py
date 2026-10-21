"""Current legacy recovery eligibility stays tied to the revision inspected."""

import pytest
from prompt_workspace_helpers import _files, _put
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_plugin_runs_api import ADMIN
from test_prompt_instruction_saves_api import _saved_legacy_instruction
from test_prompt_lock_order import session as session  # noqa: F401
from test_repo_imports_api import repo as repo  # noqa: F401

from ge_api.deps import get_session
from ge_api.services import prompt_workspaces as workspace
from ge_api.testing import as_user


@pytest.mark.parametrize("relative", ["instruction.md", "steps/legacy/instruction.md"])
@pytest.mark.parametrize("operation", ["save", "discard"])
async def test_current_legacy_mutation_refuses_revision_changed_after_eligibility(
    client,
    session,
    users,
    repo,
    bundle_storage,
    api_app,
    isolated_engine,
    monkeypatch,
    relative,
    operation,
):
    """A separate generic write cannot be overwritten after legacy access ends."""
    benchmark, path, draft_id = await _saved_legacy_instruction(
        client, session, bundle_storage, repo, relative
    )
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    original = workspace.instruction_location
    restored_revision = None

    async def interleave(*args, **kwargs):
        """Commit an actual generic draft API restore after the eligibility read."""
        nonlocal restored_revision
        found = await original(*args, **kwargs)
        assert found is not None
        current = await client.get(f"/drafts/{draft_id}", headers=as_user(ADMIN))
        assert current.status_code == 200, current.text
        reset = await client.put(
            f"/drafts/{draft_id}/files/{relative}",
            headers=as_user(ADMIN),
            json={
                "content": "Original legacy instruction.\n",
                "expected_revision_id": current.json()["current"]["revision_id"],
            },
        )
        assert reset.status_code == 200, reset.text
        restored_revision = reset.json()["current"]["revision_id"]
        return found

    monkeypatch.setattr(workspace, "instruction_location", interleave)
    response = (
        await _put(client, benchmark, path, b"Must not recreate legacy change.\n")
        if operation == "save"
        else await client.delete(_files(benchmark, path), headers=as_user(ADMIN))
    )
    assert response.status_code == 409, response.text
    assert "Retained draft changed" in response.json()["detail"]
    current = await client.get(f"/drafts/{draft_id}", headers=as_user(ADMIN))
    assert current.json()["current"]["revision_id"] == restored_revision
    opened = await client.get(
        f"/drafts/{draft_id}/files/{relative}", headers=as_user(ADMIN)
    )
    assert opened.json()["content"] == "Original legacy instruction.\n"
