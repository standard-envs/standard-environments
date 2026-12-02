"""Benchmark skill refinement follows its canonical Prompts selection."""

from uuid import UUID, uuid4

import pytest
from analyses_api_support import _job
from prompt_workspace_helpers import as_new_commit
from plugin_runs_api_support import ADMIN
from test_prompt_workspaces_api import (
    ORCHESTRATOR,
    PROMPTS_MANIFEST,
    SKILLS,
    _linked,
    _put,
)
from test_repo_imports_api import _imports
from test_repo_imports_api import repo as repo  # noqa: F401
from task_qa_api_support import qa as qa  # noqa: F401

from ge_api.db.tables import SkillOverlay
from ge_api.db.tables.skill_refinements import SkillRefinement
from ge_api.services import skill_refinement as service
from ge_api.services.task_tree import read_manifest, read_manifest_file
from ge_api.testing import as_user
from ge_core.layer_manifest import LayerEntry


@pytest.fixture
async def prompt_refinement(client, session, qa, repo):
    """A repository benchmark with two enabled skills and completed run evidence."""
    benchmark_id, source_id = await _linked(client, repo)
    imported = await _imports(client, source_id)
    task_id = imported[0]["tasks"][0]["task_id"]
    job = await _job(session, ADMIN)
    job.task_id = UUID(task_id)
    await session.commit()
    response = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={
            "benchmark_id": benchmark_id,
            "context": {"task_ids": [task_id], "job_ids": [str(job.job_id)]},
        },
    )
    assert response.status_code == 201, response.text
    row = response.json()
    return (
        benchmark_id,
        f"/task-qa/sessions/{row['session_id']}",
        {
            "request_id": str(uuid4()),
            "objective": "Inspect checked evidence across enabled skills",
            "prompt_workspace": True,
            "editable_paths": [
                "review-orchestrator/SKILL.md",
                "review-security/SKILL.md",
            ],
            "expected_context_revision": row["context_revision"],
        },
    )


































