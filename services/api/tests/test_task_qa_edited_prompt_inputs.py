"""Current workspace edits do not depend on fetching their committed GitHub base."""

from uuid import uuid4

import httpx
import pytest
from prompt_workspace_helpers import (
    ORCHESTRATOR,
    PLUGIN_FILES,
    PROMPTS_MANIFEST,
    _files,
    _put,
    committed,
)
from task_qa_prompt_concurrency_support import saved_prompt_view as saved_prompt_view
from task_qa_prompt_concurrency_support import session as session
from test_repo_imports_api import FakeRepo
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_runtime_prompt_discovery import (
    active_prompt_turn as active_prompt_turn,
)

from ge_api.services import task_qa_approval, task_qa_prompt_reads
from ge_api.services.authoring import MAX_FILE_BYTES
from ge_api.services.task_qa import digest
from ge_api.testing import as_user


@pytest.mark.parametrize("operation", ["read_prompt", "prepare_proposal", "approve"])
@pytest.mark.parametrize(
    "fault,mutation",
    [
        ("oversize", None),
        ("unavailable", None),
        ("oversize", "discard"),
        ("oversize", "replace"),
    ],
)
async def test_current_edit_skips_committed_base_and_rechecks_changes(
    client, api_app, repo, active_prompt_turn, monkeypatch, fault, mutation, operation
):
    """Read current edits and refuse stale candidates without a blob fallback."""
    benchmark, session_id, turn_id, principal = active_prompt_turn
    current = b"# Current saved prompt.\n"
    replacement = b"# Concurrent saved prompt.\n"
    candidate = "# Reviewed candidate.\n"
    headers = {"X-QA-Capability": "private-capability"}
    tools = f"/task-qa/runtime/{session_id}/1/tools"
    request = {
        "turn_id": str(turn_id),
        "name": "prepare_proposal",
        "arguments": {
            "request_id": str(uuid4()),
            "rationale": "Review the saved workspace prompt",
            "changes": [
                {
                    "path": ORCHESTRATOR,
                    "base_digest": digest(current),
                    "content": candidate,
                }
            ],
        },
    }
    saved = await _put(client, str(benchmark), ORCHESTRATOR, current, principal.user_id)
    assert saved.status_code == 200, saved.text
    proposal_id = None
    if operation == "approve":
        proposed = await client.post(tools, headers=headers, json=request)
        assert proposed.status_code == 200, proposed.text
        proposal_id = proposed.json()["proposal_id"]

    # The real tree and Git object ID describe an oversized committed file.
    large = b"x" * (MAX_FILE_BYTES + 1)
    sha = FakeRepo._blob_sha(large)
    repo.install(
        committed(
            repo, files={**PLUGIN_FILES, ORCHESTRATOR: large}, manifest=PROMPTS_MANIFEST
        )
    )
    saved = await _put(client, str(benchmark), ORCHESTRATOR, current, principal.user_id)
    assert saved.status_code == 200, saved.text
    transport = api_app.state.github_app._client._transport
    original_handler = transport.handler
    blob_reads = []

    def selected_blob(request):
        """Observe actual GithubApp blob requests while serving the declared base."""
        if request.url.path.endswith(f"/git/blobs/{sha}"):
            blob_reads.append(request.url.path)
            if fault == "unavailable":
                return httpx.Response(503, json={"message": "Unavailable"})
        return original_handler(request)

    monkeypatch.setattr(transport, "handler", selected_blob)
    original_prepare = task_qa_prompt_reads.prepare_prompt_inputs

    async def prepared(*args, **kwargs):
        """Apply a real concurrent workspace mutation after detached inputs finish."""
        inputs = await original_prepare(*args, **kwargs)
        if mutation == "discard":
            changed = await client.delete(
                _files(str(benchmark), ORCHESTRATOR), headers=as_user(principal.user_id)
            )
            assert changed.status_code == 204, changed.text
        elif mutation == "replace":
            changed = await _put(
                client, str(benchmark), ORCHESTRATOR, replacement, principal.user_id
            )
            assert changed.status_code == 200, changed.text
        return inputs

    monkeypatch.setattr(task_qa_prompt_reads, "prepare_prompt_inputs", prepared)
    monkeypatch.setattr(task_qa_approval, "prepare_prompt_inputs", prepared)
    if operation == "approve":
        response = await client.post(
            f"/task-qa/sessions/{session_id}/proposals/{proposal_id}/approve",
            headers=as_user(principal.user_id),
        )
    else:
        body = (
            request
            if operation == "prepare_proposal"
            else {
                "turn_id": str(turn_id),
                "name": "read_prompt",
                "arguments": {"path": ORCHESTRATOR},
            }
        )
        response = await client.post(tools, headers=headers, json=body)
    refused = mutation == "discard" or (
        mutation == "replace" and operation != "read_prompt"
    )
    assert response.status_code == (409 if refused else 200), response.text
    assert blob_reads == []
    if mutation == "discard" and operation == "read_prompt":
        assert response.json()["detail"] == (
            "Prepared prompt base is unavailable; retry the request"
        )
    if not refused and operation == "read_prompt":
        assert (
            response.json()["content"]
            == (replacement if mutation else current).decode()
        )
    elif not refused and operation == "approve":
        assert response.json()["status"] == "approved"
