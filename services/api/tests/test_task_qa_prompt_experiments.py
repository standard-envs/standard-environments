"""Prompt comparisons admit only the instructions Harbor executes for each task."""

from uuid import UUID, uuid4

import pytest
from prompt_workspace_helpers import _linked, _listing
from test_plugin_runs_api import ADMIN
from test_prompt_workspaces_api import _view
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_prompt_sources import read_selected

from ge_api.db.tables import Task
from ge_api.db.tables.task_qa import TaskQaProposal
from ge_api.services.authoring import (
    _stored_harbor_digest,
    create_or_resume_draft,
    write_draft_file,
)
from ge_api.services.task_qa_comparisons import comparison_diffs
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role

DECLARED = "steps/review/instruction.md"
UNDECLARED = "steps/unused/instruction.md"


def _declare_step(root):
    """Retain an unused root and stray step beside the one executable step."""
    root.mkdir(parents=True, exist_ok=True)
    config = root / "task.toml"
    if not config.exists():
        config.write_text(
            '[metadata]\nname = "widget"\n[environment]\nbuild_timeout_sec = 10\n'
        )
    config.write_text(config.read_text() + '\n[[steps]]\nname = "review"\n')
    for path in (DECLARED, UNDECLARED):
        instruction = root / path
        instruction.parent.mkdir(parents=True, exist_ok=True)
        instruction.write_text(f"Original {path}.\n")


@pytest.mark.parametrize("lane", ["collection", "repository"])
@pytest.mark.parametrize("unrelated", [UNDECLARED, "instruction.md", None])
async def test_experiment_freezes_only_declared_instruction_edits(
    client, session, bundle_storage, tmp_path, qa, repo, lane, unrelated
):
    """Both lanes refuse stray step or unused root edits beside an approved step."""
    if lane == "repository":
        for root in repo.folders.values():
            _declare_step(root)
        repo.install()
        benchmark, _ = await _linked(client, repo, manifest=None)
        listing = await _listing(client, benchmark, ADMIN)
        assert listing.status_code == 200, listing.text
        task = next(
            task
            for task in listing.json()["tasks"]
            if task["folder"] == "evals/tasks/alpha"
        )
        task_id = UUID(task["task_id"])
        selected = f"{task['folder']}/{DECLARED}"
        saved = await _view(client, benchmark, {"open_paths": [selected]}, ADMIN)
        assert saved.status_code == 200, saved.text
        body = {"benchmark_id": benchmark}
    else:
        task_id = UUID(qa[1]["task_ids"][0])
        task = await session.get_one(Task, task_id)
        root = tmp_path / "widget"
        _declare_step(root)
        task.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
        task.digest = await _stored_harbor_digest(bundle_storage, task.archive_digest)
        await session.commit()
        selected = f"{task_id}/{DECLARED}"
        body = {"context": {"task_ids": [str(task_id)], "editable_paths": [selected]}}
    created = await client.post("/task-qa/sessions", headers=as_user(ADMIN), json=body)
    assert created.status_code == 201, created.text
    row = created.json()
    turn, runtime, headers, read = await read_selected(client, session, row, selected)
    proposed = await client.post(
        runtime + "/tools",
        headers=headers,
        json={
            "turn_id": turn["turn_id"],
            "name": "prepare_proposal",
            "arguments": {
                "request_id": str(uuid4()),
                "rationale": "Clarify the executed step",
                "changes": [
                    {
                        "path": selected,
                        "base_digest": read["digest"],
                        "content": "Check the evidence before reporting.\n",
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
    draft = await create_or_resume_draft(session, bundle_storage, principal, task_id)
    if unrelated is not None:
        draft = await write_draft_file(
            session,
            bundle_storage,
            principal,
            draft.draft_id,
            unrelated,
            "Unrelated edited instruction bytes.\n",
            expected_revision=draft.current_revision_id,
        )
    await session.commit()
    response = await client.post(route + "/experiment", headers=as_user(ADMIN))
    assert response.status_code == (409 if unrelated is not None else 200), (
        response.text
    )
    if unrelated is not None:
        expected = (
            "Remove unrelated skill or unlisted edits before this prompt comparison"
            if lane == "repository"
            else "This draft also changes code or grading; use a prompt-only draft"
        )
        assert response.json()["detail"] == expected
        proposal = await session.get_one(
            TaskQaProposal, proposal_id, populate_existing=True
        )
        assert proposal.experiment == {}
    else:
        assert response.json()["task_drafts"][str(task_id)][
            "expected_revision_id"
        ] == str(draft.current_revision_id)
    diffs = await comparison_diffs(
        session,
        bundle_storage,
        {
            str(task_id): {
                "draft_id": str(draft.draft_id),
                "expected_revision_id": str(draft.current_revision_id),
            }
        },
    )
    assert [diff["path"] for diff in diffs] == [f"{task_id}/{DECLARED}"]
    assert "Check the evidence before reporting." in diffs[0]["diff"]
