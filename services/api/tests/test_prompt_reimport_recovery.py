"""Prompts retain an explicit recovery surface when legacy edits block reimport."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import _files, _listing, _put, committed
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_prompt_added_instructions_api import added_instruction
from test_prompt_instruction_saves_api import FOLDER, STEPS, _saved_legacy_instruction
from test_prompt_lock_order import session as session
from test_prompt_rebase_budget import stale_prompt_workspace as stale_prompt_workspace
from test_repo_imports_api import _import
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import OWNER, STRANGER

from ge_api.db.tables import (
    PromptWorkspace,
    PromptWorkspaceDraft,
    RepoBenchmark,
    TaskDraft,
)
from ge_api.deps import get_session
from ge_api.services.authoring import delete_draft_file
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


@pytest.fixture(
    params=[
        "committed-root",
        "committed-step",
        "added-root",
        "added-step",
        "deleted-step",
    ]
)
async def retained_reimport(
    request,
    client,
    session,
    users,
    repo,
    bundle_storage,
    api_app,
    isolated_engine,
    monkeypatch,
):
    """Persist a real changed task import while preserving a linked legacy edit."""
    relative = (
        "instruction.md"
        if request.param.endswith("root")
        else "steps/legacy/instruction.md"
    )
    if request.param.startswith("added"):
        benchmark, path, draft_id = await added_instruction(
            client, session, repo, relative
        )
        content = "Added legacy instruction.\n"
    else:
        benchmark, path, draft_id = await _saved_legacy_instruction(
            client,
            session,
            bundle_storage,
            repo,
            relative,
        )
        content = "Saved legacy instruction.\n"
    if request.param == "deleted-step":
        draft = await session.get_one(TaskDraft, draft_id, populate_existing=True)
        await delete_draft_file(
            session,
            bundle_storage,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            draft_id,
            relative,
            expected_revision=draft.current_revision_id,
        )
        content = ""
    link = await session.get_one(RepoBenchmark, UUID(benchmark))
    workspace = await session.scalar(
        sa.select(PromptWorkspace).where(
            PromptWorkspace.benchmark_id == UUID(benchmark)
        )
    )
    row = await session.get_one(PromptWorkspaceDraft, (workspace.workspace_id, FOLDER))
    draft = await session.get_one(TaskDraft, draft_id, populate_existing=True)
    before = (
        workspace.workspace_id,
        workspace.import_id,
        row.task_id,
        draft.current_revision_id,
    )
    await session.commit()
    if request.param == "declared-step":
        config = repo.folders[FOLDER] / "task.toml"
        config.write_text(config.read_text() + '\n[[steps]]\nname = "legacy"\n')
    (repo.folders[FOLDER] / STEPS[1]).write_text("New imported report step.\n")
    repo.install(committed(repo))
    imported = await _import(client, str(link.source_id))
    assert imported.status_code == 202, imported.text
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    return benchmark, path, relative, draft_id, content, before, factory


@pytest.mark.parametrize("action", ["read", "save", "discard"])
async def test_retained_legacy_file_routes_work_after_reimport(
    client, retained_reimport, action
):
    """Exact old changed paths recover without rebasing or widening permissions."""
    benchmark, path, relative, draft_id, content, before, factory = retained_reimport
    declared = await client.get(
        _files(benchmark, f"{FOLDER}/{STEPS[0]}"), headers=as_user(OWNER)
    )
    assert declared.status_code == 409, declared.text
    assert (
        await client.get(_files(benchmark, path), headers=as_user(STRANGER))
    ).status_code == 404
    arbitrary = f"{FOLDER}/steps/arbitrary/instruction.md"
    assert (
        await _put(client, benchmark, arbitrary, b"No fresh access.\n")
    ).status_code == 422
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    [instruction] = listing.json()["rebase_conflict"]["instructions"]
    recovery_headers = {
        **as_user(OWNER),
        "X-Prompt-Draft-Id": instruction["draft_id"],
        "X-Prompt-Revision-Id": instruction["revision_id"],
    }
    if action == "read":
        response = await client.get(_files(benchmark, path), headers=recovery_headers)
        assert response.status_code == 200, response.text
        assert response.text == content
    elif action == "save":
        response = await client.put(
            _files(benchmark, path),
            headers={**recovery_headers, "Content-Type": "text/plain"},
            content=b"Reviewed old legacy edit.\n",
        )
        assert response.status_code == 200, response.text
        assert response.json()["draft_id"] == str(draft_id)
        assert response.json()["revision_id"] and response.json()["revision_id"] != str(
            before[3]
        )
    else:
        response = await client.delete(
            _files(benchmark, path), headers=recovery_headers
        )
        assert response.status_code == 204, response.text
    async with factory() as check:
        workspace = await check.get_one(PromptWorkspace, before[0])
        retained = await check.get_one(PromptWorkspaceDraft, (before[0], FOLDER))
        assert workspace.import_id == before[1]
        assert (retained.task_id, retained.draft_id) == (before[2], draft_id)
        draft = await check.get_one(TaskDraft, draft_id)
        assert (draft.current_revision_id == before[3]) == (action == "read")
    active = await client.get(
        f"/drafts/{draft_id}/files/{STEPS[0]}", headers=as_user(OWNER)
    )
    assert (
        active.status_code == 200 and active.json()["content"] == "Saved active step.\n"
    )
    if action == "discard":
        listing = await _listing(client, benchmark)
        assert listing.status_code == 200, listing.text
        assert listing.json().get("rebase_conflict") is None
        task = next(
            task for task in listing.json()["tasks"] if task["folder"] == FOLDER
        )
        assert task["task_id"] != str(before[2])
        assert relative not in task["other_changes"]
        current = await client.get(
            _files(benchmark, f"{FOLDER}/{STEPS[0]}"), headers=as_user(OWNER)
        )
        assert current.status_code == 200 and current.text == "Saved active step.\n"


async def test_fresh_listing_exposes_retained_identity_without_migration(
    client, retained_reimport
):
    """A reload gets explicit old recovery metadata and only current runnable rows."""
    benchmark, path, _, draft_id, content, before, factory = retained_reimport
    response = await _listing(client, benchmark)
    assert response.status_code == 200, response.text
    listing = response.json()
    conflict = listing["rebase_conflict"]
    assert conflict["import_id"] == str(before[1])
    assert "legacy" in conflict["message"]
    [instruction] = conflict["instructions"]
    assert instruction["path"] == path
    assert instruction["task_id"] == str(before[2])
    assert instruction["draft_id"] == str(draft_id)
    assert instruction["revision_id"] == str(before[3])
    assert bool(instruction["digest"]) == bool(content)
    assert instruction["size"] == len(content.encode())
    assert all(
        task["task_id"] != str(before[2]) and task["draft_id"] is None
        for task in listing["tasks"]
    )
    async with factory() as check:
        workspace = await check.get_one(PromptWorkspace, before[0])
        retained = await check.get_one(PromptWorkspaceDraft, (before[0], FOLDER))
        draft = await check.get_one(TaskDraft, draft_id)
        assert workspace.import_id == before[1]
        assert (retained.task_id, retained.draft_id, draft.current_revision_id) == (
            before[2],
            draft_id,
            before[3],
        )


async def test_conflict_listing_rolls_back_an_earlier_migration(
    client,
    session,
    users,
    repo,
    stale_prompt_workspace,
    isolated_engine,
    api_app,
    monkeypatch,
):
    """A later legacy conflict restores all preceding draft pointers and links."""
    benchmark, workspace_id, old_import, retained, revisions = stale_prompt_workspace
    beta_id = retained["evals/tasks/beta"][1]
    added = await client.put(
        f"/drafts/{beta_id}/files/steps/legacy/instruction.md",
        headers=as_user(OWNER),
        json={
            "content": "Retain beta legacy.\n",
            "expected_revision_id": str(revisions[beta_id]),
        },
    )
    assert added.status_code == 200, added.text
    await session.commit()
    before = {
        draft.draft_id: draft.current_revision_id
        for draft in await session.scalars(sa.select(TaskDraft))
    }
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    response = await _listing(client, benchmark)
    assert response.status_code == 200, response.text
    assert response.json()["rebase_conflict"]["instructions"][0]["draft_id"] == str(
        beta_id
    )
    async with factory() as check:
        workspace = await check.get_one(PromptWorkspace, workspace_id)
        assert workspace.import_id == old_import
        assert {
            row.path: (row.task_id, row.draft_id)
            for row in await check.scalars(sa.select(PromptWorkspaceDraft))
        } == retained
        assert {
            draft.draft_id: draft.current_revision_id
            for draft in await check.scalars(sa.select(TaskDraft))
        } == before
