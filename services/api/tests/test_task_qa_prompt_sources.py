"""Prompt citations retain the authorized bytes even after their workspace changes."""

from uuid import UUID, uuid4

import pytest
from test_plugin_runs_api import ADMIN
from test_prompt_workspaces_api import ORCHESTRATOR, _linked, _put
from test_repo_imports_api import _imports
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import message, runtime
from test_task_qa_api import qa as qa
from test_task_tree_api import _published_task

from ge_api.db.tables.task_qa import TaskQaTurn
from ge_api.services.authoring import (
    _stored_harbor_digest,
    create_or_resume_draft,
    write_draft_file,
)
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.scrubber import scrub


async def read_selected(client, session, row, path):
    """Use the real runtime tool transaction so the cited source must survive reload."""
    turn, _ = await message(client, row)
    route, headers = await runtime(session, row)
    assert (await client.post(route + "/next", headers=headers)).status_code == 200
    response = await client.post(
        route + "/tools",
        headers=headers,
        json={
            "turn_id": turn["turn_id"],
            "name": "read_prompt",
            "arguments": {"path": path},
        },
    )
    assert response.status_code == 200, response.text
    return turn, route, headers, response.json()


async def assert_retained(client, session, storage, row, turn, value):
    """A persisted citation grants only its owner's exact source, with masked text."""
    source = value["source"]
    prefix = f"/task-qa/{row['session_id']}/turns/{turn['turn_id']}/sources/"
    assert source["url"].startswith(prefix)
    saved = await session.get(TaskQaTurn, UUID(turn["turn_id"]), populate_existing=True)
    assert source in saved.evidence
    route = (
        f"/task-qa/sessions/{row['session_id']}/turns/{turn['turn_id']}"
        f"/sources/{source['source_id']}"
    )
    response = await client.get(route, headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    assert response.json()["content"] == scrub(value["content"])
    assert response.json()["source"] == source
    with storage.open_reader(
        source["digest"], expected_size=source["size_bytes"]
    ) as stream:
        assert stream.read() == value["content"].encode()
    assert (
        await client.get(route, headers=as_user("dev-contributor"))
    ).status_code == 404
    assert (
        await client.get(route.rsplit("/", 1)[0] + "/unknown", headers=as_user(ADMIN))
    ).status_code == 404
    assert (
        await client.get(
            route.replace(turn["turn_id"], str(uuid4())), headers=as_user(ADMIN)
        )
    ).status_code == 404


@pytest.mark.parametrize("relative", ["instruction.md", "steps/review/instruction.md"])
async def test_draft_prompt_citation_survives_edit_or_approval(
    client, session, bundle_storage, tmp_path, qa, relative
):
    """Root approval and a manual step edit both leave their earlier read intact."""
    task = await _published_task(
        session,
        bundle_storage,
        tmp_path,
        contributor_id=ADMIN,
        visibility=TaskVisibility.PRIVATE,
        name="cited-prompt",
    )
    file = tmp_path / "cited-prompt" / relative
    file.parent.mkdir(parents=True, exist_ok=True)
    if relative.startswith("steps/"):
        config = tmp_path / "cited-prompt" / "task.toml"
        config.write_text(config.read_text() + '\n[[steps]]\nname = "review"\n')
    secret = "sk-proj-" + "A1b2C3d4E5f6G7h8" * 4
    file.write_text("Retained private prompt " + secret)
    task.archive_digest = (
        await bundle_storage.put_dir_layered(tmp_path / "cited-prompt")
    ).digest
    task.digest = await _stored_harbor_digest(bundle_storage, task.archive_digest)
    await session.commit()
    path = f"{task.task_id}/{relative}"
    created = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={"context": {"task_ids": [str(task.task_id)], "editable_paths": [path]}},
    )
    assert created.status_code == 201, created.text
    row = created.json()
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    draft = await create_or_resume_draft(
        session, bundle_storage, principal, task.task_id
    )
    await session.commit()
    turn, route, headers, value = await read_selected(client, session, row, path)
    if relative == "instruction.md":
        proposal = await client.post(
            route + "/tools",
            headers=headers,
            json={
                "turn_id": turn["turn_id"],
                "name": "prepare_proposal",
                "arguments": {
                    "request_id": str(uuid4()),
                    "rationale": "Improve prompt",
                    "changes": [
                        {
                            "path": path,
                            "base_digest": value["digest"],
                            "content": "Approved replacement.",
                        }
                    ],
                },
            },
        )
        assert proposal.status_code == 200, proposal.text
        approved = await client.post(
            f"/task-qa/sessions/{row['session_id']}/proposals/{proposal.json()['proposal_id']}/approve",
            headers=as_user(ADMIN),
        )
        assert approved.status_code == 200, approved.text
    else:
        await write_draft_file(
            session,
            bundle_storage,
            principal,
            draft.draft_id,
            relative,
            "Manual replacement.",
            expected_revision=draft.current_revision_id,
        )
        await session.commit()
    completed = await client.post(
        route + "/events",
        headers=headers,
        json={
            "event_id": str(uuid4()),
            "turn_id": turn["turn_id"],
            "kind": "completed",
            "payload": {},
        },
    )
    assert completed.status_code == 200, completed.text
    updated = await client.put(
        f"/task-qa/sessions/{row['session_id']}/context",
        headers=as_user(ADMIN),
        json={"expected_revision": row["context_revision"], "context": {}},
    )
    assert updated.status_code == 200, updated.text
    await assert_retained(client, session, bundle_storage, row, turn, value)


@pytest.mark.parametrize("path", [ORCHESTRATOR, "evals/tasks/alpha/instruction.md"])
async def test_repository_prompt_citation_survives_edit_without_proposal(
    client, session, bundle_storage, qa, repo, path
):
    """Repository skills and instructions retain their read without any proposal."""
    benchmark, source = await _linked(client, repo)
    imported = await _imports(client, source)
    assert imported[0]["state"] == "done", str(imported)
    ticked = await client.put(
        f"/custom-benchmarks/{benchmark}/prompts/view",
        headers=as_user(ADMIN),
        json={"open_paths": [path], "selected_task_ids": []},
    )
    assert ticked.status_code == 200, ticked.text
    created = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={
            "benchmark_id": benchmark,
            "context": {"task_ids": [task["task_id"] for task in imported[0]["tasks"]]},
        },
    )
    assert created.status_code == 201, created.text
    row = created.json()
    turn, _, _, value = await read_selected(client, session, row, path)
    changed = await _put(client, benchmark, path, b"New workspace prompt.\n")
    assert changed.status_code == 200, changed.text
    await assert_retained(client, session, bundle_storage, row, turn, value)
    assert value["source"]["commit"]
