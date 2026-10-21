"""Prompt resolution preserves retry identity and keeps network reads unlocked."""

from contextlib import ExitStack
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from test_plugin_runs_api import ADMIN
from test_prompt_workspaces_api import ORCHESTRATOR, _linked, _listing, _view
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_api import runtime
from test_task_qa_prompt_selection import conversation

from ge_api.db.tables import Task
from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_api.services import task_qa_proposals
from ge_api.services.task_qa import submit_message
from ge_api.task_qa_schemas import QaMessage
from ge_api.testing import as_user


@pytest.mark.parametrize("operation", ["create", "update", "send"])
@pytest.mark.parametrize(
    "failure", ["no_archive", "corrupt_manifest", "oversized_manifest", "admission"]
)
async def test_prompt_discovery_failures_use_shared_conflict_response(
    client, session, bundle_storage, qa, repo, monkeypatch, operation, failure
):
    """Actual unavailable sources refuse QA mutations without admitting any work."""
    from ge_api import prompt_listing_limits

    benchmark, _ = await _linked(client, repo)
    row = await conversation(client, benchmark)
    listing = await _listing(client, benchmark, ADMIN)
    assert listing.status_code == 200, listing.text
    task = await session.get_one(Task, UUID(listing.json()["tasks"][0]["task_id"]))
    if failure == "oversized_manifest":
        from ge_api.services.task_tree import MAX_MANIFEST_BYTES

        oversized = await bundle_storage.put_bytes(b"x" * (MAX_MANIFEST_BYTES + 1))
        task.archive_digest = oversized.digest
    elif failure == "no_archive":
        task.archive_digest = None
    elif failure == "corrupt_manifest":
        corrupt = await bundle_storage.put_bytes(b"not a layer manifest")
        task.archive_digest = corrupt.digest
    await session.commit()
    count_before = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TaskQaSession)
        .where(TaskQaSession.benchmark_id == UUID(benchmark))
    )
    route = f"/task-qa/sessions/{row['session_id']}"
    with ExitStack() as slots:
        if failure == "admission":
            for _ in range(prompt_listing_limits.MAX_LISTINGS_PER_USER):
                slots.enter_context(prompt_listing_limits.listing_slot(ADMIN))
        if operation == "create":
            response = await client.post(
                "/task-qa/sessions",
                headers=as_user(ADMIN),
                json={"benchmark_id": benchmark},
            )
        elif operation == "update":
            response = await client.put(
                route + "/context",
                headers=as_user(ADMIN),
                json={"expected_revision": row["context_revision"], "context": {}},
            )
        else:
            response = await client.post(
                route + "/messages",
                headers=as_user(ADMIN),
                json={
                    "request_id": str(uuid4()),
                    "message": "Read current prompts",
                    "context_revision": row["context_revision"],
                },
            )
    assert response.status_code == (429 if failure == "admission" else 409), (
        response.text
    )
    expected = {"oversized_manifest": "manifest exceeds", "admission": "busy"}.get(
        failure, "bundle"
    )
    assert expected in response.json()["detail"]
    if failure == "admission":
        assert response.headers["retry-after"] == "30"
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TaskQaSession)
            .where(TaskQaSession.benchmark_id == UUID(benchmark))
        )
        == count_before
    )
    stored = await session.get_one(
        TaskQaSession, UUID(row["session_id"]), populate_existing=True
    )
    assert stored.context_revision == row["context_revision"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TaskQaTurn)
            .where(TaskQaTurn.session_id == stored.session_id)
        )
        == 0
    )


async def test_busy_prompt_discovery_preserves_completed_history(
    client, session, qa, repo
):
    """Busy discovery retains history with an explicit error that clears on retry."""
    from ge_api import prompt_listing_limits

    benchmark, _ = await _linked(client, repo)
    row = await conversation(client, benchmark)
    route = f"/task-qa/sessions/{row['session_id']}"
    response = await client.post(
        route + "/messages",
        headers=as_user(ADMIN),
        json={
            "request_id": str(uuid4()),
            "message": "Discuss current prompts",
            "context_revision": row["context_revision"],
        },
    )
    assert response.status_code == 200, response.text
    turn = await session.get_one(TaskQaTurn, UUID(response.json()["turn_id"]))
    turn.status, turn.answer = "completed", "Retained answer"
    await session.commit()
    with ExitStack() as slots:
        for _ in range(prompt_listing_limits.MAX_LISTINGS_PER_USER):
            slots.enter_context(prompt_listing_limits.listing_slot(ADMIN))
        busy = await client.get(route, headers=as_user(ADMIN))
    assert busy.status_code == 200, busy.text
    assert busy.json()["turns"][0]["answer"] == "Retained answer"
    assert (
        busy.json()["prompt_selection_error"] == "Prompt listing is busy; retry shortly"
    )
    retried = await client.get(route, headers=as_user(ADMIN))
    assert retried.status_code == 200, retried.text
    assert retried.json()["prompt_selection_error"] is None
    assert retried.json()["turns"] == busy.json()["turns"]
    assert retried.json()["cursor"] == busy.json()["cursor"]


@pytest.mark.parametrize("intent", [None, "question", "refine"])
async def test_runtime_next_preserves_submitted_message_intent(
    client, session, qa, intent
):
    """Both initial claims and resumed turns project the user's dialogue mode."""
    row, _ = qa
    response = await client.post(
        f"/task-qa/sessions/{row['session_id']}/messages",
        headers=as_user(ADMIN),
        json={
            "request_id": str(uuid4()),
            "message": "Discuss these prompts",
            "context_revision": row["context_revision"],
            **({"intent": intent} if intent is not None else {}),
        },
    )
    assert response.status_code == 200, response.text
    route, headers = await runtime(session, row)
    for _ in range(2):
        command = await client.post(route + "/next", headers=headers)
        assert command.status_code == 200, command.text
        assert command.json()["command"] == "turn"
        assert command.json()["turn_id"] == response.json()["turn_id"]
        assert command.json()["message"] == "Discuss these prompts"
        assert command.json()["context"]["intent"] == (intent or "question")


async def test_accepted_message_retries_do_not_resolve_prompt_sources(
    client, session, qa, repo, monkeypatch
):
    """An accepted request survives source outages without relaxing mismatch checks."""
    benchmark, _ = await _linked(client, repo)
    row = await conversation(client, benchmark)
    saved = await _view(client, benchmark, {"open_paths": [ORCHESTRATOR]}, ADMIN)
    assert saved.status_code == 200, saved.text
    route = f"/task-qa/sessions/{row['session_id']}/messages"
    body = {
        "request_id": str(uuid4()),
        "message": "Discuss current prompts",
        "context_revision": row["context_revision"],
        "intent": "refine",
    }
    accepted = await client.post(route, headers=as_user(ADMIN), json=body)
    assert accepted.status_code == 200, accepted.text
    calls = []

    async def unavailable(*args, **kwargs):
        """A retained request must not depend on a new GitHub read."""
        calls.append("source")
        raise HTTPException(503, "Prompt source unavailable")

    monkeypatch.setattr(task_qa_proposals, "prompt_context_files", unavailable)
    repeated = await client.post(route, headers=as_user(ADMIN), json=body)
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["turn_id"] == accepted.json()["turn_id"]
    for changed in (
        {"message": "Different request"},
        {"intent": "question"},
        {"context_revision": row["context_revision"] + 1},
    ):
        conflict = await client.post(
            route, headers=as_user(ADMIN), json={**body, **changed}
        )
        assert conflict.status_code == 409, conflict.text
    assert calls == []


@pytest.mark.parametrize("race", [None, "revision", "active", "accepted", "owner"])
async def test_send_resolves_before_lock_and_rechecks_racing_session_state(
    client, session, engine, qa, monkeypatch, race
):
    """Remote IO cannot lock the chat or overwrite a concurrent admission decision."""
    row, _ = qa
    body = {
        "request_id": str(uuid4()),
        "message": "Discuss a change",
        "context_revision": row["context_revision"],
        "intent": "refine",
    }
    order = []
    accepted = []

    def record_lock(connection, cursor, statement, parameters, execution_context, many):
        """Observe actual session-row lock acquisition around source resolution."""
        if "task_qa_sessions" in statement and "FOR UPDATE" in statement:
            order.append("lock")

    async def resolve(db, storage, principal, github, stored, context, *, prepared):
        """Interleave a production-shaped update while the remote source is read."""
        order.append("resolve")
        if race == "revision":
            await db.execute(
                sa.update(TaskQaSession)
                .where(
                    TaskQaSession.session_id == stored.session_id,
                )
                .values(
                    context={
                        **context,
                        "task_ids": [],
                        "task_sources": [],
                        "editable_paths": [],
                    },
                    context_revision=stored.context_revision + 1,
                )
                .execution_options(synchronize_session=False)
            )
        elif race == "owner":
            await db.execute(
                sa.update(TaskQaSession)
                .where(
                    TaskQaSession.session_id == stored.session_id,
                )
                .values(owner_id="dev-reviewer")
                .execution_options(synchronize_session=False)
            )
        elif race in {"active", "accepted"}:
            request = QaMessage.model_validate(
                body if race == "accepted" else {**body, "request_id": str(uuid4())}
            )
            turn = await submit_message(db, principal, stored, request)
            accepted.append(str(turn.turn_id))
        return task_qa_proposals.PromptDiscovery(
            [
                {
                    "path": path,
                    "task_id": path.partition("/")[0],
                    "relative_path": path.partition("/")[2],
                    "kind": "instruction",
                }
                for path in context.get("editable_paths", [])
            ]
        )

    monkeypatch.setattr(task_qa_proposals, "prompt_context_files", resolve)
    sa.event.listen(engine.sync_engine, "before_cursor_execute", record_lock)
    try:
        response = await client.post(
            f"/task-qa/sessions/{row['session_id']}/messages",
            headers=as_user(ADMIN),
            json=body,
        )
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", record_lock)
    assert order[0] == "resolve"
    assert "lock" in order
    expected = (
        409 if race in {"revision", "active"} else 404 if race == "owner" else 200
    )
    assert response.status_code == expected, response.text
    if race == "accepted":
        assert response.json()["turn_id"] == accepted[0]
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TaskQaTurn)
        .where(
            TaskQaTurn.session_id == UUID(row["session_id"]),
        )
    )
    assert count == (0 if race in {"revision", "owner"} else 1)


@pytest.mark.parametrize("operation", ["create", "update"])
async def test_repository_prompt_selection_enumerates_eligible_files_once(
    client, session, qa, repo, monkeypatch, operation
):
    """The authoritative projection also validates repository selection paths."""
    benchmark, _ = await _linked(client, repo)
    row = await conversation(client, benchmark) if operation == "update" else None
    original = task_qa_proposals.discover_prompt_files
    calls = []

    async def enumerate_once(*args, **kwargs):
        """Count actual eligible-file reads, including any repeated validation."""
        calls.append("eligible")
        return await original(*args, **kwargs)

    monkeypatch.setattr(task_qa_proposals, "discover_prompt_files", enumerate_once)
    if row is None:
        await conversation(client, benchmark)
    else:
        response = await client.put(
            f"/task-qa/sessions/{row['session_id']}/context",
            headers=as_user(ADMIN),
            json={
                "expected_revision": row["context_revision"],
                "context": {
                    "editable_paths": [ORCHESTRATOR],
                    "prompt_selection": row["context"]["prompt_selection"],
                },
            },
        )
        assert response.status_code == 200, response.text
    assert calls == ["eligible"]


@pytest.mark.parametrize("operation", ["create", "update"])
async def test_task_prompt_validation_cannot_be_bypassed_with_a_client_baseline(
    client, session, qa, operation
):
    """A client-supplied baseline cannot authorize a non-prompt task file."""
    row, context = qa
    invalid = {
        **context,
        "editable_paths": ["not-an-instruction.py"],
        "prompt_selection": ["not-an-instruction.py"],
    }
    response = await (
        client.post(
            "/task-qa/sessions", headers=as_user(ADMIN), json={"context": invalid}
        )
        if operation == "create"
        else client.put(
            f"/task-qa/sessions/{row['session_id']}/context",
            headers=as_user(ADMIN),
            json={"expected_revision": row["context_revision"], "context": invalid},
        )
    )
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("operation", ["restore", "send"])
@pytest.mark.parametrize("failure", ["missing", "corrupt", "undeclared"])
async def test_selected_my_tasks_prompts_are_validated_before_restore_or_send(
    client, session, bundle_storage, qa, operation, failure
):
    """Unavailable or ineligible selected task prompts admit no conversation turn."""
    row, _ = qa
    stored = await session.get_one(TaskQaSession, UUID(row["session_id"]))
    task = await session.get_one(Task, UUID(stored.context["task_ids"][0]))
    if failure == "missing":
        bundle_storage._path_for(task.archive_digest).unlink()
    elif failure == "corrupt":
        bundle_storage._path_for(task.archive_digest).write_bytes(b"not a manifest")
    else:
        stored.context = {
            **stored.context,
            "editable_paths": [f"{task.task_id}/tests/run.sh"],
        }
    await session.commit()
    route = f"/task-qa/sessions/{row['session_id']}"
    if operation == "restore":
        response = await client.get(route, headers=as_user(ADMIN))
        assert response.status_code == 200, response.text
        assert response.json()["prompt_selection_error"] is not None
    else:
        response = await client.post(
            route + "/messages",
            headers=as_user(ADMIN),
            json={
                "request_id": str(uuid4()),
                "message": "Discuss the selected prompt",
                "context_revision": row["context_revision"],
            },
        )
        assert response.status_code == (422 if failure == "undeclared" else 409), (
            response.text
        )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TaskQaTurn)
            .where(TaskQaTurn.session_id == stored.session_id)
        )
        == 0
    )
    await session.refresh(stored)
    assert stored.context_revision == row["context_revision"]


@pytest.mark.parametrize("operation", ["restore", "send"])
async def test_empty_my_tasks_prompt_scope_skips_unavailable_bundle(
    client, session, bundle_storage, qa, operation
):
    """A task used only as evidence needs no executable prompt discovery."""
    row, _ = qa
    stored = await session.get_one(TaskQaSession, UUID(row["session_id"]))
    stored.context = {**stored.context, "editable_paths": []}
    task = await session.get_one(Task, UUID(stored.context["task_ids"][0]))
    bundle_storage._path_for(task.archive_digest).unlink()
    await session.commit()
    route = f"/task-qa/sessions/{row['session_id']}"
    if operation == "restore":
        response = await client.get(route, headers=as_user(ADMIN))
        assert response.status_code == 200, response.text
        assert response.json()["prompt_selection_error"] is None
    else:
        response = await client.post(
            route + "/messages",
            headers=as_user(ADMIN),
            json={
                "request_id": str(uuid4()),
                "message": "Discuss the retained evidence",
                "context_revision": row["context_revision"],
            },
        )
        assert response.status_code == 200, response.text
