"""Declared step deletions survive real repository reimport without losing recovery."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import _files, _listing, _put, committed
from test_prompt_current_instruction_recovery import (
    deleted_current_step as deleted_current_step,
)
from test_prompt_instruction_saves_api import FOLDER, STEPS
from test_prompt_lock_order import session as session
from test_repo_imports_api import _import
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import OWNER

from ge_api.db.tables import (
    PromptWorkspace,
    PromptWorkspaceDraft,
    RepoBenchmark,
    TaskDraft,
)
from ge_api.testing import as_user


@pytest.mark.parametrize("recovery", ["read", "save", "discard", "removed", "empty"])
async def test_deleted_declared_step_rebases_and_remains_recoverable(
    client, session, repo, deleted_current_step, recovery
):
    """Keep a deletion distinct from empty text, or skip a retired declaration."""
    benchmark, old_draft_id, old_revision, factory = deleted_current_step
    if recovery == "empty":
        emptied = await client.put(
            f"/drafts/{old_draft_id}/files/{STEPS[0]}",
            headers=as_user(OWNER),
            json={"content": "", "expected_revision_id": old_revision},
        )
        assert emptied.status_code == 200, emptied.text
        old_revision = emptied.json()["current"]["revision_id"]
    async with factory() as check:
        link = await check.get_one(RepoBenchmark, UUID(benchmark))
        source = str(link.source_id)
    if recovery == "removed":
        config = repo.folders[FOLDER] / "task.toml"
        config.write_text(
            config.read_text().replace('[[steps]]\nname = "review"\n', "")
        )
    (repo.folders[FOLDER] / STEPS[1]).write_text("New imported report.\n")
    repo.install(committed(repo))
    imported = await _import(client, source)
    assert imported.status_code == 202, imported.text
    await session.commit()
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    alpha = next(task for task in listing.json()["tasks"] if task["folder"] == FOLDER)
    assert alpha["draft_id"] != old_draft_id and alpha["draft_id"] is not None
    missing = await client.get(
        f"/drafts/{alpha['draft_id']}/files/{STEPS[0]}", headers=as_user(OWNER)
    )
    path = f"{FOLDER}/{STEPS[0]}"
    if recovery == "removed":
        assert path not in alpha["instruction_paths"]
        assert missing.status_code == 200
        assert missing.json()["content"] == f"Original {STEPS[0]}.\n"
        assert (
            await _put(client, benchmark, path, b"No retired access.\n")
        ).status_code == 422
    else:
        assert path in alpha["instruction_paths"]
        assert missing.status_code == (200 if recovery == "empty" else 404), (
            missing.text
        )
        if recovery == "empty":
            assert missing.json()["content"] == ""
        opened = await client.get(_files(benchmark, path), headers=as_user(OWNER))
        assert opened.status_code == 200 and opened.text == "", opened.text
        if recovery == "save":
            saved = await _put(client, benchmark, path, b"Recovered step.\n")
            assert saved.status_code == 200, saved.text
        elif recovery == "discard":
            discarded = await client.delete(
                _files(benchmark, path), headers=as_user(OWNER)
            )
            assert discarded.status_code == 204, discarded.text
        if recovery not in {"read", "empty"}:
            restored = await client.get(_files(benchmark, path), headers=as_user(OWNER))
            expected = (
                "Recovered step.\n" if recovery == "save" else f"Original {STEPS[0]}.\n"
            )
            assert restored.status_code == 200 and restored.text == expected, (
                restored.text
            )
    other = await client.get(
        f"/drafts/{alpha['draft_id']}/files/{STEPS[1]}", headers=as_user(OWNER)
    )
    assert other.json()["content"] == "Preserve other step.\n"
    async with factory() as check:
        original = await check.get_one(TaskDraft, UUID(old_draft_id))
        assert str(original.current_revision_id) == old_revision
        workspace = await check.scalar(
            sa.select(PromptWorkspace).where(
                PromptWorkspace.benchmark_id == UUID(benchmark)
            )
        )
        retained = await check.get_one(
            PromptWorkspaceDraft, (workspace.workspace_id, FOLDER)
        )
        assert str(retained.draft_id) == alpha["draft_id"]
