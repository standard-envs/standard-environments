"""Recovery eligibility and pick reset use persisted workspace instruction state."""

import json
from uuid import UUID

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import SKILLS, _files, _listing, _picks, committed
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_prompt_instruction_saves_api import FOLDER, STEPS, _saved_legacy_instruction
from test_prompt_lock_order import session as session
from test_prompt_reimport_recovery import retained_reimport as retained_reimport
from test_repo_imports_api import _import
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import OWNER

from ge_api import prompt_listing_limits as limits
from ge_api.db.tables import (
    PromptWorkspace,
    PromptWorkspaceDraft,
    RepoBenchmark,
    TaskDraft,
)
from ge_api.deps import get_session
from ge_api.testing import as_user


async def test_pick_reset_refuses_retained_reimport_then_allows_reviewed_reset(
    client, session, users, repo, bundle_storage, api_app, isolated_engine, monkeypatch
):
    """A stale tab cannot clear persisted picks before old instruction recovery."""
    benchmark, path, _ = await _saved_legacy_instruction(
        client, session, bundle_storage, repo, "steps/legacy/instruction.md"
    )
    picks = {"skills": [SKILLS], "files": []}
    saved = await _picks(client, benchmark, picks)
    assert saved.status_code == 200, saved.text
    link = await session.get_one(RepoBenchmark, UUID(benchmark))
    source_id = link.source_id
    await session.commit()
    (repo.folders[FOLDER] / STEPS[1]).write_text("New imported step.\n")
    repo.install(committed(repo))
    imported = await _import(client, str(source_id))
    assert imported.status_code == 202, imported.text
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    refused = await _picks(client, benchmark, None)
    assert refused.status_code == 409, refused.text
    async with factory() as check:
        row = await check.scalar(
            sa.select(PromptWorkspace).where(
                PromptWorkspace.benchmark_id == UUID(benchmark)
            )
        )
        assert row.picked_skills == [SKILLS] and row.picked_files == []
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    [instruction] = listing.json()["rebase_conflict"]["instructions"]
    assert instruction["path"] == path
    discarded = await client.delete(
        _files(benchmark, path),
        headers={
            **as_user(OWNER),
            "X-Prompt-Draft-Id": instruction["draft_id"],
            "X-Prompt-Revision-Id": instruction["revision_id"],
        },
    )
    assert discarded.status_code == 204, discarded.text
    refreshed = await _listing(client, benchmark)
    assert refreshed.status_code == 200 and refreshed.json()["rebase_conflict"] is None
    assert (await _picks(client, benchmark, None)).status_code == 204
    normal = await _listing(client, benchmark)
    assert normal.status_code == 200 and normal.json()["picked"] is False
    assert any(task["draft_id"] for task in normal.json()["tasks"])


@pytest.mark.parametrize(
    "retained_reimport", ["committed-root", "committed-step"], indirect=True
)
async def test_retained_conflict_projection_marks_instruction_recovery(
    client, retained_reimport
):
    """Explicit old instruction recovery data carries the authoritative marker."""
    benchmark, path, _, _, _, _, _ = retained_reimport
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    [instruction] = listing.json()["rebase_conflict"]["instructions"]
    assert instruction["path"] == path
    assert instruction["instruction_recovery"] is True


@pytest.mark.parametrize(
    "retained_reimport", ["committed-root", "committed-step"], indirect=True
)
@pytest.mark.parametrize("overflow", [False, True])
async def test_retained_conflict_output_budget_is_atomic(
    client, retained_reimport, monkeypatch, overflow
):
    """Charge retained and current arrays together without migrating old draft links."""
    benchmark, path, _, draft_id, _, before, factory = retained_reimport
    original = await _listing(client, benchmark)
    assert original.status_code == 200, original.text
    body = original.json()
    retained = body["rebase_conflict"]["instructions"]
    assert [item["path"] for item in retained] == [path]
    arrays = [task["instruction_paths"] for task in body["tasks"]] + [[path]]
    size = sum(
        len(json.dumps(paths, ensure_ascii=False, separators=(",", ":")).encode())
        for paths in arrays
    )
    monkeypatch.setattr(limits, "MAX_INSTRUCTION_PATH_JSON_BYTES", size - int(overflow))
    response = await _listing(client, benchmark)
    if overflow:
        assert response.status_code == 409, response.text
        assert "output capacity" in response.json()["detail"]
        assert (
            "tasks" not in response.json() and "rebase_conflict" not in response.json()
        )
    else:
        assert response.status_code == 200, response.text
        assert response.json()["tasks"] == body["tasks"]
        assert response.json()["rebase_conflict"] == body["rebase_conflict"]
    async with factory() as check:
        workspace = await check.get_one(PromptWorkspace, before[0])
        link = await check.get_one(PromptWorkspaceDraft, (before[0], FOLDER))
        draft = await check.get_one(TaskDraft, draft_id)
        assert workspace.import_id == before[1]
        assert (link.task_id, link.draft_id) == (before[2], draft_id)
        assert draft.current_revision_id == before[3]
