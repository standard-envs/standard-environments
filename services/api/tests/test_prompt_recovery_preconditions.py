"""Stale recovery requests cannot fall through to the new task at the same path."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import _files, _listing, _put, committed
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_prompt_instruction_saves_api import FOLDER, _saved_legacy_instruction
from test_prompt_lock_order import session as session
from test_prompt_reimport_recovery import retained_reimport as retained_reimport
from test_repo_imports_api import _import
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import OWNER

from ge_api.db.tables import PromptWorkspaceDraft, RepoBenchmark, TaskDraft
from ge_api.deps import get_session
from ge_api.testing import as_user


@pytest.fixture
async def retired_recovery(
    client,
    session,
    users,
    repo,
    bundle_storage,
    api_app,
    isolated_engine,
    monkeypatch,
):
    """Make the exact old legacy path a declared instruction on a newer import."""
    relative = "steps/legacy/instruction.md"
    benchmark, path, draft_id = await _saved_legacy_instruction(
        client,
        session,
        bundle_storage,
        repo,
        relative,
    )
    link = await session.get_one(RepoBenchmark, UUID(benchmark))
    await session.commit()
    config = repo.folders[FOLDER] / "task.toml"
    config.write_text(config.read_text() + '\n[[steps]]\nname = "legacy"\n')
    repo.install(committed(repo))
    imported = await _import(client, str(link.source_id))
    assert imported.status_code == 202, imported.text
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    [instruction] = listing.json()["rebase_conflict"]["instructions"]
    headers = {
        **as_user(OWNER),
        "X-Prompt-Draft-Id": instruction["draft_id"],
        "X-Prompt-Revision-Id": instruction["revision_id"],
    }
    discarded = await client.delete(_files(benchmark, path), headers=headers)
    assert discarded.status_code == 204, discarded.text
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    assert listing.json().get("rebase_conflict") is None
    assert (
        await _put(client, benchmark, path, b"Current task manual edit.\n")
    ).status_code == 200
    async with factory() as check:
        before = {
            row.draft_id: row.current_revision_id
            for row in await check.scalars(sa.select(TaskDraft))
        }
    return benchmark, path, headers, before, factory


@pytest.mark.parametrize("operation", ["read", "save", "discard"])
async def test_retired_recovery_identity_refuses_current_path_without_mutation(
    client,
    retired_recovery,
    operation,
):
    """A formerly retained path cannot authorize reads or writes of current bytes."""
    benchmark, path, headers, before, factory = retired_recovery
    if operation == "save":
        response = await client.put(
            _files(benchmark, path),
            headers={**headers, "Content-Type": "text/plain"},
            content=b"Stale old text.\n",
        )
    elif operation == "discard":
        response = await client.delete(_files(benchmark, path), headers=headers)
    else:
        response = await client.get(_files(benchmark, path), headers=headers)
    assert response.status_code == 409, response.text
    current = await client.get(_files(benchmark, path), headers=as_user(OWNER))
    assert current.status_code == 200 and current.text == "Current task manual edit.\n"
    async with factory() as check:
        assert {
            row.draft_id: row.current_revision_id
            for row in await check.scalars(sa.select(TaskDraft))
        } == before


@pytest.mark.parametrize("missing", ["X-Prompt-Draft-Id", "X-Prompt-Revision-Id"])
async def test_recovery_precondition_requires_both_headers(
    client, retired_recovery, missing
):
    """Partial identities are invalid input rather than ordinary file requests."""
    benchmark, path, headers, _, _ = retired_recovery
    response = await client.get(
        _files(benchmark, path),
        headers={key: value for key, value in headers.items() if key != missing},
    )
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("retained_reimport", ["committed-step"], indirect=True)
async def test_recovery_save_clearing_the_link_returns_exact_saved_revision(
    client,
    retained_reimport,
):
    """A successful final reset still returns the revision the editor just saved."""
    benchmark, path, _, draft_id, _, before, factory = retained_reimport
    from test_prompt_instruction_saves_api import STEPS

    reset = await client.put(
        f"/drafts/{draft_id}/files/{STEPS[0]}",
        headers=as_user(OWNER),
        json={
            "content": f"Original {STEPS[0]}.\n",
            "expected_revision_id": str(before[3]),
        },
    )
    assert reset.status_code == 200, reset.text
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    [instruction] = listing.json()["rebase_conflict"]["instructions"]
    expected = UUID(instruction["revision_id"])
    saved = await client.put(
        _files(benchmark, path),
        headers={
            **as_user(OWNER),
            "Content-Type": "text/plain",
            "X-Prompt-Draft-Id": instruction["draft_id"],
            "X-Prompt-Revision-Id": instruction["revision_id"],
        },
        content=b"Original legacy instruction.\n",
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["edited"] is False
    assert saved.json()["draft_id"] == str(draft_id)
    async with factory() as check:
        draft = await check.get_one(TaskDraft, draft_id)
        assert draft.current_revision_id != expected
        assert saved.json()["revision_id"] == str(draft.current_revision_id)
        assert await check.get(PromptWorkspaceDraft, (before[0], FOLDER)) is None
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    assert listing.json()["rebase_conflict"] is None


@pytest.mark.parametrize("retained_reimport", ["committed-step"], indirect=True)
@pytest.mark.parametrize("operation", ["read", "save", "discard"])
async def test_headerless_retained_request_refuses_newer_revision(
    client, retained_reimport, operation
):
    """An old ordinary editor cannot infer authority for newer retained bytes."""
    benchmark, path, _, draft_id, _, _, factory = retained_reimport
    listing = await _listing(client, benchmark)
    [instruction] = listing.json()["rebase_conflict"]["instructions"]
    headers = {
        **as_user(OWNER),
        "X-Prompt-Draft-Id": instruction["draft_id"],
        "X-Prompt-Revision-Id": instruction["revision_id"],
    }
    saved = await client.put(
        _files(benchmark, path),
        headers={**headers, "Content-Type": "text/plain"},
        content=b"Newer reviewed retained text.\n",
    )
    assert saved.status_code == 200, saved.text
    if operation == "save":
        response = await _put(client, benchmark, path, b"Stale ordinary editor.\n")
    elif operation == "discard":
        response = await client.delete(_files(benchmark, path), headers=as_user(OWNER))
    else:
        response = await client.get(_files(benchmark, path), headers=as_user(OWNER))
    assert response.status_code == 409, response.text
    assert "reload" in response.text
    headers["X-Prompt-Revision-Id"] = saved.json()["revision_id"]
    current = await client.get(_files(benchmark, path), headers=headers)
    assert (
        current.status_code == 200 and current.text == "Newer reviewed retained text.\n"
    )
    async with factory() as check:
        draft = await check.get_one(TaskDraft, draft_id)
        assert str(draft.current_revision_id) == saved.json()["revision_id"]


@pytest.mark.parametrize("retained_reimport", ["committed-step"], indirect=True)
@pytest.mark.parametrize("operation", ["read", "save", "discard"])
async def test_stale_complete_pair_refuses_advanced_retained_revision(
    client, retained_reimport, operation
):
    """An old tab cannot read, replace or discard another tab's retained revision."""
    benchmark, path, _, draft_id, _, before, factory = retained_reimport
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    [instruction] = listing.json()["rebase_conflict"]["instructions"]
    stale_headers = {
        **as_user(OWNER),
        "X-Prompt-Draft-Id": instruction["draft_id"],
        "X-Prompt-Revision-Id": instruction["revision_id"],
    }
    saved = await client.put(
        _files(benchmark, path),
        headers={**stale_headers, "Content-Type": "text/plain"},
        content=b"Newer other-tab retained text.\n",
    )
    assert saved.status_code == 200, saved.text
    advanced = await _listing(client, benchmark)
    assert advanced.status_code == 200, advanced.text
    [current_instruction] = advanced.json()["rebase_conflict"]["instructions"]
    assert current_instruction["draft_id"] == instruction["draft_id"] == str(draft_id)
    assert current_instruction["revision_id"] == saved.json()["revision_id"]
    assert current_instruction["revision_id"] != instruction["revision_id"]
    if operation == "save":
        response = await client.put(
            _files(benchmark, path),
            headers={**stale_headers, "Content-Type": "text/plain"},
            content=b"Stale tab text must not win.\n",
        )
    elif operation == "discard":
        response = await client.delete(_files(benchmark, path), headers=stale_headers)
    else:
        response = await client.get(_files(benchmark, path), headers=stale_headers)
    assert response.status_code == 409, response.text
    current = await client.get(
        _files(benchmark, path),
        headers={
            **stale_headers,
            "X-Prompt-Revision-Id": current_instruction["revision_id"],
        },
    )
    assert (
        current.status_code == 200
        and current.text == "Newer other-tab retained text.\n"
    )
    async with factory() as check:
        draft = await check.get_one(TaskDraft, draft_id)
        assert str(draft.current_revision_id) == current_instruction["revision_id"]
        retained = await check.get_one(PromptWorkspaceDraft, (before[0], FOLDER))
        assert retained.draft_id == draft_id and retained.task_id == before[2]
