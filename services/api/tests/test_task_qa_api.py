"""Conversation isolation, event fencing, approval and prompt-only boundaries."""

from __future__ import annotations

import hashlib
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_plugin_runs_api import ADMIN, CODEX_PICK, _credential
from test_task_tree_api import _published_task

from ge_api.db.tables import TaskDraft
from ge_api.db.tables.task_qa import TaskQaEvent, TaskQaSession
from ge_api.services import plugin_runs
from ge_api.services.task_qa import digest
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


@pytest.fixture
async def qa(client, session, users, bundle_storage, tmp_path, monkeypatch):
    """A real private bundle and configured admin plugin, without any model call."""

    async def admit(*args, **kwargs):
        """Catalog admission is covered by plugin settings tests."""
        return {}

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", admit)
    credential = await _credential(client)
    response = await client.put(
        "/settings/plugins/task-qa",
        json={"launch": "admins", **CODEX_PICK, "credential_id": credential},
        headers=as_user(ADMIN),
    )
    assert response.status_code == 200, response.text
    task = await _published_task(
        session,
        bundle_storage,
        tmp_path,
        contributor_id=ADMIN,
        visibility=TaskVisibility.PRIVATE,
    )
    from ge_api.services.authoring import _stored_harbor_digest

    task.digest = await _stored_harbor_digest(bundle_storage, task.archive_digest)
    await session.commit()
    context = {
        "task_ids": [str(task.task_id)],
        "group_ids": [],
        "analysis_ids": [],
        "editable_paths": [f"{task.task_id}/instruction.md"],
    }
    response = await client.post(
        "/task-qa/sessions", json={"context": context}, headers=as_user(ADMIN)
    )
    assert response.status_code == 201, response.text
    return response.json(), context


async def message(client, row):
    """Submit a concrete question under an idempotency key."""
    body = {
        "request_id": str(uuid4()),
        "message": "Why did this task fail?",
        "context_revision": row["context_revision"],
    }
    response = await client.post(
        f"/task-qa/sessions/{row['session_id']}/messages",
        json=body,
        headers=as_user(ADMIN),
    )
    assert response.status_code == 200, response.text
    return response.json(), body


async def runtime(session, row):
    """Install the fenced lease the worker persists before starting its container."""
    stored = await session.get(
        TaskQaSession, UUID(row["session_id"]), populate_existing=True
    )
    stored.generation, stored.status = 1, "starting"
    stored.token_hash = hashlib.sha256(b"private-capability").hexdigest()
    await session.commit()
    return f"/task-qa/runtime/{row['session_id']}/1", {
        "X-QA-Capability": "private-capability"
    }


async def test_messages_are_idempotent_and_conversation_is_private(client, session, qa):
    """Response loss cannot charge for a second turn or expose an admin transcript."""
    row, context = qa
    turn, body = await message(client, row)
    path = f"/task-qa/sessions/{row['session_id']}"
    again = await client.post(path + "/messages", json=body, headers=as_user(ADMIN))
    assert again.json()["turn_id"] == turn["turn_id"]
    conflict = await client.post(
        path + "/messages",
        json={**body, "message": "different"},
        headers=as_user(ADMIN),
    )
    assert conflict.status_code == 409
    assert (
        await client.get(path, headers=as_user("dev-contributor"))
    ).status_code == 404
    assert (
        await client.get(path + "/export", headers=as_user("dev-lab"))
    ).status_code == 404
    assert (
        await client.put(
            path + "/context",
            json={"expected_revision": 1, "context": context},
            headers=as_user(ADMIN),
        )
    ).status_code == 409
    assert "token_hash" not in (await client.get(path, headers=as_user(ADMIN))).json()


async def test_event_replay_fences_generations_and_preserves_answer(
    client, session, qa
):
    """Claims and text events replay safely; stale containers cannot append anything."""
    row, _ = qa
    turn, _ = await message(client, row)
    path, headers = await runtime(session, row)
    first = await client.post(path + "/next", headers=headers)
    again = await client.post(path + "/next", headers=headers)
    assert first.json()["turn_id"] == again.json()["turn_id"] == turn["turn_id"]
    event = {
        "event_id": str(uuid4()),
        "turn_id": turn["turn_id"],
        "kind": "text",
        "payload": {"text": "Evidence says "},
    }
    for _ in range(2):
        assert (
            await client.post(path + "/events", json=event, headers=headers)
        ).status_code == 200
    assert (
        await client.post(
            path.replace("/1", "/2") + "/events", json=event, headers=headers
        )
    ).status_code == 401
    assert (
        await client.post(path + "/next", headers={"X-QA-Capability": "wrong"})
    ).status_code == 401
    final = await client.post(
        path + "/events",
        json={
            "event_id": str(uuid4()),
            "turn_id": turn["turn_id"],
            "kind": "completed",
            "payload": {"usage": {"inputTokens": 12}},
        },
        headers=headers,
    )
    assert final.status_code == 200, final.text
    saved = (
        await client.get(
            f"/task-qa/sessions/{row['session_id']}", headers=as_user(ADMIN)
        )
    ).json()
    assert saved["turns"][0]["answer"] == "Evidence says "
    assert saved["turns"][0]["usage"] == {"inputTokens": 12}
    events = list(
        await session.scalars(sa.select(TaskQaEvent).order_by(TaskQaEvent.sequence))
    )
    assert [event.sequence for event in events] == list(range(1, len(events) + 1))


async def test_prompt_proposal_is_isolated_and_approval_is_retry_safe(
    client, session, qa
):
    """The model proposes bytes; only explicit user approval writes the task draft."""
    row, context = qa
    turn, _ = await message(client, row)
    path, headers = await runtime(session, row)
    await client.post(path + "/next", headers=headers)
    selected = context["editable_paths"][0]
    request = {
        "request_id": str(uuid4()),
        "rationale": "Clarify the output format",
        "changes": [
            {
                "path": selected,
                "base_digest": digest(b"Do the thing.\n"),
                "content": "Return a JSON result.\n",
            }
        ],
    }
    response = await client.post(
        path + "/tools",
        json={
            "turn_id": turn["turn_id"],
            "name": "prepare_proposal",
            "arguments": request,
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    proposal = response.json()["proposal_id"]
    draft = await session.scalar(sa.select(TaskDraft))
    initial_revision = draft.current_revision_id
    route = f"/task-qa/sessions/{row['session_id']}/proposals/{proposal}/approve"
    for _ in range(2):
        result = await client.post(route, headers=as_user(ADMIN))
        assert result.status_code == 200, result.text
        assert result.json()["status"] == "approved"
    await session.refresh(draft)
    assert draft.current_revision_id != initial_revision
    first_applied = result.json()["result"]["applied"][0]["revision_id"]
    assert str(draft.current_revision_id) == first_applied


async def test_model_cannot_propose_unselected_files_or_expand_sources(
    client, session, qa
):
    """A runtime capability grants the selected evidence and prompt text only."""
    row, _ = qa
    turn, _ = await message(client, row)
    path, headers = await runtime(session, row)
    await client.post(path + "/next", headers=headers)
    for name, args, expected in (
        ("read_prompt", {"path": "tests/test.py"}, 422),
        ("task_file", {"task_id": str(uuid4()), "path": "instruction.md"}, 404),
        ("approve_proposal", {}, 422),
    ):
        response = await client.post(
            path + "/tools",
            json={"turn_id": turn["turn_id"], "name": name, "arguments": args},
            headers=headers,
        )
        assert response.status_code == expected, response.text


async def test_queued_interrupt_does_not_start_a_turn(client, session, qa):
    """Stopping before dispatch retains the question and never executes it."""
    row, _ = qa
    await message(client, row)
    assert (
        await client.post(
            f"/task-qa/sessions/{row['session_id']}/interrupt", headers=as_user(ADMIN)
        )
    ).status_code == 200
    path, headers = await runtime(session, row)
    assert (await client.post(path + "/next", headers=headers)).json() == {
        "command": "idle"
    }


async def test_credential_revocation_stops_broker_tools(client, session, qa):
    """A valid container capability does not bypass a disabled plugin."""
    row, _ = qa
    await message(client, row)
    path, headers = await runtime(session, row)
    from ge_api.db.tables import PluginSettings

    settings = await session.get(PluginSettings, "task-qa")
    settings.launch = "off"
    await session.commit()
    assert (await client.post(path + "/next", headers=headers)).status_code == 403


async def candidate(client, session, qa):
    """Prepare a concrete instruction diff through the capability-authenticated tool."""
    row, context = qa
    turn, _ = await message(client, row)
    path, headers = await runtime(session, row)
    await client.post(path + "/next", headers=headers)
    response = await client.post(
        path + "/tools",
        headers=headers,
        json={
            "turn_id": turn["turn_id"],
            "name": "prepare_proposal",
            "arguments": {
                "request_id": str(uuid4()),
                "rationale": "Specify output format",
                "changes": [
                    {
                        "path": context["editable_paths"][0],
                        "base_digest": digest(b"Do the thing.\n"),
                        "content": "Return JSON with the requested result.\n",
                    }
                ],
            },
        },
    )
    assert response.status_code == 200, response.text
    return (
        f"/task-qa/sessions/{row['session_id']}/proposals/"
        f"{response.json()['proposal_id']}"
    )


async def test_stale_approval_preserves_the_manual_edit(
    client, session, bundle_storage, qa
):
    """A manual edit made after proposal preparation cannot be overwritten."""
    from ge_api.services.authoring import read_draft_file, write_draft_file
    from ge_core.ports.identity import Principal, Role

    route = await candidate(client, session, qa)
    draft = await session.scalar(sa.select(TaskDraft))
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    await write_draft_file(
        session,
        bundle_storage,
        principal,
        draft.draft_id,
        "instruction.md",
        "Keep this manual edit.\n",
        expected_revision=draft.current_revision_id,
    )
    response = await client.post(route + "/approve", headers=as_user(ADMIN))
    assert response.status_code == 409, response.text
    current = await read_draft_file(
        session, bundle_storage, principal, draft.draft_id, "instruction.md"
    )
    assert current.content == "Keep this manual edit.\n"


async def test_comparison_freezes_prompt_revision_and_refuses_changed_judge(
    client, session, qa
):
    """Runnable arms retain approved bytes and reject confounded comparisons."""
    from copy import deepcopy

    from fastapi import HTTPException

    from ge_api.schemas import RunGroupComparisonSubmitRequest
    from ge_api.services.task_qa_proposals import validate_experiment
    from ge_core.ports.identity import Principal, Role

    route = await candidate(client, session, qa)
    assert (
        await client.post(route + "/approve", headers=as_user(ADMIN))
    ).status_code == 200
    prepared = await client.post(route + "/experiment", headers=as_user(ADMIN))
    assert prepared.status_code == 200, prepared.text
    spec = prepared.json()
    task_id = qa[1]["task_ids"][0]
    assert spec["affected_task_ids"] == [task_id]
    assert spec["task_drafts"][task_id]["expected_revision_id"]
    arm = {"agents": ["nop"], "sandbox": {"provider": "docker"}}
    body = {
        "custom_benchmark_id": str(uuid4()),
        "idempotency_key": "qa-comparison",
        "selection": {"mode": "subset", "task_ids": [task_id]},
        "runs": [arm, {**arm, "task_drafts": spec["task_drafts"]}],
    }
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    proposal_id = UUID(route.rsplit("/", 1)[1])
    changed = deepcopy(body)
    changed["runs"][1]["judge_credential_id"] = str(uuid4())
    with pytest.raises(HTTPException, match="Keep model, judge"):
        await validate_experiment(
            session,
            principal,
            proposal_id,
            RunGroupComparisonSubmitRequest.model_validate(changed),
        )
    changed = deepcopy(body)
    changed["runs"][1]["task_drafts"][task_id]["expected_revision_id"] = str(uuid4())
    with pytest.raises(HTTPException, match="frozen prompt revisions"):
        await validate_experiment(
            session,
            principal,
            proposal_id,
            RunGroupComparisonSubmitRequest.model_validate(changed),
        )
    approved = await validate_experiment(
        session,
        principal,
        proposal_id,
        RunGroupComparisonSubmitRequest.model_validate(body),
    )
    assert (
        approved.experiment["approved_request"]["runs"][1]["task_drafts"]
        == spec["task_drafts"]
    )


async def test_runtime_refuses_deleted_historical_evidence(client, session, qa):
    """A resumed native thread cannot retain access through a narrower current scope."""
    from ge_api.db.tables import Task

    row, context = qa
    turn, _ = await message(client, row)
    route, headers = await runtime(session, row)
    await client.post(route + "/next", headers=headers)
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
    assert completed.status_code == 200
    changed = await client.put(
        f"/task-qa/sessions/{row['session_id']}/context",
        headers=as_user(ADMIN),
        json={"expected_revision": 1, "context": {}},
    )
    assert changed.status_code == 200, changed.text
    await session.execute(
        sa.delete(Task).where(Task.task_id == UUID(context["task_ids"][0]))
    )
    await session.commit()
    response = await client.post(route + "/next", headers=headers)
    assert response.status_code == 404, response.text


async def test_task_qa_settings_refuse_everyone(client, qa):
    """The private demo cannot expose its admin credential to all site users."""
    settings = await client.get("/settings/plugins", headers=as_user(ADMIN))
    plugin = next(item for item in settings.json() if item["plugin"] == "task-qa")
    response = await client.put(
        "/settings/plugins/task-qa",
        headers=as_user(ADMIN),
        json={
            "launch": "everyone",
            **CODEX_PICK,
            "credential_id": plugin["credential_id"],
        },
    )
    assert response.status_code == 422, response.text


async def test_manual_private_benchmark_uses_task_drafts_without_github(
    client, session, qa
):
    """Private collections support the same approved prompt flow as My Tasks."""
    from test_custom_benchmarks_api import _create

    from ge_api.db.tables import CustomBenchmarkTask, Task

    row, context = qa
    benchmark = await _create(client, user=ADMIN)
    benchmark_id = UUID(benchmark["benchmark_id"])
    task = await session.get_one(Task, UUID(context["task_ids"][0]))
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    stored = await session.get_one(TaskQaSession, UUID(row["session_id"]))
    stored.benchmark_id = benchmark_id
    await session.commit()
    prompts = await client.get(
        f"/task-qa/sessions/{row['session_id']}/prompts", headers=as_user(ADMIN)
    )
    assert prompts.status_code == 200, prompts.text
    assert prompts.json()[0]["path"] == context["editable_paths"][0]
    route = await candidate(client, session, qa)
    approved = await client.post(route + "/approve", headers=as_user(ADMIN))
    assert approved.status_code == 200, approved.text
    prepared = await client.post(route + "/experiment", headers=as_user(ADMIN))
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["task_drafts"][str(task.task_id)]["expected_revision_id"]
    assert "Return JSON" in prepared.json()["prompt_diffs"][0]["diff"]
