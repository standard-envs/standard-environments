"""Newly admitted repository routes return their documented retryable refusal."""

from contextlib import ExitStack
from uuid import uuid4

import pytest
from test_plugin_runs_api import ADMIN
from test_skill_refinement_drafts import candidate as candidate
from test_skill_refinement_drafts import (
    prompt_refinement as prompt_refinement,  # noqa: F401
)
from test_skill_refinement_drafts import qa as qa  # noqa: F401
from test_skill_refinement_drafts import repo as repo  # noqa: F401

from ge_api import prompt_listing_limits as limits
from ge_api.testing import as_user
from ge_core.github_app import pull_state


@pytest.mark.parametrize(
    "operation", ["tree", "overlays", "publish", "targets", "prepare", "decision"]
)
async def test_repository_routes_return_documented_busy_response(
    client, api_app, candidate, repo, operation
):
    """Real authenticated requests refuse before remote I/O and retain Retry-After."""
    benchmark, prefix, creation, row = candidate
    root = f"/custom-benchmarks/{benchmark}/prompts"
    path, method, body = root + "/tree", "get", None
    schema_path = "/custom-benchmarks/{benchmark_id}/prompts/tree"
    if operation == "overlays":
        path, method = root + "/overlays", "post"
        schema_path = "/custom-benchmarks/{benchmark_id}/prompts/overlays"
    elif operation == "publish":
        path, method = root + "/pull-request", "post"
        schema_path = "/custom-benchmarks/{benchmark_id}/prompts/pull-request"
        body = {
            "code": "unused",
            "state": pull_state(api_app.state.github_app.config, ADMIN, benchmark),
        }
    elif operation == "targets":
        path = prefix + "/refinement-targets"
        schema_path = "/task-qa/sessions/{session_id}/refinement-targets"
    elif operation == "prepare":
        path, method = prefix + "/refinements", "post"
        schema_path = "/task-qa/sessions/{session_id}/refinements"
        body = {**creation, "request_id": str(uuid4())}
    elif operation == "decision":
        path, method = prefix + f"/refinements/{row.refinement_id}/decision", "post"
        schema_path = (
            "/task-qa/sessions/{session_id}/refinements/{refinement_id}/decision"
        )
        body = {
            "decision": "apply_draft",
            "reason": "Reviewed candidate",
            "reviewed_candidate_overlay_id": str(row.candidate_overlay_id),
        }
    reads = (repo.blob_reads, repo.tree_reads)
    with ExitStack() as held:
        for _ in range(limits.MAX_LISTINGS_PER_USER):
            held.enter_context(limits.listing_slot(ADMIN))
        response = await client.request(method, path, json=body, headers=as_user(ADMIN))
    assert response.status_code == 429, response.text
    assert response.headers["Retry-After"] == "30"
    assert response.json()["detail"] == "Prompt listing is busy; retry shortly"
    assert (repo.blob_reads, repo.tree_reads) == reads
    assert limits._listings_in_flight == {}
    documented = api_app.openapi()["paths"][schema_path][method]["responses"]["429"]
    assert documented["description"] == response.json()["detail"]
