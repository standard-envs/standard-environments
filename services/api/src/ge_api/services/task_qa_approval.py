"""Detached approval inputs, revalidated before the candidate transaction writes."""

from __future__ import annotations

import json

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession
from ge_api.services.task_qa_prompt_reads import prepare_prompt_inputs
from ge_api.services.task_qa_prompt_types import ApprovalInputs
from ge_core.github_app import GithubApp
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


def approval_state(row: TaskQaSession, proposal: TaskQaProposal) -> str:
    """Detect a changed scope or displayed candidate across detached remote IO."""
    return json.dumps(
        {
            "benchmark": row.benchmark_id,
            "revision": row.context_revision,
            "context": row.context,
            "turn": proposal.turn_id,
            "request": proposal.request_id,
            "rationale": proposal.rationale,
            "changes": proposal.changes,
        },
        sort_keys=True,
        default=str,
    )


async def prepare_approval_inputs(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    proposal: TaskQaProposal,
) -> ApprovalInputs:
    """Fetch authorized immutable bases while discarding every discovery-side write."""
    state = approval_state(row, proposal)
    paths = {change["path"] for change in proposal.changes}
    inputs = await prepare_prompt_inputs(
        db, storage, principal, github, row, row.context, paths
    )
    return ApprovalInputs(
        inputs.discovery, inputs.prepared, inputs.committed_blobs, state
    )
