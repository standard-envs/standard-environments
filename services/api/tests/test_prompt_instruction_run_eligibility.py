"""Listing metadata preserves full selections and identifies executable changes."""

from uuid import UUID

import pytest
from prompt_workspace_helpers import _linked, _listing, _put
from test_plugin_runs_api import ADMIN
from test_prompt_instruction_saves_api import FOLDER, STEPS, _step_instructions
from test_repo_imports_api import repo as repo  # noqa: F401

from ge_api.db.tables import TaskDraft
from ge_api.services.authoring import write_draft_file
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("changed", ["none", "root", "step", "legacy", "grader"])
async def test_listing_identifies_changed_declared_instructions(
    client, session, bundle_storage, users, repo, changed
):
    """Only exact declared prompt changes make a linked draft eligible for Run."""
    if changed != "root":
        _step_instructions(repo, with_root=True)
    benchmark, _ = await _linked(client, repo, manifest=None)
    path = "instruction.md" if changed == "root" else STEPS[0]
    saved = await _put(client, benchmark, f"{FOLDER}/{path}", b"Changed prompt.\n")
    assert saved.status_code == 200, saved.text
    if changed not in ("root", "step"):
        restored = await _put(
            client, benchmark, f"{FOLDER}/{path}", f"Original {path}.\n".encode()
        )
        assert restored.status_code == 200, restored.text
        if changed != "none":
            draft_id = UUID(saved.json()["draft_id"])
            draft = await session.get_one(TaskDraft, draft_id)
            await write_draft_file(
                session,
                bundle_storage,
                Principal(user_id=ADMIN, role=Role.ADMIN),
                draft_id,
                "instruction.md" if changed == "legacy" else "tests/test.sh",
                "Other change.\n",
                expected_revision=draft.current_revision_id,
            )
            # A declared save links the existing generic draft, then resets its prompt.
            assert (
                await _put(client, benchmark, f"{FOLDER}/{path}", b"Link.\n")
            ).status_code == 200
            assert (
                await _put(
                    client,
                    benchmark,
                    f"{FOLDER}/{path}",
                    f"Original {path}.\n".encode(),
                )
            ).status_code == 200
    listed = await _listing(client, benchmark)
    assert listed.status_code == 200, listed.text
    alpha = next(row for row in listed.json()["tasks"] if row["folder"] == FOLDER)
    assert alpha["instruction_edited"] is (changed in ("root", "step"))
    assert alpha["edited"] is (changed != "none")
