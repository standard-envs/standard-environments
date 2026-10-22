"""QA discovers runnable inputs and refuses unrelated immutable draft changes."""

from uuid import UUID

import pytest
from test_custom_benchmarks_api import BODY, _create
from test_plugin_runs_api import ADMIN
from test_prompt_lock_order import session as session
from test_prompt_reimport_recovery import FOLDER
from test_prompt_reimport_recovery import retained_reimport as retained_reimport
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import candidate
from test_task_qa_api import qa as qa  # noqa: F401

from ge_api.db.tables import Task, TaskDraft
from ge_api.services.authoring import _stored_harbor_digest, create_or_resume_draft
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("retained_reimport", ["declared-step"], indirect=True)
async def test_retained_conflict_marks_its_file_unavailable_without_blocking_qa(
    client, session, qa, retained_reimport
):
    """A retained old draft makes only its own declared path unavailable to edit."""
    benchmark, path, _, _, _, _, _ = retained_reimport
    listing = await client.get(
        f"/custom-benchmarks/{benchmark}/prompts", headers=as_user(ADMIN)
    )
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["rebase_conflict"]
    task = next(task for task in body["tasks"] if task["folder"] == FOLDER)
    assert path in task["instruction_paths"]
    ticked = await client.put(
        f"/custom-benchmarks/{benchmark}/prompts/view",
        headers=as_user(ADMIN),
        json={"open_paths": [path], "selected_task_ids": []},
    )
    assert ticked.status_code == 200, ticked.text
    created = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={"benchmark_id": benchmark, "context": {"task_ids": [task["task_id"]]}},
    )
    assert created.status_code == 201, created.text
    context = created.json()["context"]
    assert path not in context["editable_paths"]
    assert context["unavailable_prompts"] == [
        {"path": path, "reason": "Recover its retained edits in Prompts first"}
    ]


@pytest.fixture(params=[False, True], ids=["my-tasks", "collection"])
async def approved_step_draft(request, client, session, qa, bundle_storage, tmp_path):
    """Approve a real step edit beside a manual non-executable root delta."""
    task_id = UUID(qa[1]["task_ids"][0])
    task = await session.get_one(Task, task_id)
    root = tmp_path / task.name
    (root / "task.toml").write_text(
        'name = "acme/widget"\n[[steps]]\nname = "review"\n'
    )
    step = root / "steps/review/instruction.md"
    step.parent.mkdir(parents=True)
    step.write_text("Do the thing.\n")
    task.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
    task.digest = await _stored_harbor_digest(bundle_storage, task.archive_digest)
    await session.commit()
    benchmark = None
    if request.param:
        benchmark = (
            await _create(
                client,
                {**BODY, "tasks": [{"task_id": str(task_id), "digest": task.digest}]},
                user=ADMIN,
            )
        )["benchmark_id"]
    context = {
        "task_ids": [str(task_id)],
        "editable_paths": [f"{task_id}/steps/review/instruction.md"],
    }
    created = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={"benchmark_id": benchmark, "context": context},
    )
    assert created.status_code == 201, created.text
    draft = await create_or_resume_draft(
        session, bundle_storage, Principal(user_id=ADMIN, role=Role.ADMIN), task_id
    )
    await session.commit()
    manual = await client.put(
        f"/drafts/{draft.draft_id}/files/instruction.md",
        headers=as_user(ADMIN),
        json={
            "content": "Keep this non-running root edit.\n",
            "expected_revision_id": str(draft.current_revision_id),
        },
    )
    assert manual.status_code == 200, manual.text
    route = await candidate(client, session, (created.json(), context))
    approved = await client.post(route + "/approve", headers=as_user(ADMIN))
    assert approved.status_code == 200, approved.text
    draft = await session.get_one(TaskDraft, draft.draft_id, populate_existing=True)
    return task_id, draft.draft_id, draft.current_revision_id, route
