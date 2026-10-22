"""Freeze executable prompt arms for reviewed Task QA comparisons."""

from __future__ import annotations

from difflib import unified_diff
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import DraftRevision, Task
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession, TaskQaTurn
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.authoring import (
    create_or_resume_draft,
)
from ge_api.services.task_qa import authorize_context, digest
from ge_api.services.task_qa_prompt_discovery import (
    repository_benchmark,
)
from ge_api.services.task_qa_prompt_types import PromptInputs
from ge_api.services.task_qa_proposals import _prepared_prompt_bytes
from ge_api.services.task_tree import ManifestReadBudget, read_manifest_file
from ge_core.github_app import GithubApp
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


async def comparison_diffs(
    db: AsyncSession,
    storage: ObjectStorage,
    drafts: dict[str, Any],
    *,
    budget: ManifestReadBudget | None = None,
) -> list[dict[str, str]]:
    """Expose every prompt delta in the frozen task arms, including prior edits."""
    budget = budget or ManifestReadBudget()
    diffs = []
    for task_id, reference in drafts.items():
        with budget.working_set():
            diffs.extend(
                await _task_comparison_diffs(db, storage, task_id, reference, budget)
            )
    return diffs


async def _task_comparison_diffs(
    db: AsyncSession,
    storage: ObjectStorage,
    task_id: str,
    reference: dict[str, Any],
    budget: ManifestReadBudget,
) -> list[dict[str, str]]:
    """Release one task's full manifests and prompt bytes after deriving its diffs."""
    diffs = []
    task = await db.get_one(Task, UUID(task_id))
    revision = await db.get_one(DraftRevision, UUID(reference["expected_revision_id"]))
    assert task.archive_digest is not None
    manifests = await budget.read(
        storage, [task.archive_digest, revision.manifest_digest]
    )
    before = manifests[task.archive_digest]
    after = manifests[revision.manifest_digest]
    old = {entry.path: entry for entry in before}
    new = {entry.path: entry for entry in after}
    declared = await workspace.instruction_paths(storage, before, budget=budget)
    for path in declared:
        if old.get(path) == new.get(path):
            continue
        previous = (
            (await read_manifest_file(storage, before, path)).content
            if path in old
            else ""
        )
        current = (
            (await read_manifest_file(storage, after, path)).content
            if path in new
            else ""
        )
        diffs.append(
            {
                "path": f"{task_id}/{path}",
                "diff": "".join(
                    unified_diff(
                        previous.splitlines(keepends=True),
                        current.splitlines(keepends=True),
                        fromfile=f"committed/{path}",
                        tofile=f"edited/{path}",
                    )
                ),
            }
        )
    return diffs


async def _prompt_draft_revision(
    db: AsyncSession,
    storage: ObjectStorage,
    task_id: UUID,
    draft_id: UUID,
    *,
    budget: ManifestReadBudget,
) -> UUID:
    """Freeze only drafts whose changed files are declared executable instructions."""
    with budget.working_set():
        task = await db.get_one(Task, task_id)
        assert task.archive_digest is not None
        entries = (await budget.read(storage, [task.archive_digest]))[
            task.archive_digest
        ]
        declared = await workspace.instruction_paths(storage, entries, budget=budget)
        revision, changed = await workspace.task_draft_changes(
            db, storage, task_id, draft_id, budget=budget
        )
        if set(changed) - set(declared):
            raise HTTPException(
                409, "This draft also changes code or grading; use a prompt-only draft"
            )
        return revision


async def _collection_experiment(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    context: dict[str, Any],
    proposal: TaskQaProposal,
    budget: ManifestReadBudget,
) -> dict[str, Any]:
    """Freeze collection task drafts without repository overlay preparation."""
    drafts = {}
    for task_id in context.get("task_ids", []):
        draft = await create_or_resume_draft(db, storage, principal, UUID(task_id))
        revision = await _prompt_draft_revision(
            db, storage, UUID(task_id), draft.draft_id, budget=budget
        )
        drafts[task_id] = {
            "draft_id": str(draft.draft_id),
            "expected_revision_id": str(revision),
        }
    return {
        "prompt_diffs": await comparison_diffs(db, storage, drafts, budget=budget),
        "task_ids": list(drafts),
        "affected_task_ids": sorted(
            {change["target"]["task_id"] for change in proposal.changes}
        ),
        "task_drafts": drafts,
        "committed_overlay_id": None,
        "edited_overlay_id": None,
        "commit": "immutable tasks",
    }


async def prepare_experiment(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    proposal: TaskQaProposal,
    key_prefix: str,
    inputs: PromptInputs | None,
) -> dict[str, Any]:
    """Freeze executable prompt arms for the existing reviewed comparison launcher."""
    turn = await db.get(TaskQaTurn, proposal.turn_id)
    if (
        row.owner_id != principal.user_id
        or proposal.session_id != row.session_id
        or turn is None
        or turn.session_id != row.session_id
    ):
        raise HTTPException(404, "Proposal turn not found in this conversation")
    context = await authorize_context(db, principal, row.benchmark_id, turn.context)
    benchmark_id = await repository_benchmark(db, row)
    if proposal.status != "approved":
        raise HTTPException(
            409, "Approve a benchmark prompt proposal before configuring its comparison"
        )
    if proposal.experiment:
        return proposal.experiment
    if benchmark_id is not None:
        raise HTTPException(
            409, "Test approved repository prompt edits from the Prompts tab"
        )
    assert inputs is not None
    # Review 4330866953: authoring digest reads keep per-object validation.
    # Comparisons release full inputs per task; no aggregate allowance applies.
    budget = ManifestReadBudget()
    for change in proposal.changes:
        current = await _prepared_prompt_bytes(
            db,
            storage,
            principal,
            github,
            row,
            change["target"],
            inputs,
            None,
        )
        if digest(current) != change["digest"]:
            raise HTTPException(409, "Approved prompt changed; prepare a new proposal")
        del current
    # Collection identity locks serialize draft writes through storage.
    proposal.experiment = await _collection_experiment(
        db, storage, principal, context, proposal, budget
    )
    return proposal.experiment
