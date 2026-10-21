"""Freeze executable prompt arms for reviewed Task QA comparisons."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from difflib import unified_diff
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import prompt_listing_limits
from ge_api.db.tables import DraftRevision, Task
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession, TaskQaTurn
from ge_api.prompt_workspace_schemas import PromptListingRead, PromptOverlaysRead
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.authoring import (
    AuthoringNotFound,
    create_or_resume_draft,
    get_draft,
)
from ge_api.services.task_qa import authorize_context, digest
from ge_api.services.task_qa_prompt_discovery import (
    PROMPT_SUFFIXES,
    repository_benchmark,
)
from ge_api.services.task_qa_prompt_types import PromptInputs
from ge_api.services.task_qa_proposals import _prepared_prompt_bytes, _prompt_content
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


async def _repository_artifacts(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp,
    benchmark_id: UUID,
    key_prefix: str,
    prepared: workspace.RepoRead | None,
    repo: workspace.RepoPrompts | None,
    budget: ManifestReadBudget,
) -> tuple[PromptListingRead, dict[str, Any], PromptOverlaysRead, list[dict[str, str]]]:
    """Build frozen repository arms and their diffs under the caller's admission."""
    assert prepared is not None
    listing = await workspace.list_prepared_prompts(
        db, storage, principal, benchmark_id, github, prepared=prepared
    )
    if (
        any(
            file.edited and not file.path.endswith(PROMPT_SUFFIXES)
            for skill in listing.skills
            for file in skill.files
        )
        or listing.unlisted
    ):
        raise HTTPException(
            409,
            "Remove unrelated skill or unlisted edits before this prompt comparison",
        )
    drafts = {}
    for task in listing.tasks:
        if task.draft_id and task.revision_id:
            revision = await _prompt_draft_revision(
                db, storage, task.task_id, task.draft_id, budget=budget
            )
            drafts[str(task.task_id)] = {
                "draft_id": str(task.draft_id),
                "expected_revision_id": str(revision),
            }
    # Bind edited CAS digests before overlay streaming releases the workspace lock.
    edited_skill_reads = {
        file.path: await workspace.read_prompt_file(
            db,
            storage,
            principal,
            github,
            benchmark_id,
            file.path,
            prepared=repo,
            admitted=True,
        )
        for skill in listing.skills
        for file in skill.files
        if file.edited
    }
    overlays = await workspace.build_overlays(
        db,
        storage,
        principal,
        github,
        benchmark_id,
        key_prefix=key_prefix,
        prepared=prepared,
        admitted=True,
    )
    diffs = await comparison_diffs(db, storage, drafts, budget=budget)
    base = await workspace.load_base(db, principal, benchmark_id)
    assert repo is not None
    entries = {entry.path: entry for entry in repo.tree}
    for skill in listing.skills:
        for file in skill.files:
            if not file.edited:
                continue
            previous = await _prompt_content(
                github.blob(repo.token, base.source.full_name, entries[file.path].sha)
            )
            current = await _prompt_content(edited_skill_reads.pop(file.path))
            diffs.append(
                {
                    "path": file.path,
                    "diff": "".join(
                        unified_diff(
                            previous.decode().splitlines(keepends=True),
                            current.decode().splitlines(keepends=True),
                            fromfile=f"committed/{file.path}",
                            tofile=f"edited/{file.path}",
                        )
                    ),
                }
            )
            del previous, current
    return listing, drafts, overlays, diffs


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
    from ge_api.services.task_qa import session_for
    from ge_api.services.task_qa_approval import approval_state

    state = approval_state(row, proposal)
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
    assert inputs is not None
    with (
        prompt_listing_limits.listing_slot(principal.user_id)
        if benchmark_id is not None
        else nullcontext()
    ):
        # Review 4330866953: authoring digest reads keep per-object validation.
        # Comparisons release full inputs per task; no aggregate allowance applies.
        budget = ManifestReadBudget()
        repo = None
        prepared = inputs.prepared
        if benchmark_id is not None:
            await workspace.lock_source(db, benchmark_id)
            await workspace.lock_source_import(db, benchmark_id)
            base = await workspace.load_base(db, principal, benchmark_id, refresh=True)
            if inputs.prepared is None:
                raise HTTPException(
                    409, "Repository source changed; reload before comparison"
                )
            assert github is not None
            repo = await workspace.open_repo(
                db, base, github, principal, prepared=inputs.prepared
            )
            if (
                await workspace.read_prompt_source_identity(db, benchmark_id)
                != inputs.discovery.source
            ):
                raise HTTPException(
                    409, "Repository prompt source changed; reload before comparison"
                )
            # The validated bind may update canonical repository metadata.
            prepared = replace(
                inputs.prepared,
                prepared=await workspace.prepare_repo_read(db, principal, benchmark_id),
            )
        for change in proposal.changes:
            current = await _prepared_prompt_bytes(
                db,
                storage,
                principal,
                github,
                row,
                change["target"],
                inputs,
                repo,
                admitted=True,
            )
            if digest(current) != change["digest"]:
                raise HTTPException(
                    409, "Approved prompt changed; prepare a new proposal"
                )
            del current
        if benchmark_id is None:
            # Collection identity locks serialize draft writes through storage.
            # Repository streaming releases locks and requires the final recheck.
            proposal.experiment = await _collection_experiment(
                db, storage, principal, context, proposal, budget
            )
            return proposal.experiment
        if github is None:
            raise HTTPException(503, "GitHub repositories are not configured")
        listing, drafts, overlays, diffs = await _repository_artifacts(
            db,
            storage,
            principal,
            github,
            benchmark_id,
            key_prefix,
            prepared,
            repo,
            budget,
        )
        # Finish overlay cache writes before reacquiring conversation and source locks.
        await db.commit()
        await db.refresh(row, with_for_update=True)
        row = await session_for(db, principal, row.session_id)
        await db.refresh(proposal, with_for_update=True)
        if proposal.status != "approved" or approval_state(row, proposal) != state:
            raise HTTPException(
                409, "Conversation or proposal changed; reload before comparison"
            )
        await workspace.lock_source(db, benchmark_id)
        await workspace.lock_source_import(db, benchmark_id)
        base = await workspace.load_base(db, principal, benchmark_id, refresh=True)
        assert prepared is not None
        workspace.revalidate_repo_read(base, prepared)
        if (
            await workspace.read_prompt_source_identity(db, benchmark_id)
            != inputs.discovery.source
        ):
            raise HTTPException(
                409, "Repository prompt source changed; reload before comparison"
            )
        if proposal.experiment:
            return proposal.experiment
        for task_id, reference in sorted(drafts.items()):
            try:
                draft = await get_draft(
                    db, principal, UUID(reference["draft_id"]), for_update=True
                )
            except AuthoringNotFound as exc:
                raise HTTPException(
                    409, "Task draft changed; retry comparison preparation"
                ) from exc
            if (
                draft.base_task_id != UUID(task_id)
                or str(draft.current_revision_id) != reference["expected_revision_id"]
            ):
                raise HTTPException(
                    409, "Task draft changed; retry comparison preparation"
                )
        proposal.experiment = {
            "prompt_diffs": diffs,
            "task_ids": [str(task.task_id) for task in listing.tasks],
            "affected_task_ids": [str(task.task_id) for task in listing.tasks]
            if any(change["target"]["kind"] == "skill" for change in proposal.changes)
            else sorted({change["target"]["task_id"] for change in proposal.changes}),
            "task_drafts": drafts,
            "committed_overlay_id": str(overlays.committed_overlay_id)
            if overlays.committed_overlay_id
            else None,
            "edited_overlay_id": str(overlays.edited_overlay_id)
            if overlays.edited_overlay_id
            else None,
            "commit": listing.commit,
        }
        return proposal.experiment
