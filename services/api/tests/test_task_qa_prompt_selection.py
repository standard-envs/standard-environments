"""Prompts ticks are the per-user benchmark scope for future QA proposals."""

from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from test_plugin_runs_api import ADMIN
from test_prompt_workspaces_api import (
    ORCHESTRATOR,
    REFERENCE,
    SECURITY,
    TEMPLATE,
    _linked,
    _listing,
    _put,
    _view,
)
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_prompt_sources import read_selected

from ge_api.db.tables import PromptWorkspaceDraft
from ge_api.db.tables.prompt_workspaces import PromptWorkspace, PromptWorkspaceFile
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession, TaskQaTurn
from ge_api.services.prompt_workspaces import WorkspaceRefused
from ge_api.services.task_tree import TaskTreeUnavailable
from ge_api.testing import as_user


async def conversation(client, benchmark):
    """Start the same empty prompt context the browser sends."""
    response = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={"benchmark_id": benchmark, "context": {"editable_paths": []}},
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.parametrize("changed_upstream", [False, True])
async def test_initial_prompt_selection_uses_only_enabled_skill_root_entrypoints(
    client, session, qa, repo, changed_upstream
):
    """Nested support SKILL.md files stay unchecked in default proposal permissions."""
    from prompt_workspace_helpers import (
        PLUGIN_FILES,
        PROMPTS_MANIFEST,
        as_new_commit,
        committed,
    )

    nested = ORCHESTRATOR.removesuffix("SKILL.md") + "references/example/SKILL.md"
    manifest = PROMPTS_MANIFEST.replace(
        b'["src/plugin/skills"]', b'["src/plugin/skills/review-orchestrator"]'
    )
    benchmark, _ = await _linked(client, repo, manifest=manifest)
    files = PLUGIN_FILES | {nested: b"# Supporting example skill\n"}
    repo.install(committed(repo, files, manifest))
    if changed_upstream:
        saved = await _put(client, benchmark, ORCHESTRATOR, b"# Existing draft\n")
        assert saved.status_code == 200, saved.text
        files = files | {ORCHESTRATOR: b"# New imported entrypoint\n"}
        repo.install(committed(repo, files, manifest))
        await as_new_commit(session)
    listing = await _listing(client, benchmark, ADMIN)
    assert listing.status_code == 200, listing.text
    body = listing.json()
    expected = (
        [path for task in body["tasks"] for path in task["instruction_paths"]]
        if changed_upstream
        else [ORCHESTRATOR]
    )
    assert body["view"]["open_paths"] == expected
    assert nested in {
        file["path"] for skill in body["skills"] for file in skill["files"]
    }
    row = await conversation(client, benchmark)
    assert row["context"]["editable_paths"] == expected


@pytest.mark.parametrize("stored_baseline", [False, True])
@pytest.mark.parametrize("operation", ["stale_edit", "evidence_update", "legacy_edit"])
async def test_legacy_prompt_apply_uses_the_stored_conversation_baseline(
    client, session, qa, repo, stored_baseline, operation
):
    """Legacy edits retain their snapshot fence and evidence-only saves follow ticks."""
    benchmark, _ = await _linked(client, repo)
    row = await conversation(client, benchmark)
    original = row["context"]["editable_paths"]
    if not stored_baseline:
        stored = await session.get_one(TaskQaSession, UUID(row["session_id"]))
        context = dict(stored.context)
        context.pop("prompt_selection", None)
        stored.context = context
        await session.commit()
    if operation != "legacy_edit":
        saved = await _view(client, benchmark, {"open_paths": [REFERENCE]}, ADMIN)
        assert saved.status_code == 200, saved.text
    paths = original if operation == "evidence_update" else [REFERENCE]
    if operation == "stale_edit":
        paths = [ORCHESTRATOR]
    response = await client.put(
        f"/task-qa/sessions/{row['session_id']}/context",
        headers=as_user(ADMIN),
        json={
            "expected_revision": row["context_revision"],
            "context": {"editable_paths": paths},
        },
    )
    assert response.status_code == (409 if operation == "stale_edit" else 200), (
        response.text
    )
    assert (await _listing(client, benchmark, ADMIN)).json()["view"]["open_paths"] == [
        REFERENCE
    ]
    if operation != "stale_edit":
        assert response.json()["context"]["editable_paths"] == [REFERENCE]
        assert response.json()["context"]["prompt_selection"] == [REFERENCE]


@pytest.mark.parametrize("selected", [[ORCHESTRATOR, SECURITY], []])
async def test_prompt_view_restores_existing_and_new_conversations(
    client, session, qa, repo, selected
):
    """Existing empty sessions and new sessions use saved ticks, including none."""
    benchmark, _ = await _linked(client, repo)
    old = await conversation(client, benchmark)
    assert old["context"]["editable_paths"] == [ORCHESTRATOR, SECURITY]
    saved = await _view(client, benchmark, {"open_paths": selected}, ADMIN)
    assert saved.status_code == 200, saved.text
    restored = await client.get(
        f"/task-qa/sessions/{old['session_id']}", headers=as_user(ADMIN)
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["context"]["editable_paths"] == selected
    assert (await conversation(client, benchmark))["context"][
        "editable_paths"
    ] == selected
    listing = (await _listing(client, benchmark)).json()
    assert listing["view"]["open_paths"] == [ORCHESTRATOR, SECURITY]
    assert listing["view"]["saved"] is False  # The benchmark owner's view is separate.


async def test_apply_prompt_narrowing_preserves_other_prompts_view_fields(
    client, session, qa, repo
):
    """QA narrowing persists across chats without closing templates or bulk tasks."""
    benchmark, _ = await _linked(client, repo)
    listing = (await _listing(client, benchmark, ADMIN)).json()
    task_id = listing["tasks"][0]["task_id"]
    response = await _view(
        client,
        benchmark,
        {
            "open_paths": [ORCHESTRATOR, REFERENCE, TEMPLATE],
            "selected_task_ids": [task_id],
        },
        ADMIN,
    )
    assert response.status_code == 200, response.text
    row = await conversation(client, benchmark)
    assert row["context"]["editable_paths"] == [ORCHESTRATOR, REFERENCE]
    route = f"/task-qa/sessions/{row['session_id']}"
    for selected in ([REFERENCE], []):
        updated = await client.put(
            route + "/context",
            headers=as_user(ADMIN),
            json={
                "expected_revision": row["context_revision"],
                "context": {
                    "editable_paths": selected,
                    "prompt_selection": row["context"]["prompt_selection"],
                },
            },
        )
        assert updated.status_code == 200, updated.text
        row = updated.json()
        view = (await _listing(client, benchmark, ADMIN)).json()["view"]
        assert view["open_paths"] == [TEMPLATE, *selected]
        assert view["selected_task_ids"] == [task_id]
        assert (await conversation(client, benchmark))["context"][
            "editable_paths"
        ] == selected


async def test_qa_selects_executable_steps_from_the_shared_prompt_listing(
    client, session, qa, repo
):
    """QA-selected step instructions remain openable in the shared Prompts view."""
    folder = repo.folders["evals/tasks/alpha"]
    config = folder / "task.toml"
    config.write_text(config.read_text() + '\n[[steps]]\nname = "review"\n')
    step = folder / "steps/review/instruction.md"
    step.parent.mkdir(parents=True)
    step.write_text("Review this step.\n")
    repo.install()
    benchmark, _ = await _linked(client, repo)
    row = await conversation(client, benchmark)
    route = f"/task-qa/sessions/{row['session_id']}"
    path = "evals/tasks/alpha/steps/review/instruction.md"
    eligible = await client.get(route + "/prompts", headers=as_user(ADMIN))
    assert eligible.status_code == 200, eligible.text
    assert any(item["path"] == path for item in eligible.json())
    updated = await client.put(
        route + "/context",
        headers=as_user(ADMIN),
        json={
            "expected_revision": row["context_revision"],
            "context": {
                "editable_paths": [path],
                "prompt_selection": row["context"]["prompt_selection"],
            },
        },
    )
    assert updated.status_code == 200, updated.text
    listing = (await _listing(client, benchmark, ADMIN)).json()
    assert listing["view"]["open_paths"] == [path]
    assert path in listing["tasks"][0]["instruction_paths"]
    restored = await client.get(route, headers=as_user(ADMIN))
    assert restored.json()["context"]["editable_paths"] == [path]


async def test_send_snapshots_latest_prompt_ticks_without_rewriting_old_turns(
    client, session, qa, repo
):
    """A saved Prompts change reaches the model even before a QA page refetch."""
    benchmark, _ = await _linked(client, repo)
    row = await conversation(client, benchmark)
    route = f"/task-qa/sessions/{row['session_id']}"
    turn_ids = []
    for selected in ([ORCHESTRATOR], [SECURITY]):
        saved = await _view(client, benchmark, {"open_paths": selected}, ADMIN)
        assert saved.status_code == 200, saved.text
        sent = await client.post(
            route + "/messages",
            headers=as_user(ADMIN),
            json={
                "request_id": str(uuid4()),
                "message": "Read the selected prompt",
                "context_revision": row["context_revision"],
            },
        )
        assert sent.status_code == 200, sent.text
        turn_id = UUID(sent.json()["turn_id"])
        turn_ids.append(turn_id)
        turn = await session.get(TaskQaTurn, turn_id, populate_existing=True)
        assert turn.context["editable_paths"] == selected
        stored = await session.get(
            TaskQaSession, UUID(row["session_id"]), populate_existing=True
        )
        assert stored.context == row["context"]
        assert stored.context_revision == row["context_revision"]
        turn.status = "completed"
        await session.commit()
    first = await session.get(TaskQaTurn, turn_ids[0], populate_existing=True)
    assert first.context["editable_paths"] == [ORCHESTRATOR]
    restored = await client.get(route, headers=as_user(ADMIN))
    assert restored.json()["context"]["editable_paths"] == [SECURITY]


@pytest.mark.parametrize("selected", [ORCHESTRATOR, REFERENCE])
@pytest.mark.parametrize(
    "revoked, empty_listing", [(False, False), (True, False), (False, True)]
)
async def test_approval_uses_current_prompt_ticks_after_send_projection(
    client, session, qa, repo, monkeypatch, revoked, empty_listing, selected
):
    """Approval requires a current selection and a nonempty authoritative listing."""
    benchmark, _ = await _linked(client, repo)
    row = await conversation(client, benchmark)
    saved = await _view(client, benchmark, {"open_paths": [selected]}, ADMIN)
    assert saved.status_code == 200, saved.text
    turn, route, headers, value = await read_selected(client, session, row, selected)
    prepared = await client.post(
        route + "/tools",
        headers=headers,
        json={
            "turn_id": turn["turn_id"],
            "name": "prepare_proposal",
            "arguments": {
                "request_id": str(uuid4()),
                "rationale": "Clarify checklist",
                "changes": [
                    {
                        "path": selected,
                        "base_digest": value["digest"],
                        "content": "# Checklist\n- inspect the current diff\n",
                    }
                ],
            },
        },
    )
    assert prepared.status_code == 200, prepared.text
    if revoked:
        saved = await _view(client, benchmark, {"open_paths": []}, ADMIN)
        assert saved.status_code == 200, saved.text

    from ge_api.services.task_qa_prompt_discovery import discover_prompt_files

    listing_calls = 0

    async def counted_listing(*args, **kwargs):
        """Count authoritative prompt listings during approval."""
        nonlocal listing_calls
        listing_calls += 1
        discovery = await discover_prompt_files(*args, **kwargs)
        return replace(discovery, files=[]) if empty_listing else discovery

    monkeypatch.setattr(
        "ge_api.services.task_qa_prompt_discovery.discover_prompt_files",
        counted_listing,
    )
    target_before = await session.scalar(
        sa.select(PromptWorkspaceFile.digest)
        .join(PromptWorkspace)
        .where(
            PromptWorkspace.benchmark_id == benchmark,
            PromptWorkspaceFile.path == selected,
        )
    )
    approved = await client.post(
        f"/task-qa/sessions/{row['session_id']}/proposals/{prepared.json()['proposal_id']}/approve",
        headers=as_user(ADMIN),
    )
    assert listing_calls == 1
    rejected = revoked or empty_listing
    assert approved.status_code == (409 if rejected else 200), approved.text
    proposal = await session.get(
        TaskQaProposal,
        UUID(prepared.json()["proposal_id"]),
        populate_existing=True,
    )
    assert proposal is not None
    if rejected:
        assert proposal.status == "proposed"
        assert proposal.result == {}
        target_after = await session.scalar(
            sa.select(PromptWorkspaceFile.digest)
            .join(PromptWorkspace)
            .where(
                PromptWorkspace.benchmark_id == benchmark,
                PromptWorkspaceFile.path == selected,
            )
        )
        assert target_after == target_before
    else:
        assert approved.json()["status"] == "approved"


async def test_prompt_context_uses_explicit_empty_listing(
    session, bundle_storage, qa, monkeypatch
):
    """An explicit empty listing stays authoritative without a source reload."""
    from ge_api.services import task_qa_proposals

    async def repository_benchmark(db, row):
        """Model this session as repository-backed."""
        del db, row
        return uuid4()

    async def read_view(db, principal, benchmark_id):
        """Return an unsaved view with no open prompt paths."""
        del db, principal, benchmark_id
        return SimpleNamespace(open_paths=[], saved=False)

    async def unexpected_listing(*args, **kwargs):
        """The explicit empty listing must prevent a source reload."""
        del args, kwargs
        raise AssertionError("editable prompts were reloaded")

    monkeypatch.setattr(
        "ge_api.services.task_qa_proposals.repository_benchmark", repository_benchmark
    )
    monkeypatch.setattr("ge_api.services.prompt_workspaces.read_view", read_view)
    monkeypatch.setattr(
        "ge_api.services.task_qa_proposals.discover_prompt_files", unexpected_listing
    )
    row = await session.get_one(TaskQaSession, UUID(qa[0]["session_id"]))
    context = await task_qa_proposals.prompt_context(
        session,
        bundle_storage,
        ADMIN,
        None,
        row,
        {"editable_paths": []},
        mode="read",
        discovery=task_qa_proposals.PromptDiscovery([]),
    )
    assert context["editable_paths"] == []
    assert context["prompt_selection"] == []


@pytest.mark.parametrize(
    "failure",
    [
        HTTPException(503, "Source unavailable"),
        WorkspaceRefused("Source unavailable"),
        TaskTreeUnavailable("Source unavailable"),
    ],
)
async def test_read_failure_rolls_back_flushed_workspace_draft_deletion(
    client, session, qa, repo, monkeypatch, failure
):
    """A swallowed workspace failure cannot discard edited instructions on restore."""
    benchmark, _ = await _linked(client, repo)
    row = await conversation(client, benchmark)
    changed = await _put(
        client, benchmark, "evals/tasks/alpha/instruction.md", b"Keep my edit.\n"
    )
    assert changed.status_code == 200, changed.text
    draft = await session.scalar(sa.select(PromptWorkspaceDraft))
    assert draft is not None
    identity = (draft.workspace_id, draft.path)
    draft_id = draft.draft_id

    async def failed_rebase(db, *args, **kwargs):
        """Reproduce the flushed deletion before a workspace rebase raises."""
        current = await db.get_one(PromptWorkspaceDraft, identity)
        await db.delete(current)
        await db.flush()
        raise failure

    monkeypatch.setattr(
        "ge_api.services.task_qa_proposals.prompt_context", failed_rebase
    )
    response = await client.get(
        f"/task-qa/sessions/{row['session_id']}", headers=as_user(ADMIN)
    )
    assert response.status_code == 200, response.text
    assert response.json()["prompt_selection_error"] == "Source unavailable"
    await session.commit()
    retained = await session.get(PromptWorkspaceDraft, identity, populate_existing=True)
    assert retained is not None
    assert retained.draft_id == draft_id


async def test_stale_evidence_apply_preserves_new_prompt_ticks_and_fences_prompt_edits(
    client, session, qa, repo
):
    """Evidence saves follow current Prompts; stale edits cannot undo them."""
    benchmark, _ = await _linked(client, repo)
    row = await conversation(client, benchmark)
    route = f"/task-qa/sessions/{row['session_id']}/context"
    changed = await _view(client, benchmark, {"open_paths": [REFERENCE]}, ADMIN)
    assert changed.status_code == 200, changed.text
    original = row["context"]["prompt_selection"]
    update = await client.put(
        route,
        headers=as_user(ADMIN),
        json={
            "expected_revision": row["context_revision"],
            "context": {"editable_paths": original, "prompt_selection": original},
        },
    )
    assert update.status_code == 200, update.text
    assert update.json()["context"]["editable_paths"] == [REFERENCE]
    conflict = await client.put(
        route,
        headers=as_user(ADMIN),
        json={
            "expected_revision": update.json()["context_revision"],
            "context": {"editable_paths": [ORCHESTRATOR], "prompt_selection": original},
        },
    )
    assert conflict.status_code == 409, conflict.text
    assert (await _listing(client, benchmark, ADMIN)).json()["view"]["open_paths"] == [
        REFERENCE
    ]


async def test_benchmarks_without_skill_entrypoints_start_with_current_instructions(
    client, session, qa, repo
):
    """Instruction-only repositories still start with their executable prompts."""
    benchmark, _ = await _linked(client, repo, manifest=None)
    listing = (await _listing(client, benchmark, ADMIN)).json()
    expected = [task["path"] for task in listing["tasks"]]
    assert expected
    assert listing["view"]["open_paths"] == expected
    assert (await conversation(client, benchmark))["context"][
        "editable_paths"
    ] == expected


async def test_prompt_source_failure_preserves_history_and_refuses_new_scope(
    client, session, qa, repo, monkeypatch
):
    """A missing source stays visible without hiding old conversation content."""
    benchmark, _ = await _linked(client, repo)
    row = await conversation(client, benchmark)
    route = f"/task-qa/sessions/{row['session_id']}"
    sent = await client.post(
        route + "/messages",
        headers=as_user(ADMIN),
        json={
            "request_id": str(uuid4()),
            "message": "Read current prompts",
            "context_revision": row["context_revision"],
        },
    )
    assert sent.status_code == 200, sent.text
    turn = await session.get(
        TaskQaTurn, UUID(sent.json()["turn_id"]), populate_existing=True
    )
    turn.status, turn.answer = "completed", "Retained answer"
    await session.commit()

    async def unavailable(*args, **kwargs):
        """A disconnected source cannot resolve current prompt authority."""
        raise HTTPException(503, "GitHub repositories are not configured")

    monkeypatch.setattr(
        "ge_api.services.task_qa_proposals.discover_prompt_files", unavailable
    )
    read = await client.get(route, headers=as_user(ADMIN))
    assert read.status_code == 200, read.text
    assert read.json()["turns"][0]["answer"] == "Retained answer"
    assert (
        read.json()["prompt_selection_error"]
        == "GitHub repositories are not configured"
    )
    sent = await client.post(
        route + "/messages",
        headers=as_user(ADMIN),
        json={
            "request_id": str(uuid4()),
            "message": "Read current prompts",
            "context_revision": row["context_revision"],
        },
    )
    assert sent.status_code == 503, sent.text


@pytest.mark.parametrize("source_error", [False, True])
async def test_read_resolves_prompt_io_before_lock_and_preserves_racing_context(
    client, session, engine, qa, monkeypatch, source_error
):
    """Prompt reads run without a session lock and preserve newer evidence."""
    row, _ = qa
    order = []

    def record_lock(connection, cursor, statement, parameters, execution_context, many):
        """Observe the actual SQL lock around the simulated source IO."""
        if "task_qa_sessions" in statement and "FOR UPDATE" in statement:
            order.append("lock")
            connection.execute(
                sa.update(TaskQaSession)
                .where(TaskQaSession.session_id == UUID(row["session_id"]))
                .values(
                    context={
                        **row["context"],
                        "task_ids": [],
                        "task_sources": [],
                        "editable_paths": [],
                    },
                    context_revision=row["context_revision"] + 1,
                    next_sequence=4,
                )
            )

    async def resolve(
        db, storage, principal, github, stored, context, *, mode, discovery
    ):
        """A context update lands while prompt sources are being resolved."""
        order.append("resolve")
        assert mode == "read"
        if source_error:
            raise HTTPException(503, "Prompt source unavailable")
        return {
            **context,
            "editable_paths": ["latest/SKILL.md"],
            "prompt_selection": ["latest/SKILL.md"],
        }

    monkeypatch.setattr("ge_api.services.task_qa_proposals.prompt_context", resolve)
    sa.event.listen(engine.sync_engine, "before_cursor_execute", record_lock)
    try:
        response = await client.get(
            f"/task-qa/sessions/{row['session_id']}", headers=as_user(ADMIN)
        )
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", record_lock)
    assert response.status_code == 200, response.text
    assert order[0] == "resolve"
    assert "lock" in order
    assert response.json()["context"]["task_ids"] == []
    assert response.json()["context_revision"] == row["context_revision"] + 1
    assert response.json()["cursor"] == 3
    if source_error:
        assert response.json()["prompt_selection_error"] == "Prompt source unavailable"
        assert response.json()["context"]["editable_paths"] == []
    else:
        assert response.json()["prompt_selection_error"] is None
        assert response.json()["context"]["editable_paths"] == []


@pytest.mark.parametrize("selection", [None, [], ["references/example/SKILL.md"]])
async def test_refinement_targets_use_actual_enabled_skill_roots(
    client, session, qa, repo, selection
):
    """Refinement GET projects root defaults and explicitly selected support files."""
    from prompt_workspace_helpers import PLUGIN_FILES, PROMPTS_MANIFEST, committed

    root = ORCHESTRATOR.removesuffix("/SKILL.md")
    nested = root + "/references/example/SKILL.md"
    manifest = PROMPTS_MANIFEST.replace(
        b'["src/plugin/skills"]', b'["src/plugin/skills/review-orchestrator"]'
    )
    benchmark, _ = await _linked(client, repo, manifest=manifest)
    repo.install(
        committed(repo, PLUGIN_FILES | {nested: b"# Support example\n"}, manifest)
    )
    if selection is not None:
        saved = await _view(
            client,
            benchmark,
            {"open_paths": [root + "/" + path for path in selection]},
            ADMIN,
        )
        assert saved.status_code == 200, saved.text
    row = await conversation(client, benchmark)
    response = await client.get(
        f"/task-qa/sessions/{row['session_id']}/refinement-targets",
        headers=as_user(ADMIN),
    )
    assert response.status_code == 200, response.text
    target = response.json()[0]
    assert "review-orchestrator/references/example/SKILL.md" in target["paths"]
    assert target["default_paths"] == (
        ["review-orchestrator/SKILL.md"]
        if selection is None
        else ["review-orchestrator/" + path for path in selection]
    )


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("count", [200, 201])
async def test_nonrepository_prompt_selection_baseline_has_the_path_limit(
    client, session, qa, operation, count
):
    """Empty editable paths cannot bypass the baseline's existing 200-path cap."""
    context = {
        "editable_paths": [],
        "prompt_selection": [f"file-{i}.md" for i in range(count)],
    }
    if operation == "create":
        response = await client.post(
            "/task-qa/sessions", headers=as_user(ADMIN), json={"context": context}
        )
        accepted = 201
    else:
        created = await client.post(
            "/task-qa/sessions", headers=as_user(ADMIN), json={"context": {}}
        )
        assert created.status_code == 201, created.text
        row = created.json()
        response = await client.put(
            f"/task-qa/sessions/{row['session_id']}/context",
            headers=as_user(ADMIN),
            json={"expected_revision": row["context_revision"], "context": context},
        )
        accepted = 200
    assert response.status_code == (accepted if count == 200 else 422), response.text
