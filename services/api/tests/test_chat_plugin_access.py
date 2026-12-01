"""A chat plugin answers to its launch switch: on Everyone each user chats on their own
pick, on Admins only the card's pick serves admins, and Off serves nobody."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from analyses_api_support import OWNER
from test_plugin_runs_api import ADMIN, CODEX_PICK, DEV, LAB, _credential
from test_task_qa_api import chat as chat  # noqa: F401 -- fixture
from test_task_qa_api import qa as qa  # noqa: F401 -- fixture
from test_task_qa_api import runtime

from ge_api.db.tables import PluginSettings, Task, TaskShare
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility

CHAT = "chat-demo"


async def _launch(client, session, plugin: str, launch: str) -> None:  # noqa: ANN001
    """An admin switches *plugin* to *launch*, keeping its shared pick."""
    row = await session.get(PluginSettings, plugin)
    saved = await client.put(
        f"/settings/plugins/{plugin}",
        json={
            "launch": launch,
            **CODEX_PICK,
            "credential_id": str(row.credential_id),
        },
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 200, saved.text


async def _own_pick(client, user: str, plugin: str) -> str:  # noqa: ANN001
    """*user* saves a pick of their own for *plugin* on their own key; the key's id."""
    credential_id = await _credential(client, user)
    saved = await client.put(
        f"/settings/plugins/mine/{plugin}",
        json={**CODEX_PICK, "credential_id": credential_id},
        headers=as_user(user),
    )
    assert saved.status_code == 200, saved.text
    return credential_id


async def _start(client, user: str, plugin: str = CHAT, **body):  # noqa: ANN001, ANN003, ANN202
    """POST a new conversation with *plugin* as *user*."""
    return await client.post(
        "/task-qa/sessions", json={"plugin": plugin, **body}, headers=as_user(user)
    )


@pytest.mark.parametrize("plugin", ["task-qa", CHAT])
async def test_a_chat_plugin_opens_to_everyone_and_lists_for_each_user(
    client, session, chat, plugin
) -> None:
    """The switch takes Everyone for a chat plugin, and each user then lists it."""
    await _launch(client, session, plugin, "everyone")

    mine = await client.get("/settings/plugins/mine", headers=as_user(OWNER))

    assert mine.status_code == 200, mine.text
    listed = {item["plugin"]: item for item in mine.json()}
    assert listed[plugin]["launch"] == "everyone"
    assert listed[plugin]["conversational"] is True
    assert listed[plugin]["credential_id"] is None


@pytest.mark.parametrize("plugin", ["task-qa", CHAT])
async def test_on_everyone_a_chat_runs_on_the_starters_own_pick(
    client, session, chat, plugin
) -> None:
    """The conversation freezes the starter's credential, never the card's."""
    await _launch(client, session, plugin, "everyone")
    shared = (await session.get(PluginSettings, plugin)).credential_id
    own = await _own_pick(client, OWNER, plugin)

    started = await _start(client, OWNER, plugin)

    assert started.status_code == 201, started.text
    row = await session.get(TaskQaSession, UUID(started.json()["session_id"]))
    assert (row.owner_id, str(row.credential_id)) == (OWNER, own)
    assert row.credential_id != shared
    assert (row.agent, row.effort) == ("codex", "high")


async def test_on_everyone_nobody_falls_back_to_the_cards_pick(
    client, session, chat
) -> None:
    """With no pick of their own a starter is sent to Settings, not onto the card's."""
    await _launch(client, session, CHAT, "everyone")

    refused = await _start(client, OWNER)

    assert refused.status_code == 409, refused.text
    assert "Settings → Plugins" in refused.json()["detail"]


@pytest.mark.parametrize("launch", ["admins", "off"])
async def test_a_switch_short_of_everyone_refuses_other_users(
    client, session, chat, launch
) -> None:
    """Admins only and Off both refuse a contributor before anything is stored."""
    await _launch(client, session, CHAT, launch)

    refused = await _start(client, OWNER)

    assert refused.status_code == 403, refused.text
    assert "Chat demo is disabled or restricted to admins" in refused.json()["detail"]


async def test_narrowing_the_switch_stops_a_users_running_chat(
    client, session, chat
) -> None:
    """Everyone to Admins only refuses the user's next message and their runtime,
    and still lets them stop a turn of their own."""
    await _launch(client, session, CHAT, "everyone")
    await _own_pick(client, OWNER, CHAT)
    started = (await _start(client, OWNER)).json()
    await _launch(client, session, CHAT, "admins")

    sent = await client.post(
        f"/task-qa/sessions/{started['session_id']}/messages",
        json={
            "request_id": str(uuid4()),
            "message": "Still there?",
            "context_revision": started["context_revision"],
        },
        headers=as_user(OWNER),
    )
    path, headers = await runtime(session, started)
    claimed = await client.post(path + "/next", headers=headers)
    stopped = await client.post(
        f"/task-qa/sessions/{started['session_id']}/interrupt", headers=as_user(OWNER)
    )

    assert sent.status_code == 403, sent.text
    assert claimed.status_code == 403, claimed.text
    assert stopped.status_code == 200, stopped.text


async def test_on_everyone_a_chat_frozen_on_someone_elses_credential_stops(
    client, session, chat
) -> None:
    """A chat a dev started on the card's shared credential stops once the plugin is on
    Everyone, as a queued run does; the credential's own owner's chat goes on."""
    shared = (await _start(client, DEV)).json()
    own = (await _start(client, ADMIN)).json()
    await _launch(client, session, CHAT, "everyone")

    path, headers = await runtime(session, shared)
    refused = await client.post(path + "/next", headers=headers)
    path, headers = await runtime(session, own)
    allowed = await client.post(path + "/next", headers=headers)

    assert refused.status_code == 409, refused.text
    assert "someone else's credential" in refused.json()["detail"]
    assert allowed.status_code == 200, allowed.text


async def test_a_users_chat_survives_the_card_losing_its_credential(
    client, session, chat
) -> None:
    """On Everyone the card's pick is not in use, so clearing it stops no chat."""
    await _launch(client, session, CHAT, "everyone")
    await _own_pick(client, OWNER, CHAT)
    started = (await _start(client, OWNER)).json()
    card = await session.get(PluginSettings, CHAT)
    card.credential_id = None
    await session.commit()

    path, headers = await runtime(session, started)
    claimed = await client.post(path + "/next", headers=headers)

    assert claimed.status_code == 200, claimed.text


async def test_a_users_task_qa_reads_only_what_they_may_read(
    client, session, qa
) -> None:
    """Another user's private task is not found, as on every page that lists tasks,
    and neither is their conversation."""
    task_id = UUID(qa[1]["task_ids"][0])
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await session.commit()
    await _launch(client, session, "task-qa", "everyone")
    await _own_pick(client, OWNER, "task-qa")

    refused = await _start(client, OWNER, "task-qa", context=qa[1])
    allowed = await _start(client, OWNER, "task-qa")
    other = await client.get(
        f"/task-qa/sessions/{qa[0]['session_id']}", headers=as_user(OWNER)
    )

    assert refused.status_code == 404, refused.text
    assert refused.json()["detail"] == "A selected task is unavailable"
    assert allowed.status_code == 201, allowed.text
    assert other.status_code == 404, other.text


async def test_a_users_run_choices_are_the_runs_they_may_attach(
    client, session, qa
) -> None:
    """The run picker lists a user's own runs on their task and leaves out someone
    else's, which saving the selection would refuse."""
    from analyses_api_support import _job

    task_id = UUID(qa[1]["task_ids"][0])
    await session.execute(
        sa.update(Task).where(Task.task_id == task_id).values(contributor_id=OWNER)
    )
    mine, theirs = await _job(session, OWNER), await _job(session, ADMIN)
    mine.task_id = theirs.task_id = task_id
    await session.commit()
    await _launch(client, session, "task-qa", "everyone")
    await _own_pick(client, OWNER, "task-qa")
    started = await _start(client, OWNER, "task-qa", context=qa[1])
    assert started.status_code == 201, started.text
    path = f"/task-qa/sessions/{started.json()['session_id']}"

    listed = await client.get(path + "/task-runs", headers=as_user(OWNER))
    saved = await client.put(
        path + "/context",
        headers=as_user(OWNER),
        json={
            "expected_revision": 1,
            "context": {**qa[1], "job_ids": [str(mine.job_id)]},
        },
    )

    assert listed.status_code == 200, listed.text
    assert [item["job_id"] for item in listed.json()["items"]] == [str(mine.job_id)]
    assert saved.status_code == 200, saved.text


async def test_a_user_reaches_no_route_of_someone_elses_conversation(
    client, session, qa, api_app
) -> None:
    """With Task QA on Everyone, every session route still answers 404 to a user who is
    let in by the switch but does not own the conversation."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def factory():  # noqa: ANN202
        """Keep the stream's first authorization in the isolated test transaction."""
        yield session

    api_app.state.sessionmaker = factory
    row, context = qa
    await _launch(client, session, "task-qa", "everyone")
    await _own_pick(client, OWNER, "task-qa")
    headers = as_user(OWNER)
    path = f"/task-qa/sessions/{row['session_id']}"
    reads = (
        "",
        "/export",
        "/prompts",
        "/task-runs",
        "/stream",
        "/artifacts/0",
        "/refinement-targets",
        "/refinements",
        f"/refinements/{uuid4()}/evidence?source_id={uuid4()}",
        f"/turns/{uuid4()}/sources/{uuid4()}",
    )
    for suffix in reads:
        response = await client.get(path + suffix, headers=headers)
        assert response.status_code == 404, (suffix, response.text)
    message = {"request_id": str(uuid4()), "message": "mine?", "context_revision": 1}
    writes = (
        ("POST", "/messages", message),
        ("PUT", "/context", {"expected_revision": 1, "context": context}),
        ("POST", "/interrupt", None),
        ("POST", f"/proposals/{uuid4()}/approve", None),
        ("POST", f"/proposals/{uuid4()}/experiment", None),
        ("PUT", f"/turns/{uuid4()}/feedback", {"value": "positive"}),
        ("POST", f"/refinements/{uuid4()}/launch", None),
    )
    for method, suffix, body in writes:
        response = await client.request(
            method, path + suffix, json=body, headers=headers
        )
        assert response.status_code == 404, (suffix, response.text)
    listed = await client.get("/task-qa/sessions", headers=headers)
    assert listed.json()["items"] == []


async def test_a_user_reaches_no_task_qa_route_of_someone_elses_benchmark(
    client, session, qa
) -> None:
    """Task QA's benchmark routes and a chat on a benchmark answer 404 for a private
    benchmark the caller does not own, though the switch lets them in."""
    from custom_benchmarks_api_support import _create

    benchmark = (await _create(client, user=ADMIN))["benchmark_id"]
    await _launch(client, session, "task-qa", "everyone")
    await _own_pick(client, OWNER, "task-qa")
    headers = as_user(OWNER)
    base = f"/task-qa/benchmarks/{benchmark}"
    selection = {
        "group_id": str(uuid4()),
        "revision": "r1",
        "candidate_ids": ["candidate"],
        "evidence_digest": "a" * 64,
    }

    choices = await client.get(base + "/evidence-choices", headers=headers)
    issue = await client.get(base + f"/issues/{uuid4()}/start", headers=headers)
    preview = await client.post(
        base + "/analyze-context", json=selection, headers=headers
    )
    started = await _start(client, OWNER, "task-qa", benchmark_id=benchmark)

    for response in (choices, issue, preview, started):
        assert response.status_code == 404, (str(response.url), response.text)


async def test_the_switch_refuses_before_any_evidence_is_read(
    client, session, qa
) -> None:
    """Admins only answers a contributor 403 even over a task they could not read, so a
    refused caller starts no evidence work and learns nothing about the task."""
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == UUID(qa[1]["task_ids"][0]))
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await session.commit()
    await _launch(client, session, "task-qa", "admins")

    refused = await _start(client, OWNER, "task-qa", context=qa[1])

    assert refused.status_code == 403, refused.text


async def test_a_prompt_comparison_answers_to_the_switch_not_the_admin_role(
    client, session, qa
) -> None:
    """The owner's prepared comparison is admitted without the admin role on Everyone,
    and refused by the switch, in its own words, on Admins only."""
    from fastapi import HTTPException
    from test_task_qa_api import candidate

    from ge_api.schemas import RunGroupComparisonSubmitRequest
    from ge_api.services.task_qa_proposals import validate_experiment
    from ge_core.ports.identity import Principal, Role

    route = await candidate(client, session, qa)
    approved = await client.post(route + "/approve", headers=as_user(ADMIN))
    assert approved.status_code == 200, approved.text
    prepared = await client.post(route + "/experiment", headers=as_user(ADMIN))
    assert prepared.status_code == 200, prepared.text
    task_id = qa[1]["task_ids"][0]
    arm = {"agents": ["nop"], "sandbox": {"provider": "docker"}}
    body = RunGroupComparisonSubmitRequest.model_validate(
        {
            "custom_benchmark_id": str(uuid4()),
            "idempotency_key": "qa-comparison",
            "selection": {"mode": "subset", "task_ids": [task_id]},
            "runs": [arm, {**arm, "task_drafts": prepared.json()["task_drafts"]}],
        }
    )
    proposal_id = UUID(route.rsplit("/", 1)[1])
    # The conversation's owner, holding no admin role.
    owner = Principal(user_id=ADMIN, role=Role.CONTRIBUTOR)
    await _launch(client, session, "task-qa", "everyone")

    admitted = await validate_experiment(session, owner, proposal_id, body)

    assert admitted.experiment["approved_request"]["runs"][1]["task_drafts"]
    await _launch(client, session, "task-qa", "admins")
    with pytest.raises(HTTPException) as refused:
        await validate_experiment(session, owner, proposal_id, body)
    assert refused.value.status_code == 403
    assert "restricted to admins" in refused.value.detail


async def test_unsharing_a_task_stops_the_chat_that_read_it(
    client, session, qa
) -> None:
    """A user's chat over a task shared with them is refused at its next claim once the
    share is gone, since an admin's blanket task access no longer stands behind it."""
    task_id = UUID(qa[1]["task_ids"][0])
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == task_id)
        .values(visibility=TaskVisibility.SHARED)
    )
    session.add(TaskShare(task_id=task_id, user_id=OWNER, granted_by=ADMIN))
    await session.commit()
    await _launch(client, session, "task-qa", "everyone")
    await _own_pick(client, OWNER, "task-qa")
    context = {**qa[1], "editable_paths": []}
    started = await _start(client, OWNER, "task-qa", context=context)
    assert started.status_code == 201, started.text
    row = started.json()
    sent = await client.post(
        f"/task-qa/sessions/{row['session_id']}/messages",
        json={
            "request_id": str(uuid4()),
            "message": "Why did this fail?",
            "context_revision": row["context_revision"],
        },
        headers=as_user(OWNER),
    )
    assert sent.status_code == 200, sent.text
    path, headers = await runtime(session, row)
    assert (await client.post(path + "/next", headers=headers)).status_code == 200

    await session.execute(sa.delete(TaskShare).where(TaskShare.task_id == task_id))
    await session.commit()
    refused = await client.post(path + "/next", headers=headers)

    assert refused.status_code == 404, refused.text


async def test_a_users_builder_chat_reaches_its_tools(client, session, chat) -> None:
    """A contributor's runtime is served the plugin's operations like an admin's."""
    await _launch(client, session, CHAT, "everyone")
    await _own_pick(client, OWNER, CHAT)
    started = (await _start(client, OWNER)).json()
    sent = await client.post(
        f"/task-qa/sessions/{started['session_id']}/messages",
        json={
            "request_id": str(uuid4()),
            "message": "What can I measure?",
            "context_revision": started["context_revision"],
        },
        headers=as_user(OWNER),
    )
    assert sent.status_code == 200, sent.text
    path, headers = await runtime(session, started)
    turn = (await client.post(path + "/next", headers=headers)).json()

    answered = await client.post(
        path + "/tools",
        json={"turn_id": turn["turn_id"], "name": "taxonomy", "arguments": {}},
        headers=headers,
    )

    assert answered.status_code == 200, answered.text


async def test_a_tool_that_needs_a_role_refuses_a_user_without_it(
    client, session, chat, tmp_path
) -> None:
    """On Everyone a lab account may chat, and the build tool still needs a contributor:
    the runtime's tool route checks the operation's role against the chat's owner."""
    manifest = tmp_path / "plugins" / CHAT / "plugin.toml"
    manifest.write_text(
        manifest.read_text().replace(
            '"show_picks"]', '"show_picks", "build_benchmark"]'
        )
    )
    await _launch(client, session, CHAT, "everyone")
    answers = {}
    for user in (LAB, OWNER):
        await _own_pick(client, user, CHAT)
        started = (await _start(client, user)).json()
        sent = await client.post(
            f"/task-qa/sessions/{started['session_id']}/messages",
            json={
                "request_id": str(uuid4()),
                "message": "Build it.",
                "context_revision": started["context_revision"],
            },
            headers=as_user(user),
        )
        assert sent.status_code == 200, sent.text
        path, headers = await runtime(session, started)
        turn = (await client.post(path + "/next", headers=headers)).json()
        answers[user] = await client.post(
            path + "/tools",
            json={
                "turn_id": turn["turn_id"],
                "name": "build_benchmark",
                "arguments": {"list_id": str(uuid4())},
            },
            headers=headers,
        )

    assert answers[LAB].status_code == 403, answers[LAB].text
    assert "requires one of" in answers[LAB].json()["detail"]
    assert answers[OWNER].status_code != 403, answers[OWNER].text
