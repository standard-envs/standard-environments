"""Detached approval inputs, revalidated before the candidate transaction writes."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession
from ge_api.services import prompt_workspaces as workspace
from ge_api.services import task_qa_proposals as proposals
from ge_api.services.authoring import MAX_FILE_BYTES
from ge_api.services.task_qa_proposals import PromptDiscovery
from ge_core.github_app import GithubApp
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage, StoredObject


@dataclass(frozen=True)
class ApprovalInputs:
    """Remote bases and the conversation/candidate state that authorized their fetch."""

    state: str
    discovery: PromptDiscovery
    prepared: workspace.RepoRead | None
    committed_blobs: dict[str, StoredObject]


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
    candidate = TaskQaSession(benchmark_id=row.benchmark_id)
    context: dict[str, Any] = row.context
    paths = {change["path"] for change in proposal.changes}
    source = await proposals.prepare_prompt_sources(db, principal, row)
    await db.commit()
    prepared = await proposals.fetch_prompt_sources(source, github)
    blobs: dict[str, StoredObject] = {}
    remote: list[tuple[str, str]] = []
    try:
        discovery = await proposals.discover_prompt_files(
            db, storage, principal, github, candidate, context, prepared=prepared
        )
        if prepared is not None:
            assert github is not None and candidate.benchmark_id is not None
            files = {
                entry.path: entry
                for report in prepared.reports
                for entry in report.tree or []
            }
            remote = [
                (item["path"], files[item["path"]].sha)
                for item in discovery.files
                if item["kind"] == "skill" and item["path"] in paths
            ]
    finally:
        await db.rollback()
    if prepared is not None:
        assert github is not None
        for path, sha in remote:
            if sha in blobs:
                continue
            data = bytearray()
            async for chunk in github.blob(prepared.token, prepared.full_name, sha):
                if len(data) + len(chunk) > MAX_FILE_BYTES:
                    raise HTTPException(413, "Prompt exceeds 2 MiB")
                data.extend(chunk)
            actual = hashlib.sha1(b"blob %d\0" % len(data), usedforsecurity=False)
            actual.update(data)
            if actual.hexdigest() != sha:
                raise workspace.WorkspaceRefused(
                    f"Prepared prompt base changed: {path}"
                )
            blobs[sha] = await storage.put_bytes(bytes(data))
    return ApprovalInputs(state, discovery, prepared, blobs)
