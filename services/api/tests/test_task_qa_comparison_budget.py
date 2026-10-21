"""Comparison working sets release full task inputs after deriving frozen metadata."""

from uuid import UUID, uuid4
from weakref import WeakValueDictionary

import pytest
from prompt_workspace_helpers import _linked, _listing, _put
from test_plugin_runs_api import ADMIN
from test_prompt_workspaces_api import _view
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_prompt_sources import read_selected

from ge_api.services.authoring import create_or_resume_draft, write_draft_file
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("lane", ["repository", "collection"])
@pytest.mark.parametrize("edit_other_tasks", [False, True])
async def test_comparison_releases_full_inputs_between_tasks(
    client, session, bundle_storage, qa, repo, monkeypatch, lane, edit_other_tasks
):
    """Freeze all selected arms while releasing each task's manifest/config inputs."""
    benchmark, _ = await _linked(client, repo)
    listing = await _listing(client, benchmark, ADMIN)
    assert listing.status_code == 200, listing.text
    tasks = listing.json()["tasks"]
    assert len(tasks) >= 2
    selected = (
        tasks[0]["instruction_paths"][0]
        if lane == "repository"
        else f"{tasks[0]['task_id']}/instruction.md"
    )
    if lane == "repository":
        view = await _view(client, benchmark, {"open_paths": [selected]}, ADMIN)
        assert view.status_code == 200, view.text
        body = {"benchmark_id": benchmark}
    else:
        body = {
            "context": {
                "task_ids": [task["task_id"] for task in tasks],
                "editable_paths": [selected],
            }
        }
    response = await client.post("/task-qa/sessions", headers=as_user(ADMIN), json=body)
    assert response.status_code == 201, response.text
    row = response.json()
    turn, runtime, headers, read = await read_selected(client, session, row, selected)
    proposed = await client.post(
        runtime + "/tools",
        headers=headers,
        json={
            "turn_id": turn["turn_id"],
            "name": "prepare_proposal",
            "arguments": {
                "request_id": str(uuid4()),
                "rationale": "Clarify the instruction",
                "changes": [
                    {
                        "path": selected,
                        "base_digest": read["digest"],
                        "content": "Inspect the evidence carefully.\n",
                    }
                ],
            },
        },
    )
    assert proposed.status_code == 200, proposed.text
    proposal_id = UUID(proposed.json()["proposal_id"])
    route = f"/task-qa/sessions/{row['session_id']}/proposals/{proposal_id}"
    approved = await client.post(route + "/approve", headers=as_user(ADMIN))
    assert approved.status_code == 200, approved.text
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    for task in tasks[1:] if edit_other_tasks else []:
        if lane == "repository":
            saved = await _put(
                client,
                benchmark,
                task["instruction_paths"][0],
                b"Prior instruction edit.\n",
                ADMIN,
            )
            assert saved.status_code == 200, saved.text
        else:
            draft = await create_or_resume_draft(
                session, bundle_storage, principal, UUID(task["task_id"])
            )
            await write_draft_file(
                session,
                bundle_storage,
                principal,
                draft.draft_id,
                "instruction.md",
                "Prior instruction edit.\n",
                expected_revision=draft.current_revision_id,
            )
    await session.commit()
    from ge_api.services import task_qa_comparisons as comparisons
    from ge_api.services.task_tree import ManifestReadBudget
    from ge_core.layer_manifest import LayerEntry

    class TrackedEntry(LayerEntry):
        """Observe one actual returned manifest entry until callers release it."""

    live = WeakValueDictionary()
    peak_live = 0
    budget = ManifestReadBudget()
    peak_manifests = 0
    original = budget.read

    async def observe(storage, digests):
        """Measure only the comparison working set after each real manifest read."""
        nonlocal peak_manifests, peak_live
        result = await original(storage, digests)
        for digest, entries in result.items():
            if not isinstance(entries[0], TrackedEntry):
                first = entries[0]
                observed = TrackedEntry(
                    first.path, first.digest, first.size, first.directory, first.mode
                )
                live[id(observed)] = observed
                budget.manifests[digest] = result[digest] = (observed, *entries[1:])
        peak_live = max(peak_live, len(live))
        peak_manifests = max(peak_manifests, len(budget.manifests))
        return result

    monkeypatch.setattr(budget, "read", observe)
    monkeypatch.setattr(comparisons, "ManifestReadBudget", lambda: budget)
    response = await client.post(route + "/experiment", headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    expected_drafts = tasks if lane == "collection" or edit_other_tasks else tasks[:1]
    assert set(response.json()["task_drafts"]) == {
        task["task_id"] for task in expected_drafts
    }
    assert set(response.json()["task_ids"]) == {task["task_id"] for task in tasks}
    assert len(response.json()["prompt_diffs"]) == (
        len(tasks) if edit_other_tasks else 1
    )
    assert peak_manifests <= 2
    assert peak_live <= 2
    assert not live
    assert budget.manifests == {} and budget.files == {}
