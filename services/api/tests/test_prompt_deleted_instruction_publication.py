"""Preserved draft instruction deletions use GitHub's nullable tree entries."""

import base64
import json
from uuid import UUID

import httpx
import pytest
from prompt_workspace_helpers import _listing, _put, committed
from test_prompt_current_instruction_recovery import (
    deleted_current_step as deleted_current_step,
)
from test_prompt_instruction_saves_api import FOLDER, STEPS
from test_prompt_lock_order import session as session
from test_prompt_pull_requests_api import FakeWrites, _push
from test_repo_imports_api import COMMIT, REPO, _import
from test_repo_imports_api import repo as repo  # noqa: F401

from ge_api.db.tables import RepoBenchmark, TaskDraft


@pytest.mark.parametrize("state", ["deleted", "empty", "conflict", "landed"])
async def test_rebased_instruction_deletion_can_be_published(
    client,
    session,
    repo,
    api_app,
    deleted_current_step,
    state,
):
    """Publish deletions without blobs, preserving conflicts and empty files."""
    benchmark, old_draft, old_revision, factory = deleted_current_step
    async with factory() as check:
        source = str((await check.get_one(RepoBenchmark, UUID(benchmark))).source_id)
    (repo.folders[FOLDER] / STEPS[1]).write_text("New imported report.\n")
    repo.install(committed(repo))
    imported = await _import(client, source)
    assert imported.status_code == 202, imported.text
    await session.commit()
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    alpha = next(task for task in listing.json()["tasks"] if task["folder"] == FOLDER)
    assert alpha["draft_id"] != old_draft
    deleted_path, other_path = [f"{FOLDER}/{step}" for step in STEPS]
    if state == "empty":
        saved = await _put(client, benchmark, deleted_path, b"")
        assert saved.status_code == 200, saved.text
        alpha["revision_id"] = saved.json()["revision_id"]
    writes = FakeWrites()
    writes.install(api_app)
    if state in {"conflict", "landed"}:
        github = api_app.state.github_app._client
        tree = (
            await github.get(f"https://api.github.com{REPO}/git/trees/{COMMIT}")
        ).json()["tree"]
        if state == "landed":
            tree = [entry for entry in tree if entry["path"] != deleted_path]
        else:
            tree = [
                {**entry, "sha": "a" * 40} if entry["path"] == deleted_path else entry
                for entry in tree
            ]
        head = "e" * 40
        writes.refs["main"] = head
        original = github._transport.handler

        def moved(request):
            """Serve a production-shaped changed upstream tree at its new commit."""
            if request.url.path == f"{REPO}/git/trees/{head}":
                return httpx.Response(
                    200, json={"sha": head, "tree": tree, "truncated": False}
                )
            return original(request)

        github._transport.handler = moved
    pushed = await _push(client, benchmark)
    if state == "conflict":
        assert pushed.status_code == 409, pushed.text
        assert "changed on main" in pushed.text and deleted_path in pushed.text
        assert writes.sent("POST", "/git/blobs") == []
        assert writes.sent("POST", "/git/trees") == []
    else:
        assert pushed.status_code == 200, pushed.text
        expected = [other_path] if state == "landed" else [deleted_path, other_path]
        assert sorted(pushed.json()["files"]) == sorted(expected)
        [tree_request] = writes.sent("POST", "/git/trees")
        files = {
            entry["path"]: entry for entry in json.loads(tree_request.content)["tree"]
        }
        blobs = [
            base64.b64decode(json.loads(request.content)["content"])
            for request in writes.sent("POST", "/git/blobs")
        ]
        assert b"Preserve other step.\n" in blobs
        if state == "deleted":
            assert files[deleted_path]["sha"] is None
            assert files[deleted_path]["mode"] == "100644"
            assert blobs == [b"Preserve other step.\n"]
        elif state == "empty":
            assert files[deleted_path]["sha"] is not None
            assert b"" in blobs
        else:
            assert deleted_path not in files
            assert blobs == [b"Preserve other step.\n"]
    async with factory() as check:
        assert (
            str((await check.get_one(TaskDraft, UUID(old_draft))).current_revision_id)
            == old_revision
        )
        assert (
            str(
                (
                    await check.get_one(TaskDraft, UUID(alpha["draft_id"]))
                ).current_revision_id
            )
            == alpha["revision_id"]
        )
