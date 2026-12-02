"""Executable instruction edits work with and without a task root instruction."""

import base64
import json
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import _files, _linked, _listing, _put, committed
from plugin_runs_api_support import ADMIN
from prompt_pull_requests_api_support import FakeWrites, _push
from test_repo_imports_api import _import
from test_repo_imports_api import repo as repo  # noqa: F401
from repo_sources_api_support import STRANGER
from task_qa_api_support import qa as qa  # noqa: F401
from test_task_qa_prompt_selection import conversation
from task_qa_prompt_sources_support import read_selected

from ge_api.db.tables import PromptWorkspace, PromptWorkspaceDraft, Task, TaskDraft
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.authoring import write_draft_file
from ge_api.services.task_tree import ManifestReadBudget, TaskTreeUnavailable
from ge_api.testing import as_user
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.identity import Principal, Role

FOLDER = "evals/tasks/alpha"
STEPS = ("steps/review/instruction.md", "steps/report/instruction.md")


def _step_instructions(repo, with_root: bool) -> None:
    """Declare two executable steps before the production importer builds bundles."""
    for folder in repo.folders.values():
        if not with_root:
            (folder / "instruction.md").unlink()
        config = folder / "task.toml"
        config.write_text(
            config.read_text()
            + '\n[[steps]]\nname = "review"\n[[steps]]\nname = "report"\n'
        )
        for path in STEPS:
            instruction = folder / path
            instruction.parent.mkdir(parents=True)
            instruction.write_text(f"Original {path}.\n")
    repo.install()


async def _alpha(client, benchmark):
    """Read alpha's persisted workspace state through the production listing API."""
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    return next(task for task in listing.json()["tasks"] if task["folder"] == FOLDER)












async def _saved_legacy_instruction(client, session, storage, repo, relative):
    """Retain an old accepted instruction edit beside a current executable step."""
    _step_instructions(repo, with_root=True)
    legacy = repo.folders[FOLDER] / relative
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("Original legacy instruction.\n")
    repo.install()
    benchmark, _ = await _linked(client, repo, manifest=None)
    path = f"{FOLDER}/{relative}"
    fresh = await _put(client, benchmark, path, b"Must not create a legacy edit.\n")
    assert fresh.status_code == 422, fresh.text
    saved = await _put(
        client, benchmark, f"{FOLDER}/{STEPS[0]}", b"Saved active step.\n"
    )
    assert saved.status_code == 200, saved.text
    draft_id = UUID(saved.json()["draft_id"])
    draft = await session.get_one(TaskDraft, draft_id)
    await write_draft_file(
        session,
        storage,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        draft_id,
        relative,
        "Saved legacy instruction.\n",
        expected_revision=draft.current_revision_id,
    )
    await session.commit()
    return benchmark, path, draft_id
















async def test_configuration_cache_remains_bounded_and_verifies_each_entry(
    bundle_storage, monkeypatch
) -> None:
    """Shared config bytes are read once; cached bytes still obey size and caps."""
    data = b'[[steps]]\nname = "review"\n'
    stored = await bundle_storage.put_bytes(data)
    entry = LayerEntry("task.toml", stored.digest, len(data), mode=0o644)
    budget = ManifestReadBudget()
    original = bundle_storage.get_prefix
    reads = []

    async def observe(key, max_bytes):
        """Retain actual configuration transfers through the bounded reader."""
        reads.append((key, max_bytes))
        return await original(key, max_bytes)

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    assert await budget.read_file(bundle_storage, entry, max_bytes=len(data)) == data
    assert await budget.read_file(bundle_storage, entry, max_bytes=len(data)) == data
    assert reads == [(entry.digest, len(data) + 1)]
    with pytest.raises(TaskTreeUnavailable, match="size cap"):
        await budget.read_file(bundle_storage, entry, max_bytes=len(data) - 1)
    with pytest.raises(TaskTreeUnavailable, match="recorded size"):
        await budget.read_file(
            bundle_storage, replace(entry, size=len(data) - 1), max_bytes=len(data)
        )
    with pytest.raises(TaskTreeUnavailable, match="size cap"):
        await budget.read_file(bundle_storage, replace(entry, size=1), max_bytes=1)
    assert len(reads) == 1
    with budget.working_set():
        assert not budget.manifests and not budget.files
        assert (
            await budget.read_file(bundle_storage, entry, max_bytes=len(data)) == data
        )
    assert not budget.files
    assert len(reads) == 2
