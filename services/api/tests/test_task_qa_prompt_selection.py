"""Prompts ticks are the per-user benchmark scope for future QA proposals."""

from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from plugin_runs_api_support import ADMIN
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
from task_qa_api_support import qa as qa  # noqa: F401
from task_qa_prompt_sources_support import read_selected

from ge_api.db.tables import PromptWorkspaceDraft
from ge_api.db.tables.prompt_workspaces import PromptWorkspace, PromptWorkspaceFile
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession, TaskQaTurn
from ge_api.services.prompt_workspaces import WorkspaceRefused
from ge_api.services.task_qa_proposals import NOT_PROMPT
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


























def test_collection_picks_have_no_file_count_cap() -> None:
    """A collection may pick any number of instruction files; no count is refused."""
    from ge_api.task_qa_schemas import QaContext

    paths = [f"task-{index}/instruction.md" for index in range(300)]
    assert QaContext(editable_paths=paths).editable_paths == paths


def test_apply_refusal_names_why_a_ticked_file_is_unavailable() -> None:
    """A ticked file Task QA cannot edit gets its reason, not a request to tick it."""
    from ge_api.services.task_qa_proposals import apply_refusal

    context = {
        "editable_paths": [REFERENCE],
        "unavailable_prompts": [{"path": ORCHESTRATOR, "reason": "Changed upstream"}],
    }
    assert apply_refusal(ORCHESTRATOR, context) == (
        f"{ORCHESTRATOR} cannot be edited in Task QA: Changed upstream"
    )
    assert apply_refusal(SECURITY, context) == (
        f"{SECURITY} is not ticked in Prompts; tick it to apply"
    )


