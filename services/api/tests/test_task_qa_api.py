"""Conversation isolation, event fencing, approval and prompt-only boundaries."""

from __future__ import annotations

import asyncio
import hashlib
import shutil
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from test_plugin_runs_api import (
    ADMIN,
    CODEX_PICK,
    NATIVE_PICKS,
    _credential,
    _with_gateway,
)
from test_repo_imports_api import repo as repo  # noqa: F401 -- fixture
from test_task_tree_api import _published_task

from ge_api.db.tables import PluginRunGatewayRoute, TaskDraft
from ge_api.db.tables.task_qa import (
    BENCHMARK_PICKS,
    TaskQaEvent,
    TaskQaProposal,
    TaskQaSession,
    TaskQaTurn,
)
from ge_api.routers import task_qa as task_qa_router
from ge_api.services import plugin_runs
from ge_api.services.custom_benchmarks import BenchmarkFields, create_custom_benchmark
from ge_api.services.task_qa import digest
from ge_api.testing import as_user
from ge_core.conversation_tools import OPERATIONS, Operation
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.run_plugins import DEFAULT_ROLE, plugins_root
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis


@pytest.fixture
async def qa(client, api_app, session, users, bundle_storage, tmp_path, monkeypatch):
    """A real private bundle and configured admin plugin, without any model call. The
    deployment has its gateway, which an API-key conversation must run through."""
    _with_gateway(api_app, monkeypatch)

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

    task.org = "qa-private"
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


@pytest.fixture
async def chat(client, session, qa, tmp_path, monkeypatch):
    """A second conversational plugin, shipped by folder and picked in Settings."""
    shipped = plugins_root()
    root = tmp_path / "plugins"
    shutil.copytree(shipped / "task-qa", root / "task-qa")
    shutil.copytree(shipped / "run-analysis", root / "run-analysis")
    skill = root / "chat-demo" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_text("---\nname: chat-demo\n---\nInterview the user.\n")
    (root / "chat-demo" / "plugin.toml").write_text(
        'name = "chat-demo"\ntitle = "Chat demo"\nversion = "1.0.0"\n'
        'description = "d"\nconversational = true\nagent_timeout_sec = 60\n'
        '[skill]\nname = "chat-demo"\nentry = "SKILL.md"\n'
        '[conversation]\nevidence = false\noperations = ["taxonomy", "show_picks"]\n'
        'tool_description = "Read the catalog."\n'
    )
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(root))
    original = await session.get(TaskQaSession, UUID(qa[0]["session_id"]))
    response = await client.put(
        "/settings/plugins/chat-demo",
        json={
            "launch": "admins",
            **CODEX_PICK,
            "credential_id": str(original.credential_id),
        },
        headers=as_user(ADMIN),
    )
    assert response.status_code == 200, response.text
    response = await client.post(
        "/task-qa/sessions", json={"plugin": "chat-demo"}, headers=as_user(ADMIN)
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_a_session_from_before_the_column_reads_as_task_qa(session):
    """The migration's default is what every existing row takes."""
    default = await session.scalar(
        sa.text(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = 'task_qa_sessions' AND column_name = 'plugin'"
        )
    )

    assert default == "'task-qa'::text"


async def test_a_new_conversation_launches_before_its_first_message(session, qa, chat):
    """Every plugin's new conversation is queued at creation, so its runtime boots while
    the user types instead of after the first message."""
    for created in (qa[0], chat):
        stored = await session.get(
            TaskQaSession, UUID(created["session_id"]), populate_existing=True
        )
        turns = await session.scalar(
            sa.select(sa.func.count())
            .select_from(TaskQaTurn)
            .where(TaskQaTurn.session_id == stored.session_id)
        )

        assert (stored.status, turns) == ("queued", 0)


async def test_opening_a_builder_chat_queues_it_and_opening_task_qa_does_not(
    client, session, qa, monkeypatch
):
    """An idle or failed builder chat is queued when it opens, with no turn. Task QA
    stays idle, and a chat that is already queued, starting or running is left."""
    from ge_api.db import session as db_session

    wakes: list[bool] = []

    async def wake() -> None:
        """Record each dispatcher pass the commit asks for."""
        wakes.append(True)

    monkeypatch.setattr(db_session, "_waker", wake)
    stored = await session.get(TaskQaSession, UUID(qa[0]["session_id"]))
    saved = await client.put(
        "/settings/plugins/benchmark-builder",
        json={
            "launch": "admins",
            **CODEX_PICK,
            "credential_id": str(stored.credential_id),
        },
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 200, saved.text
    created = await client.post(
        "/task-qa/sessions",
        json={"plugin": "benchmark-builder"},
        headers=as_user(ADMIN),
    )
    assert created.status_code == 201, created.text
    builder = await session.get(
        TaskQaSession, UUID(created.json()["session_id"]), populate_existing=True
    )
    task_qa = await session.get(
        TaskQaSession, UUID(qa[0]["session_id"]), populate_existing=True
    )

    async def settle(row: TaskQaSession, status: str, error: str | None = None) -> None:
        """Leave the chat in *status* and drop wakes that move produced."""
        row.status, row.error = status, error
        await session.commit()
        await asyncio.sleep(0)
        wakes.clear()

    async def flushed() -> None:
        """Commit the route's flush; the wake waits for this outer transaction."""
        await session.commit()
        await asyncio.sleep(0)

    async def turns(row: TaskQaSession) -> int:
        """How many messages this chat holds."""
        return int(
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(TaskQaTurn)
                .where(TaskQaTurn.session_id == row.session_id)
            )
        )

    await settle(builder, "idle", "old")
    opened = await client.post(
        f"/task-qa/sessions/{builder.session_id}/open", headers=as_user(ADMIN)
    )
    assert opened.status_code == 200, opened.text
    await flushed()
    await session.refresh(builder)
    assert (builder.status, builder.error, await turns(builder), wakes) == (
        "queued",
        None,
        0,
        [True],
    )

    wakes.clear()
    again = await client.post(
        f"/task-qa/sessions/{builder.session_id}/open", headers=as_user(ADMIN)
    )
    assert again.status_code == 200, again.text
    await flushed()
    await session.refresh(builder)
    assert (builder.status, await turns(builder), wakes) == ("queued", 0, [])

    await settle(builder, "failed", "launch failed")
    failed = await client.post(
        f"/task-qa/sessions/{builder.session_id}/open", headers=as_user(ADMIN)
    )
    assert failed.status_code == 200, failed.text
    await flushed()
    await session.refresh(builder)
    assert (builder.status, builder.error, wakes) == ("queued", None, [True])

    for status in ("starting", "running"):
        await settle(builder, status)
        live = await client.post(
            f"/task-qa/sessions/{builder.session_id}/open", headers=as_user(ADMIN)
        )
        assert live.status_code == 200, live.text
        await flushed()
        await session.refresh(builder)
        assert (builder.status, wakes) == (status, [])

    await settle(task_qa, "idle")
    refused = await client.post(
        f"/task-qa/sessions/{task_qa.session_id}/open", headers=as_user(ADMIN)
    )
    await flushed()
    await session.refresh(task_qa)
    assert refused.status_code == 422, refused.text
    assert (task_qa.status, wakes) == ("idle", [])

    await settle(builder, "idle")
    # Review finding (local review, one yield can miss the wake) shown invalid: the
    # wake is scheduled on this commit, and the dispatcher tests yield once the same
    # way. PluginSettings stays imported here, as the sibling launch-switch test does.
    from ge_api.db.tables import PluginSettings

    settings = await session.get(PluginSettings, "benchmark-builder")
    settings.launch = "off"
    await session.commit()
    await asyncio.sleep(0)
    wakes.clear()
    closed = await client.post(
        f"/task-qa/sessions/{builder.session_id}/open", headers=as_user(ADMIN)
    )
    await flushed()
    await session.refresh(builder)
    assert closed.status_code == 403, closed.text
    assert "Benchmark builder is disabled" in closed.json()["detail"]
    assert (builder.status, wakes) == ("idle", [])

    settings.launch = "admins"
    builder.credential_id = None
    await settle(builder, "idle")
    missing = await client.post(
        f"/task-qa/sessions/{builder.session_id}/open", headers=as_user(ADMIN)
    )
    await flushed()
    await session.refresh(builder)
    assert missing.status_code == 409, missing.text
    assert "no longer available" in missing.json()["detail"]
    assert (builder.status, wakes) == ("idle", [])


async def test_a_session_keeps_the_plugin_it_named(session, qa, chat):
    """A new row freezes its plugin's skill and title; Task QA stays the default."""
    stored = await session.get(TaskQaSession, UUID(chat["session_id"]))
    original = await session.get(TaskQaSession, UUID(qa[0]["session_id"]))

    assert (stored.plugin, stored.title) == ("chat-demo", "Chat demo")
    assert "Interview the user." in stored.skill_text
    assert (original.plugin, original.title) == ("task-qa", "Task QA")


@pytest.mark.parametrize(
    "plugin,status,detail",
    [
        ("run-analysis", 422, "Run analysis is not a conversational plugin"),
        ("no-such-plugin", 404, "no plugin named"),
    ],
)
async def test_a_session_refuses_a_plugin_that_cannot_chat(
    client, chat, plugin, status, detail
):
    """Only a shipped conversational plugin can start a conversation."""
    response = await client.post(
        "/task-qa/sessions", json={"plugin": plugin}, headers=as_user(ADMIN)
    )

    assert response.status_code == status, response.text
    assert detail in response.json()["detail"]


async def test_session_lists_keep_each_plugin_to_itself(client, qa, chat):
    """Two plugins share the no-benchmark bucket without seeing each other's chats."""
    first = await client.get("/task-qa/sessions", headers=as_user(ADMIN))
    second = await client.get(
        "/task-qa/sessions", params={"plugin": "chat-demo"}, headers=as_user(ADMIN)
    )

    assert [row["session_id"] for row in first.json()["items"]] == [qa[0]["session_id"]]
    assert [row["session_id"] for row in second.json()["items"]] == [chat["session_id"]]


async def test_off_stops_only_the_plugin_it_names(client, session, qa, chat):
    """Each session answers to its own settings row, and a refusal uses its title."""
    from ge_api.db.tables import PluginSettings

    await message(client, chat)
    await message(client, qa[0])
    settings = await session.get(PluginSettings, "chat-demo")
    settings.launch = "off"
    await session.commit()
    path, headers = await runtime(session, chat)
    stopped = await client.post(path + "/next", headers=headers)
    other, other_headers = await runtime(session, qa[0])

    assert stopped.status_code == 403, stopped.text
    assert "Chat demo is disabled" in stopped.json()["detail"]
    allowed = await client.post(other + "/next", headers=other_headers)
    assert allowed.status_code == 200, allowed.text


async def test_a_chat_with_no_context_takes_a_turn(client, session, chat):
    """A plugin with no benchmark and no evidence still reaches its first turn."""
    sent, _ = await message(client, chat)
    path, headers = await runtime(session, chat)
    turn = await client.post(path + "/next", headers=headers)

    assert sent["status"] == "queued" and not sent["evidence"]
    assert turn.status_code == 200, turn.text
    assert turn.json()["command"] == "turn"


async def test_broker_refuses_an_operation_the_plugin_does_not_list(
    client, session, chat
):
    """A second plugin holds no evidence tool, even with a live capability."""
    sent, _ = await message(client, chat)
    path, headers = await runtime(session, chat)
    await client.post(path + "/next", headers=headers)

    refused = await client.post(
        path + "/tools",
        headers=headers,
        json={"turn_id": sent["turn_id"], "name": "context"},
    )

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"] == "Chat demo has no context tool"


async def test_broker_serves_a_builder_operation_the_plugin_lists(
    client, session, chat
):
    """A listed row reaches its own handler, past Task QA's evidence checks."""
    sent, _ = await message(client, chat)
    path, headers = await runtime(session, chat)
    await client.post(path + "/next", headers=headers)

    served = await client.post(
        path + "/tools",
        headers=headers,
        json={"turn_id": sent["turn_id"], "name": "taxonomy", "arguments": {}},
    )

    assert served.status_code == 200, served.text
    assert {row["axis"] for row in served.json()["axes"]} == set(TaxonomyAxis)


async def test_stop_while_a_builder_write_waits_refuses_it(
    client, session, chat, monkeypatch
):
    """A turn checked before the wait for the session row is checked again after it."""
    sent, _ = await message(client, chat)
    path, headers = await runtime(session, chat)
    await client.post(path + "/next", headers=headers)
    locked = task_qa_router.broker_session

    async def stopped_in_the_wait(db, *args, **kwargs):
        """Stop lands while this write waits for the row."""
        if kwargs.get("lock", True):
            turn = await session.get(TaskQaTurn, UUID(sent["turn_id"]))
            turn.interrupt_requested = True
            await session.commit()
        return await locked(db, *args, **kwargs)

    monkeypatch.setattr(task_qa_router, "broker_session", stopped_in_the_wait)
    arguments = {
        "request_id": str(uuid4()),
        "name": "Ledger work",
        "description": "Ledger tasks.",
        "domain_keys": [],
        "capability_keys": [],
        "picks": [],
    }

    refused = await client.post(
        path + "/tools",
        headers=headers,
        json={"turn_id": sent["turn_id"], "name": "show_picks", "arguments": arguments},
    )

    assert refused.status_code == 409, refused.text


async def test_a_builder_write_locks_the_benchmark_before_the_chat(
    client, session, chat
):
    """A deletion holds the benchmark and then clears the chat's link to it."""
    sent, _ = await message(client, chat)
    path, headers = await runtime(session, chat)
    await client.post(path + "/next", headers=headers)
    benchmark = await create_custom_benchmark(
        session,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        BenchmarkFields(
            "Locks",
            "",
            (TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)[0].key,),
            (TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)[0].key,),
            (),
            (),
        ),
    )
    stored = await session.get(TaskQaSession, UUID(chat["session_id"]))
    stored.built_benchmark_id = benchmark.benchmark_id
    await session.commit()
    locks: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        """Note which table each row lock is on."""
        if "FOR UPDATE" in statement:
            locks.append(statement)

    sa.event.listen(Engine, "before_cursor_execute", record)
    try:
        await client.post(
            path + "/tools",
            headers=headers,
            json={
                "turn_id": sent["turn_id"],
                "name": "show_picks",
                "arguments": {
                    "request_id": str(uuid4()),
                    "name": "Locks",
                    "description": "d",
                    "domain_keys": [],
                    "capability_keys": [],
                    "picks": [],
                },
            },
        )
    finally:
        sa.event.remove(Engine, "before_cursor_execute", record)

    assert "FROM custom_benchmarks" in locks[0]


async def test_broker_refuses_a_role_an_operation_needs(
    client, session, chat, monkeypatch
):
    """Today's owners are all admins; the rule holds once any user runs a chat."""
    sent, _ = await message(client, chat)
    path, headers = await runtime(session, chat)
    await client.post(path + "/next", headers=headers)
    needs = Operation("taxonomy", "builder", role=Role.CONTRIBUTOR)
    monkeypatch.setitem(OPERATIONS, "taxonomy", needs)

    async def allowed(db, row, principal):
        """This test reaches past the admins-only launch rule."""

    async def lab_owner(db, user_id):
        """The session's owner, holding a role that cannot write."""
        return Principal(user_id=user_id, role=Role.LAB)

    monkeypatch.setattr(task_qa_router, "runtime_allowed", allowed)
    monkeypatch.setattr(
        task_qa_router.DatabasePrincipalRepository,
        "read_principal",
        staticmethod(lab_owner),
    )

    refused = await client.post(
        path + "/tools",
        headers=headers,
        json={"turn_id": sent["turn_id"], "name": "taxonomy", "arguments": {}},
    )

    assert refused.status_code == 403, refused.text


async def test_a_benchmark_list_is_read_in_its_own_shape_and_never_approved(
    client, session, chat
):
    """The session read carries picks and build state; approval is for prompts."""
    sent, _ = await message(client, chat)
    stored = TaskQaProposal(
        session_id=UUID(chat["session_id"]),
        turn_id=UUID(sent["turn_id"]),
        request_id=uuid4(),
        kind=BENCHMARK_PICKS,
        rationale="",
        changes=[{"task_id": "t", "name": "acme/widget", "reason": "fits"}],
        experiment={"fields": {"name": "Ledger work"}, "keep": [], "settles": None},
        result={},
    )
    session.add(stored)
    await session.commit()

    read = await client.get(
        f"/task-qa/sessions/{chat['session_id']}", headers=as_user(ADMIN)
    )
    approved = await client.post(
        f"/task-qa/sessions/{chat['session_id']}/proposals/"
        f"{stored.proposal_id}/approve",
        headers=as_user(ADMIN),
    )

    assert read.status_code == 200, read.text
    row = read.json()["proposals"][0]
    assert row["kind"] == BENCHMARK_PICKS
    assert row["picks"] == stored.changes
    assert row["benchmark"] == {"name": "Ledger work"}
    assert "changes" not in row
    assert approved.status_code == 404, approved.text


async def test_broker_names_the_argument_a_typed_operation_refuses(
    client, session, qa, monkeypatch
):
    """The model reads the broker's reason, so it can correct its next call."""
    row, _ = qa
    typed = Operation(
        "context",
        "evidence",
        arguments={"type": "object", "required": ["query"]},
    )
    monkeypatch.setitem(OPERATIONS, "context", typed)
    sent, _ = await message(client, row)
    path, headers = await runtime(session, row)
    await client.post(path + "/next", headers=headers)

    refused = await client.post(
        path + "/tools",
        headers=headers,
        json={"turn_id": sent["turn_id"], "name": "context"},
    )

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"] == (
        "context: arguments: 'query' is a required property"
    )


async def test_messages_are_idempotent_and_conversation_is_private(client, session, qa):
    """Response loss cannot charge for a second turn or expose an admin transcript."""
    row, context = qa
    turn, body = await message(client, row)
    path = f"/task-qa/sessions/{row['session_id']}"
    again = await client.post(path + "/messages", json=body, headers=as_user(ADMIN))
    assert again.json()["turn_id"] == turn["turn_id"]
    assert turn["request_id"] == body["request_id"]
    history = await client.get(path, headers=as_user(ADMIN))
    assert history.json()["turns"][0]["request_id"] == body["request_id"]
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
            path.rsplit("/", 1)[0] + "/2" + "/events", json=event, headers=headers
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
    saved = await client.get(
        f"/task-qa/sessions/{row['session_id']}", headers=as_user(ADMIN)
    )
    assert saved.json()["status"] == "idle"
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


async def test_runtime_refuses_deleted_historical_evidence(
    client, session, qa, bundle_storage, tmp_path
):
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
    remaining = await _published_task(
        session,
        bundle_storage,
        tmp_path,
        contributor_id=ADMIN,
        visibility=TaskVisibility.PRIVATE,
        name="remaining",
    )
    changed = await client.put(
        f"/task-qa/sessions/{row['session_id']}/context",
        headers=as_user(ADMIN),
        json={
            "expected_revision": 1,
            "context": {"task_ids": [str(remaining.task_id)]},
        },
    )
    assert changed.status_code == 200, changed.text
    await message(client, changed.json())
    await session.execute(
        sa.delete(Task).where(Task.task_id == UUID(context["task_ids"][0]))
    )
    await session.commit()
    response = await client.post(route + "/next", headers=headers)
    assert response.status_code == 404, response.text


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


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("read_prompt", {}),
        ("prepare_proposal", {"changes": []}),
        (
            "prepare_proposal",
            {
                "request_id": str(uuid4()),
                "rationale": "fix",
                "changes": [
                    {"path": "instruction.md", "base_digest": "bad", "content": "fix"}
                ],
            },
        ),
    ],
)
async def test_prompt_tool_validation_is_a_client_refusal(
    client, session, qa, name, arguments
):
    """Invalid model arguments fail once as actionable 422 responses."""
    row, _ = qa
    turn, _ = await message(client, row)
    route, headers = await runtime(session, row)
    await client.post(route + "/next", headers=headers)
    response = await client.post(
        route + "/tools",
        headers=headers,
        json={"turn_id": turn["turn_id"], "name": name, "arguments": arguments},
    )
    assert response.status_code == 422, response.text


async def test_first_question_titles_chat_after_evidence_selection(client, qa):
    """The first question titles the chat even after a selection change."""
    row, context = qa
    route = f"/task-qa/sessions/{row['session_id']}"
    updated = await client.put(
        route + "/context",
        headers=as_user(ADMIN),
        json={"expected_revision": 1, "context": context},
    )
    assert updated.status_code == 200
    await message(client, updated.json())
    result = await client.get(route, headers=as_user(ADMIN))
    assert result.json()["title"] == "Why did this task fail?"


async def test_task_run_picker_omits_private_execution_configuration(
    client, session, qa
):
    """The run picker exposes identity and outcome without operator secrets."""
    from test_analyses_api import _job

    row, context = qa
    job = await _job(session, "dev-lab")
    job.task_id = UUID(context["task_ids"][0])
    job.harbor_job_config = {
        "env": {"TOKEN": "private-value"},
        "path": "/operator/bundle",
    }
    await session.commit()
    result = await client.get(
        f"/task-qa/sessions/{row['session_id']}/task-runs", headers=as_user(ADMIN)
    )
    assert result.status_code == 200, result.text
    assert set(result.json()["items"][0]) == {
        "job_id",
        "task_id",
        "status",
        "created_at",
    }
    assert "private-value" not in result.text


async def test_evidence_scope_freezes_jobs_and_rejects_changed_sources(session, qa):
    """Retries cannot expand retained evidence; inaccessible or changed sources fail."""
    from fastapi import HTTPException
    from test_analyses_api import _custom_run_group, _job

    from ge_api.db.tables import Analysis, RunGroupJob, RunGroupTask, Task
    from ge_api.services.identity import DatabasePrincipalRepository
    from ge_api.services.task_qa import authorize_context
    from ge_core.ports.runner import RunStatus

    _, selected = qa
    task = await session.get(Task, UUID(selected["task_ids"][0]))
    group = await _custom_run_group(session, ADMIN)
    job = await _job(session, ADMIN)
    job.task_id = task.task_id
    session.add(
        RunGroupTask(
            group_id=group.group_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=task.archive_digest,
        )
    )
    await session.flush()
    session.add(
        RunGroupJob(group_id=group.group_id, task_id=task.task_id, job_id=job.job_id)
    )
    report = Analysis(
        target_kind="run_group",
        group_id=group.group_id,
        producer="run-analysis",
        submitted_by=ADMIN,
        manifest_digest=digest(b"report"),
        file_count=1,
        unpacked_bytes=6,
    )
    session.add(report)
    await session.commit()
    principal = await DatabasePrincipalRepository.read_principal(session, ADMIN)
    context = {
        **selected,
        "group_ids": [str(group.group_id)],
        "analysis_ids": [str(report.analysis_id)],
        "job_ids": [str(job.job_id)],
    }
    frozen = await authorize_context(session, principal, None, context)
    assert frozen["jobs_by_group"] == {str(group.group_id): [str(job.job_id)]}
    retry = await _job(session, ADMIN)
    retry.task_id = task.task_id
    session.add(
        RunGroupJob(group_id=group.group_id, task_id=task.task_id, job_id=retry.job_id)
    )
    await session.flush()
    assert (await authorize_context(session, principal, None, frozen))[
        "jobs_by_group"
    ] == frozen["jobs_by_group"]
    cases = [
        ({**frozen, "jobs_by_group": {str(group.group_id): [str(uuid4())]}}, None, 404),
        (
            {
                **frozen,
                "analysis_manifests": {str(report.analysis_id): digest(b"changed")},
            },
            None,
            409,
        ),
        ({**context, "task_ids": []}, None, 422),
        ({**selected, "job_ids": [str(uuid4())]}, None, 404),
        ({**context, "group_ids": []}, None, 404),
    ]
    other = await _custom_run_group(session, ADMIN)
    cases.append((context, other.custom_benchmark_id, 404))
    for candidate, benchmark, status in cases:
        with pytest.raises(HTTPException) as refused:
            await authorize_context(session, principal, benchmark, candidate)
        assert refused.value.status_code == status
    stranger = await DatabasePrincipalRepository.read_principal(
        session, "dev-contributor"
    )
    with pytest.raises(HTTPException, match="unavailable"):
        await authorize_context(
            session, stranger, None, {"group_ids": [str(group.group_id)]}
        )
    with pytest.raises(HTTPException, match="unavailable"):
        await authorize_context(
            session,
            stranger,
            None,
            {"task_ids": [str(task.task_id)], "job_ids": [str(job.job_id)]},
        )
    job.status = RunStatus.RUNNING
    await session.flush()
    with pytest.raises(HTTPException) as refused:
        await authorize_context(session, principal, None, frozen)
    assert refused.value.status_code == 409
    with pytest.raises(HTTPException) as refused:
        await authorize_context(
            session, principal, None, {**selected, "job_ids": [str(job.job_id)]}
        )
    assert refused.value.status_code == 409


async def test_repository_skill_approval_is_atomic(
    client, session, qa, repo, monkeypatch
):
    """A stale second file changes neither prompt; an approval writes both."""
    from test_prompt_workspaces_api import (
        ORCHESTRATOR,
        PLUGIN_FILES,
        REFERENCE,
        _get,
        _linked,
        _put,
        _view,
    )

    benchmark, source = await _linked(client, repo)
    from test_repo_imports_api import _imports

    imported = await _imports(client, source)
    assert imported[0]["state"] == "done", str(imported)
    ticked = await _view(
        client, benchmark, {"open_paths": [ORCHESTRATOR, REFERENCE]}, ADMIN
    )
    assert ticked.status_code == 200, ticked.text
    created = await client.post(
        "/task-qa/sessions",
        json={
            "benchmark_id": benchmark,
            "context": {
                "task_ids": [task["task_id"] for task in imported[0]["tasks"]],
            },
        },
        headers=as_user(ADMIN),
    )
    assert created.status_code == 201, created.text
    row = created.json()
    turn, _ = await message(client, row)
    path, headers = await runtime(session, row)
    await client.post(path + "/next", headers=headers)
    changes = [
        {
            "path": name,
            "base_digest": digest(PLUGIN_FILES[name]),
            "content": PLUGIN_FILES[name].decode() + "Check behavioral evidence.\n",
        }
        for name in (ORCHESTRATOR, REFERENCE)
    ]
    proposal = await client.post(
        path + "/tools",
        headers=headers,
        json={
            "turn_id": turn["turn_id"],
            "name": "prepare_proposal",
            "arguments": {
                "request_id": str(uuid4()),
                "rationale": "Require evidence",
                "changes": changes,
            },
        },
    )
    assert proposal.status_code == 200, proposal.text
    proposal_id = proposal.json()["proposal_id"]
    route = f"/task-qa/sessions/{row['session_id']}/proposals/{proposal_id}"
    changed = await _put(client, benchmark, REFERENCE, b"Changed concurrently\n")
    assert changed.status_code == 200, changed.text
    stale = await client.post(route + "/approve", headers=as_user(ADMIN))
    assert stale.status_code == 409, stale.text
    assert (await _get(client, benchmark, ORCHESTRATOR)).content == PLUGIN_FILES[
        ORCHESTRATOR
    ]
    await _put(client, benchmark, REFERENCE, PLUGIN_FILES[REFERENCE])
    approved = await client.post(route + "/approve", headers=as_user(ADMIN))
    assert approved.status_code == 200, approved.text
    for change in changes:
        assert (await _get(client, benchmark, change["path"])).text == change["content"]
    from ge_api.services import task_qa_prompt_reads

    async def unread(*args: object, **kwargs: object) -> None:
        """Fail if the refused repository comparison reads prompt sources."""
        raise AssertionError("repository comparison read prompt sources")

    monkeypatch.setattr(task_qa_prompt_reads, "prepare_prompt_inputs", unread)
    compared = await client.post(route + "/experiment", headers=as_user(ADMIN))
    assert compared.status_code == 409, compared.text
    assert compared.json()["detail"] == (
        "Test approved repository prompt edits from the Prompts tab"
    )
    listed = await client.get(
        f"/task-qa/sessions?benchmark_id={benchmark}", headers=as_user(ADMIN)
    )
    assert [item["session_id"] for item in listed.json()["items"]] == [
        row["session_id"]
    ]


async def test_other_admin_cannot_read_or_mutate_conversation(
    client, session, qa, api_app, monkeypatch
):
    """Administrative task access does not grant access to another user's chat."""
    from contextlib import asynccontextmanager

    from ge_api.db.tables import User
    from ge_api.deps import get_current_user
    from ge_api.services.identity import DatabasePrincipalRepository
    from ge_core.models.user import Role

    row, context = qa
    other = await session.get(User, "dev-reviewer")
    other.role = Role.ADMIN
    await session.commit()

    async def current_user():
        """Use the stored admin role instead of the static dev-header fixture."""
        return await DatabasePrincipalRepository.read_principal(session, "dev-reviewer")

    @asynccontextmanager
    async def factory():
        """Keep the stream's initial authorization in the isolated test transaction."""
        yield session

    monkeypatch.setitem(api_app.dependency_overrides, get_current_user, current_user)
    api_app.state.sessionmaker = factory
    headers = as_user("dev-reviewer")
    path = f"/task-qa/sessions/{row['session_id']}"
    for suffix in ("", "/export", "/prompts", "/task-runs", "/stream", "/artifacts/0"):
        response = await client.get(path + suffix, headers=headers)
        assert response.status_code == 404, (suffix, response.text)
    for method, suffix, body in (
        (
            "POST",
            "/messages",
            {"request_id": str(uuid4()), "message": "private?", "context_revision": 1},
        ),
        ("PUT", "/context", {"expected_revision": 1, "context": context}),
        ("POST", "/open", None),
        ("POST", "/interrupt", None),
        ("POST", f"/proposals/{uuid4()}/approve", None),
        ("POST", f"/proposals/{uuid4()}/experiment", None),
        ("PUT", f"/turns/{uuid4()}/feedback", {"value": "positive"}),
    ):
        response = await client.request(
            method, path + suffix, json=body, headers=headers
        )
        assert response.status_code == 404, (suffix, response.text)
    assert (await client.get("/task-qa/sessions", headers=headers)).json()[
        "items"
    ] == []


async def test_idle_runtime_and_title_list_skip_evidence_reads(
    client, session, qa, monkeypatch
):
    """An idle lease and history picker never load retained evidence scopes."""
    from unittest.mock import AsyncMock

    from ge_api.routers import task_qa

    row, _ = qa
    path, headers = await runtime(session, row)
    authorize = AsyncMock(wraps=task_qa.session_for)
    monkeypatch.setattr(task_qa, "session_for", authorize)
    assert (await client.post(path + "/next", headers=headers)).json() == {
        "command": "idle"
    }
    history = (await client.get("/task-qa/sessions", headers=as_user(ADMIN))).json()
    assert history["items"] == [
        {"session_id": row["session_id"], "title": row["title"]}
    ]
    assert authorize.await_count == 0
    await message(client, row)
    authorize.reset_mock()
    assert (await client.post(path + "/next", headers=headers)).json()[
        "command"
    ] == "turn"
    assert authorize.await_count == 1


async def test_stop_during_startup_retires_the_runtime_capability(client, session, qa):
    """A queued turn stopped after dispatch cannot wake an idle container."""
    row, _ = qa
    await message(client, row)
    path, headers = await runtime(session, row)
    stopped = await client.post(
        f"/task-qa/sessions/{row['session_id']}/interrupt", headers=as_user(ADMIN)
    )
    assert stopped.status_code == 200
    saved = await client.get(
        f"/task-qa/sessions/{row['session_id']}", headers=as_user(ADMIN)
    )
    assert saved.json()["status"] == "idle"
    assert saved.json()["turns"][0]["status"] == "interrupted"
    assert (await client.post(path + "/next", headers=headers)).status_code == 401


@pytest.mark.parametrize("restriction", ["off", "revoked"])
@pytest.mark.parametrize("harness,provider,kind,secret,model", NATIVE_PICKS)
async def test_native_session_freezes_settings_and_preserves_existing_codex(
    client, session, qa, restriction, harness, provider, kind, secret, model
):
    """A new harness pick leaves existing conversation threads unchanged."""
    old, context = qa
    credential = await _credential(client, provider=provider, secret=secret, kind=kind)
    saved = await client.put(
        "/settings/plugins/task-qa",
        json={
            "launch": "admins",
            "agent": harness,
            "model": f"{provider}/{model}",
            "picked_model": model,
            "credential_id": credential,
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 200, saved.text
    created = await client.post(
        "/task-qa/sessions", json={"context": context}, headers=as_user(ADMIN)
    )
    assert created.status_code == 201, created.text
    new = await session.get(
        TaskQaSession, UUID(created.json()["session_id"]), populate_existing=True
    )
    assert (new.agent, new.model, new.effort, str(new.credential_id)) == (
        harness,
        model,
        "high",
        credential,
    )
    original = await session.get(
        TaskQaSession, UUID(old["session_id"]), populate_existing=True
    )
    assert original.agent == "codex"
    await message(client, old)
    path, headers = await runtime(session, old)
    assert (await client.post(path + "/next", headers=headers)).status_code == 200
    from datetime import UTC, datetime

    from ge_api.db.tables import PluginSettings, UserCredential

    if restriction == "off":
        settings = await session.get(PluginSettings, "task-qa")
        settings.launch = "off"
    else:
        frozen = await session.get(UserCredential, original.credential_id)
        frozen.revoked_at = datetime.now(UTC)
    await session.commit()
    response = await client.post(path + "/next", headers=headers)
    assert response.status_code == (403 if restriction == "off" else 409)


async def test_open_question_without_selected_evidence(client, qa):
    """A configured conversation accepts an open question without granting evidence."""
    row, _ = qa
    response = await client.put(
        f"/task-qa/sessions/{row['session_id']}/context",
        headers=as_user(ADMIN),
        json={"expected_revision": row["context_revision"], "context": {}},
    )
    assert response.status_code == 200, response.text
    updated = response.json()
    sent, _ = await message(client, updated)
    assert sent["status"] == "queued"
    assert not sent["evidence"]


@pytest.mark.parametrize("marker", ["owner_only", "skill_overlay"])
async def test_task_run_picker_filters_private_jobs_before_pagination(
    client, session, qa, marker
):
    """Foreign private jobs neither leak metadata nor consume an admin's page."""
    from datetime import UTC, datetime, timedelta

    from ge_api.db.tables import JobSubmission
    from ge_core.ports.runner import RunStatus

    row, context = qa
    now = datetime.now(UTC)
    config = (
        {"owner_only": True}
        if marker == "owner_only"
        else {"skill_overlay": {"owner_only": True}}
    )
    jobs = [
        JobSubmission(
            job_id=uuid4(),
            submitted_by="dev-lab",
            status=RunStatus.SUCCEEDED,
            task_id=UUID(context["task_ids"][0]),
            harbor_job_config=config,
            submitted_at=now,
        )
        for _ in range(51)
    ]
    visible = [
        JobSubmission(
            job_id=uuid4(),
            submitted_by=owner,
            status=RunStatus.SUCCEEDED,
            task_id=UUID(context["task_ids"][0]),
            harbor_job_config=payload,
            submitted_at=now - timedelta(days=1),
        )
        for owner, payload in [(ADMIN, config), ("dev-lab", {})]
    ]
    session.add_all([*jobs, *visible])
    await session.commit()
    result = await client.get(
        f"/task-qa/sessions/{row['session_id']}/task-runs", headers=as_user(ADMIN)
    )
    assert result.status_code == 200, result.text
    assert {item["job_id"] for item in result.json()["items"]} == {
        str(job.job_id) for job in visible
    }
    assert result.json()["next_offset"] is None
    for job in jobs:
        assert str(job.job_id) not in result.text


async def test_oversized_legacy_chat_can_reopen_and_clear_without_widening(
    client, session, qa, monkeypatch
):
    """Admission limits preserve recovery and privacy checks on retained history."""
    from leaderboard_groups_support import seed_comparison_evidence

    from ge_api.services import task_qa
    from ge_core.ports.identity import Principal, Role

    row, _ = qa
    _, versions, runs = await seed_comparison_evidence(session)
    selection = {
        "group_ids": [str(run.group_id) for run in runs[:2]],
        "task_ids": [
            str(task.task_id) for version in (1, 2) for task in versions[version]
        ],
    }
    frozen = await task_qa.authorize_context(
        session, Principal(user_id=ADMIN, role=Role.ADMIN), None, selection
    )
    stored = await session.get(TaskQaSession, UUID(row["session_id"]))
    stored.context = frozen
    session.add(
        TaskQaTurn(
            session_id=stored.session_id,
            request_id=uuid4(),
            message="Retained question",
            context=frozen,
            context_revision=1,
            status="completed",
            answer="Retained answer",
        )
    )
    await session.commit()
    monkeypatch.setattr(task_qa, "MAX_SELECTED_RUNS", 1)
    path = f"/task-qa/sessions/{row['session_id']}"
    history = await client.get(path, headers=as_user(ADMIN))
    assert history.status_code == 200, history.text
    assert history.json()["turns"][0]["answer"] == "Retained answer"
    assert (
        await client.post(
            "/task-qa/sessions", json={"context": selection}, headers=as_user(ADMIN)
        )
    ).status_code == 413
    assert (
        await client.put(
            path + "/context",
            json={"expected_revision": 1, "context": selection},
            headers=as_user(ADMIN),
        )
    ).status_code == 413
    assert (
        await client.post(
            path + "/messages",
            json={
                "request_id": str(uuid4()),
                "message": "Too broad",
                "context_revision": 1,
            },
            headers=as_user(ADMIN),
        )
    ).status_code == 413
    cleared = await client.put(
        path + "/context",
        json={"expected_revision": 1, "context": {}},
        headers=as_user(ADMIN),
    )
    assert cleared.status_code == 200, cleared.text
    history = await client.get(path, headers=as_user(ADMIN))
    assert history.status_code == 200, history.text
    assert history.json()["context"]["group_ids"] == []
    assert history.json()["turns"][0]["context"]["group_ids"] == selection["group_ids"]
    await message(client, history.json())
    runs[0].owner_only = True
    await session.commit()
    assert (await client.get(path, headers=as_user(ADMIN))).status_code == 404


async def test_explicit_trial_scope_rechecks_sticky_privacy(client, session, qa):
    """A readable job never grants another principal access to an owner-only trial."""
    from leaderboard_groups_support import seed_comparison_evidence

    from ge_api.db.tables import RunGroupJob, Trial
    from ge_api.services.task_qa import authorize_context
    from ge_core.ports.identity import Principal, Role

    row, _ = qa
    _, versions, runs = await seed_comparison_evidence(session)
    trial = await session.scalar(
        sa.select(Trial)
        .join(RunGroupJob, RunGroupJob.job_id == Trial.job_id)
        .where(RunGroupJob.group_id == runs[0].group_id)
    )
    context = {
        "group_ids": [str(runs[0].group_id)],
        "task_ids": [str(t.task_id) for t in versions[1]],
        "trial_ids": [str(trial.trial_id)],
    }
    path = f"/task-qa/sessions/{row['session_id']}"
    saved = await client.put(
        path + "/context",
        json={"expected_revision": 1, "context": context},
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 200, saved.text
    trial.owner_only = True
    await session.commit()
    retained = await client.get(path, headers=as_user(ADMIN))
    assert retained.status_code == 404, retained.text
    rejected = await client.post(
        "/task-qa/sessions", json={"context": context}, headers=as_user(ADMIN)
    )
    assert rejected.status_code == 404, rejected.text
    owned = await authorize_context(
        session,
        Principal(user_id=trial.submitted_by, role=Role.CONTRIBUTOR),
        None,
        context,
    )
    assert owned["trial_ids"] == context["trial_ids"]


@pytest.mark.parametrize("scope", ["run", "selected_run", "job", "run_jobs"])
@pytest.mark.parametrize("operation", ["create", "update"])
async def test_capacity_does_not_reveal_private_execution_size(
    client, session, qa, scope, operation
):
    """Hidden runs and executions return authorization errors before any new work."""
    from leaderboard_groups_support import seed_comparison_evidence

    from ge_api.db.tables import JobSubmission, RunGroupJob

    row, _ = qa
    _, versions, runs = await seed_comparison_evidence(session)
    group = runs[0]
    jobs = list(
        await session.scalars(
            sa.select(JobSubmission)
            .join(RunGroupJob, RunGroupJob.job_id == JobSubmission.job_id)
            .where(RunGroupJob.group_id == group.group_id)
        )
    )
    context = {"task_ids": [str(t.task_id) for t in versions[1]]}
    if scope in ("run", "selected_run"):
        group.owner_only = True
        context["group_ids"] = [str(group.group_id)]
        if scope == "selected_run":
            context["selected_jobs"] = {str(group.group_id): [str(jobs[0].job_id)]}
    else:
        jobs[0].harbor_job_config = {**jobs[0].harbor_job_config, "owner_only": True}
        if scope == "run_jobs":
            context["group_ids"] = [str(group.group_id)]
        else:
            context["job_ids"] = [str(jobs[0].job_id)]
    await session.commit()
    if operation == "create":
        result = await client.post(
            "/task-qa/sessions", json={"context": context}, headers=as_user(ADMIN)
        )
    else:
        result = await client.put(
            f"/task-qa/sessions/{row['session_id']}/context",
            json={"expected_revision": 1, "context": context},
            headers=as_user(ADMIN),
        )
    assert result.status_code == 404, result.text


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


async def test_an_api_key_conversation_freezes_a_gateway_route_on_its_session(
    client, session, qa
):
    """A conversation on an API key is routed through the gateway like a plugin run,
    keyed on its session."""
    first, context = qa

    response = await client.post(
        "/task-qa/sessions", json={"context": context}, headers=as_user(ADMIN)
    )

    assert response.status_code == 201, response.text
    session_id = UUID(response.json()["session_id"])
    route = await session.get(PluginRunGatewayRoute, (session_id, DEFAULT_ROLE))
    assert route is not None
    assert (route.cli_model, route.key_alias, route.token_id) == (
        "gpt-6-luna",
        f"ge-job-{session_id}",
        None,
    )
    assert await session.get(
        PluginRunGatewayRoute, (UUID(first["session_id"]), DEFAULT_ROLE)
    )


async def test_a_conversation_on_another_providers_key_runs_the_id_the_key_serves(
    client, session, qa
):
    """Claude Code on an OpenAI key, picked as the roster offers it, runs `gpt-6-luna`
    on the OpenAI entry through the Anthropic channel."""
    _, context = qa
    # The `qa` fixture already saved `openai_key`, and key names are unique (#1724).
    credential = await _credential(
        client,
        provider="openai",
        secret="sk-proj-" + "Zq9Wm3x" * 7,
        label="openai_claude_code",
    )
    saved = await client.put(
        "/settings/plugins/task-qa",
        json={
            "launch": "admins",
            "agent": "claude-code",
            "model": "openai/gpt-6-luna",
            "picked_model": "openai/gpt-6-luna",
            "credential_id": credential,
        },
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 200, saved.text

    response = await client.post(
        "/task-qa/sessions", json={"context": context}, headers=as_user(ADMIN)
    )

    assert response.status_code == 201, response.text
    session_id = UUID(response.json()["session_id"])
    row = await session.get(TaskQaSession, session_id)
    route = await session.get(PluginRunGatewayRoute, (session_id, DEFAULT_ROLE))
    assert row is not None and route is not None
    assert (row.agent, row.model) == ("claude-code", "gpt-6-luna")
    assert (route.protocol, route.model, route.cli_model, route.upstream_model) == (
        "anthropic_compatible",
        "openai/gpt-6-luna",
        "gpt-6-luna",
        "openai/gpt-6-luna",
    )


async def test_a_conversation_on_an_api_key_with_no_gateway_is_refused(
    client, session, users, monkeypatch
):
    """With no gateway in the deployment an API-key conversation is refused and stores
    no route (this suite's session override does not roll back the session row)."""

    async def admit(*args, **kwargs):
        """Catalog admission is covered by plugin settings tests."""
        return {}

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", admit)
    credential = await _credential(client)
    saved = await client.put(
        "/settings/plugins/task-qa",
        json={"launch": "admins", **CODEX_PICK, "credential_id": credential},
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 200, saved.text

    response = await client.post(
        "/task-qa/sessions", json={"context": {}}, headers=as_user(ADMIN)
    )

    assert response.status_code == 409, response.text
    assert "through the gateway" in response.json()["detail"]
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(PluginRunGatewayRoute)
        )
        == 0
    )
