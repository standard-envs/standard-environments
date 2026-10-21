"""Retained added instructions can be reviewed, removed and pushed as additions."""

import base64
import json
from uuid import UUID

import pytest
from prompt_workspace_helpers import _files, _linked, _listing, _put
from test_plugin_runs_api import ADMIN
from test_prompt_instruction_saves_api import FOLDER, STEPS, _step_instructions
from test_prompt_pull_requests_api import FakeWrites, _push
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import STRANGER

from ge_api.db.tables import DraftRevision, TaskDraft
from ge_api.services.authoring import (
    AuthoringValidationError,
    create_or_resume_new_draft,
    delete_draft_file,
)
from ge_api.testing import as_user
from ge_core.bundle import bundle_entries
from ge_core.ports.identity import Principal, Role


async def added_instruction(client, session, repo, relative):
    """Link a real task draft and add absent bytes through the draft file API."""
    _step_instructions(repo, with_root=False)
    benchmark, _ = await _linked(client, repo, manifest=None)
    active = f"{FOLDER}/{STEPS[0]}"
    saved = await _put(client, benchmark, active, b"Saved active step.\n")
    assert saved.status_code == 200, saved.text
    draft = await session.get_one(TaskDraft, UUID(saved.json()["draft_id"]))
    added = await client.put(
        f"/drafts/{draft.draft_id}/files/{relative}",
        headers=as_user(ADMIN),
        json={
            "content": "Added legacy instruction.\n",
            "expected_revision_id": str(draft.current_revision_id),
        },
    )
    assert added.status_code == 200, added.text
    return benchmark, f"{FOLDER}/{relative}", draft.draft_id


@pytest.mark.parametrize("relative", ["instruction.md", "steps/legacy/instruction.md"])
@pytest.mark.parametrize("action", ["save", "discard", "push"])
async def test_added_legacy_instruction_can_be_recovered(
    client,
    session,
    users,
    repo,
    api_app,
    bundle_storage,
    relative,
    action,
):
    """Existing added files retain exact save/discard/push semantics and access."""
    benchmark, path, draft_id = await added_instruction(client, session, repo, relative)
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    [unlisted] = [file for file in listing.json()["unlisted"] if file["path"] == path]
    assert unlisted["instruction_recovery"] is True
    opened = await client.get(_files(benchmark, path), headers=as_user(ADMIN))
    assert opened.status_code == 200, opened.text
    assert opened.text == "Added legacy instruction.\n"
    assert (
        await client.get(_files(benchmark, path), headers=as_user(STRANGER))
    ).status_code == 404
    arbitrary = f"{FOLDER}/steps/arbitrary/instruction.md"
    assert (
        await _put(client, benchmark, arbitrary, b"No new access.\n")
    ).status_code == 422
    if action == "save":
        saved = await _put(client, benchmark, path, b"")
        assert saved.status_code == 200, saved.text
        assert saved.json()["edited"]
        assert (
            await client.get(_files(benchmark, path), headers=as_user(ADMIN))
        ).text == ""
    elif action == "discard":
        discarded = await client.delete(_files(benchmark, path), headers=as_user(ADMIN))
        assert discarded.status_code == 204, discarded.text
        listing = await _listing(client, benchmark)
        assert listing.status_code == 200, listing.text
        assert path not in [file["path"] for file in listing.json()["unlisted"]]
        draft = await session.get_one(TaskDraft, draft_id, populate_existing=True)
        revision = await session.get_one(DraftRevision, draft.current_revision_id)
        entries = await bundle_entries(bundle_storage, revision.manifest_digest)
        assert relative not in {entry.path for entry in entries}
        assert (
            await _put(client, benchmark, path, b"Cannot recreate.\n")
        ).status_code == 422
    else:
        writes = FakeWrites()
        writes.install(api_app)
        pushed = await _push(client, benchmark)
        assert pushed.status_code == 200, pushed.text
        assert set(pushed.json()["files"]) == {path, f"{FOLDER}/{STEPS[0]}"}
        [tree] = writes.sent("POST", "/git/trees")
        assert path in {entry["path"] for entry in json.loads(tree.content)["tree"]}
        assert {
            base64.b64decode(json.loads(r.content)["content"])
            for r in writes.sent("POST", "/git/blobs")
        } == {b"Added legacy instruction.\n", b"Saved active step.\n"}
    active = await client.get(
        _files(benchmark, f"{FOLDER}/{STEPS[0]}"), headers=as_user(ADMIN)
    )
    assert active.status_code == 200 and active.text == "Saved active step.\n"
    other = await client.get(
        _files(benchmark, f"{FOLDER}/{STEPS[1]}"), headers=as_user(ADMIN)
    )
    assert other.status_code == 200 and other.text == f"Original {STEPS[1]}.\n"


@pytest.mark.parametrize(
    "kind,allow",
    [
        ("committed", False),
        ("new", False),
        ("unlinked", False),
        ("committed", True),
        ("new", True),
    ],
)
async def test_required_committed_and_new_task_roots_cannot_be_deleted(
    client,
    session,
    users,
    repo,
    bundle_storage,
    kind,
    allow,
):
    """Retained-addition recovery does not loosen required root deletion."""
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    if kind == "new":
        draft = await create_or_resume_new_draft(
            session,
            bundle_storage,
            principal,
            org="root-control",
            name="new-root",
        )
        draft_id, revision_id = draft.draft_id, draft.current_revision_id
    else:
        _step_instructions(repo, with_root=kind == "committed")
        benchmark, _ = await _linked(client, repo, manifest=None)
        if kind == "unlinked":
            listing = await _listing(client, benchmark)
            task_id = listing.json()["tasks"][0]["task_id"]
            opened = await client.post(
                f"/tasks/{task_id}/drafts", headers=as_user(ADMIN)
            )
            assert opened.status_code == 200, opened.text
            draft_id = UUID(opened.json()["draft_id"])
            row = await session.get_one(TaskDraft, draft_id)
            added = await client.put(
                f"/drafts/{draft_id}/files/instruction.md",
                headers=as_user(ADMIN),
                json={
                    "content": "Added unlinked root.\n",
                    "expected_revision_id": str(row.current_revision_id),
                },
            )
            assert added.status_code == 200, added.text
            row = await session.get_one(TaskDraft, draft_id, populate_existing=True)
        else:
            saved = await _put(
                client, benchmark, f"{FOLDER}/{STEPS[0]}", b"Saved step.\n"
            )
            assert saved.status_code == 200, saved.text
            row = await session.get_one(TaskDraft, UUID(saved.json()["draft_id"]))
        draft_id, revision_id = row.draft_id, row.current_revision_id
    with pytest.raises(AuthoringValidationError, match="required"):
        await delete_draft_file(
            session,
            bundle_storage,
            principal,
            draft_id,
            "instruction.md",
            expected_revision=revision_id,
            allow_missing_base_root=allow,
        )
