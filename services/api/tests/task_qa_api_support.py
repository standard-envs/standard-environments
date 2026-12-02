"""Conversation isolation, event fencing, approval and prompt-only boundaries."""

from __future__ import annotations

import hashlib
import shutil
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from plugin_runs_api_support import (
    ADMIN,
    CODEX_PICK,
    NATIVE_PICKS,
    _credential,
    _with_gateway,
)
from test_repo_imports_api import repo as repo  # noqa: F401 -- fixture
from task_tree_api_support import _published_task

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










































