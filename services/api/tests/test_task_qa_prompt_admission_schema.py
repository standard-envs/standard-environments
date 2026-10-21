"""Task QA documents the existing retryable prompt-listing admission outcome."""

from contextlib import ExitStack
from uuid import uuid4

import pytest
from prompt_workspace_helpers import ORCHESTRATOR, PLUGIN_FILES, _linked
from test_plugin_runs_api import ADMIN
from test_repo_imports_api import _imports
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import message, runtime
from test_task_qa_api import qa as qa  # noqa: F401

from ge_api import prompt_listing_limits as limits
from ge_api.services.task_qa import digest
from ge_api.testing import as_user

_OPERATIONS = [
    ("create", "post", "/task-qa/sessions"),
    ("selection", "put", "/task-qa/sessions/{session_id}/context"),
    ("prompts", "get", "/task-qa/sessions/{session_id}/prompts"),
    (
        "approve",
        "post",
        "/task-qa/sessions/{session_id}/proposals/{proposal_id}/approve",
    ),
    (
        "experiment",
        "post",
        "/task-qa/sessions/{session_id}/proposals/{proposal_id}/experiment",
    ),
    ("tools", "post", "/task-qa/runtime/{session_id}/{generation}/tools"),
]


@pytest.fixture
async def repository_prompt_session(client, session, qa, repo):
    """Prepare a real repository conversation and candidate without a model call."""
    benchmark, source = await _linked(client, repo)
    imported = await _imports(client, source)
    context = {
        "editable_paths": [ORCHESTRATOR],
        "task_ids": [task["task_id"] for task in imported[0]["tasks"]],
    }
    body = {"benchmark_id": benchmark, "context": context}
    created = await client.post("/task-qa/sessions", json=body, headers=as_user(ADMIN))
    assert created.status_code == 201, created.text
    row = created.json()
    turn, _ = await message(client, row)
    runtime_path, capability = await runtime(session, row)
    assert (
        await client.post(runtime_path + "/next", headers=capability)
    ).status_code == 200
    candidate = await client.post(
        runtime_path + "/tools",
        headers=capability,
        json={
            "turn_id": turn["turn_id"],
            "name": "prepare_proposal",
            "arguments": {
                "request_id": str(uuid4()),
                "rationale": "Require behavioral evidence",
                "changes": [
                    {
                        "path": ORCHESTRATOR,
                        "base_digest": digest(PLUGIN_FILES[ORCHESTRATOR]),
                        "content": PLUGIN_FILES[ORCHESTRATOR].decode()
                        + "Check behavioral evidence.\n",
                    }
                ],
            },
        },
    )
    assert candidate.status_code == 200, candidate.text
    return row, body, turn, runtime_path, capability, candidate.json()["proposal_id"]


@pytest.mark.parametrize("operation,method,schema_path", _OPERATIONS)
async def test_task_qa_prompt_admission_matches_documented_response(
    client, api_app, repository_prompt_session, operation, method, schema_path
):
    """All discovery callers return the real shared429 and declare it to clients."""
    row, creation, turn, runtime_path, capability, proposal = repository_prompt_session
    prefix = f"/task-qa/sessions/{row['session_id']}"
    proposal_path = f"{prefix}/proposals/{proposal}"
    if operation == "selection":
        completed = await client.post(
            runtime_path + "/events",
            headers=capability,
            json={
                "event_id": str(uuid4()),
                "turn_id": turn["turn_id"],
                "kind": "completed",
            },
        )
        assert completed.status_code == 200, completed.text
    if operation == "experiment":
        approved = await client.post(proposal_path + "/approve", headers=as_user(ADMIN))
        assert approved.status_code == 200, approved.text
    path = schema_path.format(
        session_id=row["session_id"], proposal_id=proposal, generation=1
    )
    kwargs = {"headers": as_user(ADMIN)}
    if operation == "create":
        kwargs["json"] = creation
    elif operation == "selection":
        kwargs["json"] = {
            "context": creation["context"],
            "expected_revision": row["context_revision"],
        }
    elif operation == "tools":
        kwargs = {
            "headers": capability,
            "json": {"turn_id": turn["turn_id"], "name": "prompts"},
        }
    with ExitStack() as held:
        for _ in range(limits.MAX_LISTINGS_PER_USER):
            held.enter_context(limits.listing_slot(ADMIN))
        response = await client.request(method, path, **kwargs)
    assert response.status_code == 429, response.text
    assert response.headers["Retry-After"] == "30"
    assert response.json()["detail"] == "Prompt listing is busy; retry shortly"
    available = await client.get(prefix + "/prompts", headers=as_user(ADMIN))
    assert available.status_code == 200, available.text
    declared = api_app.openapi()["paths"][schema_path][method]["responses"]
    assert "429" in declared
    assert declared["429"]["description"] == response.json()["detail"]


async def test_direct_prompts_admission_schema_keeps_route_parity(api_app):
    """Existing direct listing, picks and file declarations retain retryable429."""
    paths = api_app.openapi()["paths"]
    operations = [
        ("/custom-benchmarks/{benchmark_id}/prompts", "get"),
        ("/custom-benchmarks/{benchmark_id}/prompts/picks", "put"),
        *[
            ("/custom-benchmarks/{benchmark_id}/prompts/files/{path}", method)
            for method in ("get", "put", "delete")
        ],
    ]
    for path, method in operations:
        assert "429" in paths[path][method]["responses"]
    assert "429" not in paths["/task-qa/sessions/{session_id}"]["get"]["responses"]
