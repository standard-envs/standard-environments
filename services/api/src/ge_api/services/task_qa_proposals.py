"""Explicitly selected prompt text, isolated candidates and atomic approval."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from difflib import unified_diff
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import prompt_listing_limits
from ge_api.db.tables import DraftRevision, RepoBenchmark, Task
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession, TaskQaTurn
from ge_api.prompt_workspace_schemas import PromptViewWrite
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.authoring import (
    MAX_FILE_BYTES,
    create_or_resume_draft,
    read_draft_file,
    write_draft_file,
)
from ge_api.services.task_qa import (
    append_event,
    authorize_context,
    digest,
    record_evidence,
)
from ge_api.services.task_qa_prompt_types import ApprovalInputs, PromptInputs
from ge_api.services.task_qa_prompt_types import PromptDiscovery as PromptDiscovery
from ge_api.services.task_tree import (
    ManifestReadBudget,
    read_manifest_file,
    read_visible_task_manifests,
)
from ge_api.task_qa_schemas import MAX_EDITABLE_PROMPT_PATHS, QaPropose
from ge_core.conversation_tools import PROMPT_TOOLS
from ge_core.github_app import GithubApp
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

PROMPT_SUFFIXES = (".md", ".txt")
PromptContextMode = Literal["read", "update", "snapshot"]


async def repository_benchmark(db: AsyncSession, row: TaskQaSession) -> UUID | None:
    """Only repository imports have GitHub prompt workspaces; collections use drafts."""
    if row.benchmark_id is None:
        return None
    repository = await db.get(RepoBenchmark, row.benchmark_id)
    return row.benchmark_id if repository is not None else None


async def discover_prompt_files(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    context: dict[str, Any],
    *,
    prepared: workspace.RepoRead | None = None,
    admitted: bool = False,
) -> PromptDiscovery:
    """Keep executable prompt files paired with their exact configured source."""
    benchmark_id = await repository_benchmark(db, row)
    items: list[dict[str, Any]] = []
    budget = ManifestReadBudget(remaining=prompt_listing_limits.MAX_MANIFEST_READ_BYTES)
    if benchmark_id:
        if github is None:
            raise HTTPException(503, "GitHub repositories are not configured")
        listing, source = await workspace.discover_prompts(
            db,
            storage,
            principal,
            benchmark_id,
            github,
            prepared=prepared,
            admitted=admitted,
            budget=budget,
        )
        for skill in listing.skills:
            for file in skill.files:
                if file.path.endswith(PROMPT_SUFFIXES) and not file.changed_upstream:
                    items.append(
                        {"path": file.path, "kind": "skill", "commit": listing.commit}
                    )
        for task in listing.tasks:
            for path in task.instruction_paths:
                items.append(
                    {
                        "path": path,
                        "task_id": str(task.task_id),
                        "relative_path": path.removeprefix(task.folder + "/"),
                        "kind": "instruction",
                        "commit": listing.commit,
                    }
                )
        return PromptDiscovery(items, source, budget)
    else:
        tasks = [(UUID(value), value) for value in context.get("task_ids", [])]
    manifests = await read_visible_task_manifests(
        db, storage, principal, [task_id for task_id, _ in tasks], budget=budget
    )
    for task_id, folder in tasks:
        entries = manifests[task_id]
        for path in await workspace.instruction_paths(storage, entries, budget=budget):
            items.append(
                {
                    "path": f"{folder}/{path}",
                    "task_id": str(task_id),
                    "relative_path": path,
                    "kind": "instruction",
                }
            )
    return PromptDiscovery(items, budget=budget)


async def editable_prompts(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    context: dict[str, Any],
) -> list[dict[str, Any]]:
    """Expose executable instruction and skill prose, excluding templates and code."""
    return (
        await discover_prompt_files(db, storage, principal, github, row, context)
    ).files


async def prepare_prompt_sources(
    db: AsyncSession, principal: Principal, row: TaskQaSession
) -> workspace.RepoReadInput | None:
    """Capture authorized repository inputs before the route commits its reads."""
    benchmark_id = await repository_benchmark(db, row)
    if benchmark_id is None:
        return None
    return await workspace.prepare_repo_read(db, principal, benchmark_id)


async def fetch_prompt_sources(
    prepared: workspace.RepoReadInput | None,
    github: GithubApp | None,
    *,
    admitted: bool = False,
) -> workspace.RepoRead | None:
    """Fetch remote prompt sources without a database session or transaction."""
    if prepared is None:
        return None
    if github is None:
        raise HTTPException(503, "GitHub repositories are not configured")
    return await workspace.fetch_repo_read(prepared, github, admitted=admitted)


def _require_prompt_paths(paths: list[str], eligible: set[str]) -> None:
    """Reject selected files outside the current executable prompt listing."""
    if not set(paths).issubset(eligible):
        raise HTTPException(
            422, "One or more selected files are not executable prompt text"
        )


async def prompt_context_files(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    context: dict[str, Any],
    *,
    mode: PromptContextMode,
    prepared: workspace.RepoRead | None = None,
) -> PromptDiscovery:
    """Discover eligible files and their import before conversation or view locks."""
    repository = (
        await db.get(RepoBenchmark, row.benchmark_id)
        if row.benchmark_id is not None
        else None
    )
    if repository is None and not context.get("editable_paths"):
        return PromptDiscovery([])
    return await discover_prompt_files(
        db, storage, principal, github, row, context, prepared=prepared
    )


async def prepare_prompt_discovery(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    context: dict[str, Any],
    *,
    mode: PromptContextMode,
) -> PromptDiscovery:
    """End read and discovery transactions around remote IO before route mutations."""
    source = await prepare_prompt_sources(db, principal, row)
    await db.commit()
    prepared = await fetch_prompt_sources(source, github)
    async with db.begin_nested():
        discovery = await prompt_context_files(
            db, storage, principal, github, row, context, mode=mode, prepared=prepared
        )
    await db.commit()
    return discovery


async def prompt_context(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    context: dict[str, Any],
    *,
    mode: PromptContextMode,
    discovery: PromptDiscovery | None = None,
) -> dict[str, Any]:
    """Apply shared Prompts choices and reject edits based on an older selection."""
    benchmark_id = await repository_benchmark(db, row)
    paths = context.get("editable_paths", [])
    if (
        benchmark_id is None
        and not paths
        and (discovery is None or discovery.source is None)
    ):
        return context
    if discovery is None:
        discovery = await discover_prompt_files(
            db, storage, principal, github, row, context
        )
    available = discovery.files
    eligible = {item["path"] for item in available}
    if benchmark_id is not None and mode != "read":
        await workspace.lock_source(db, benchmark_id)
        # The row lock blocks finish_import and make_current until admission commits.
        await workspace.lock_source_import(db, benchmark_id)
        await workspace.lock_view(db, principal, benchmark_id)
    if discovery.source is not None:
        current = (
            await workspace.read_prompt_source_identity(db, row.benchmark_id)
            if row.benchmark_id is not None
            else None
        )
        if current != discovery.source:
            detail = (
                "Repository import changed; reload before continuing"
                if current is None or current.import_id != discovery.source.import_id
                else "Repository picked prompts changed; reload before continuing"
            )
            raise HTTPException(409, detail)
    if benchmark_id is None:
        _require_prompt_paths(paths, eligible)
        return context
    view = await workspace.read_view(db, principal, benchmark_id)
    selected = [
        path
        for path in workspace.effective_prompt_paths(
            view,
            [item["path"] for item in available if item["kind"] == "skill"],
            [item["path"] for item in available if item["kind"] == "instruction"],
        )
        if path in eligible
    ]
    baseline = context.get("prompt_selection")
    if mode == "update" and (baseline is None or paths != baseline):
        if baseline is not None and set(baseline) != set(selected):
            raise HTTPException(
                409, "Prompt selection changed in Prompts; reload before editing"
            )
        _require_prompt_paths(paths, eligible)
        _require_prompt_capacity(paths)
        await workspace.save_view(
            db,
            principal,
            benchmark_id,
            PromptViewWrite(
                open_paths=[path for path in view.open_paths if path not in eligible]
                + paths,
                selected_task_ids=view.selected_task_ids,
            ),
        )
        selected = list(paths)
    _require_prompt_capacity(selected)
    return {**context, "editable_paths": selected, "prompt_selection": selected}


def _require_prompt_capacity(paths: list[str]) -> None:
    """Refuse oversized QA scope while preserving the caller's full Prompts view."""
    if len(paths) > MAX_EDITABLE_PROMPT_PATHS:
        raise HTTPException(
            409,
            f"Task QA supports at most {MAX_EDITABLE_PROMPT_PATHS} prompt files; "
            "narrow the selection in Prompts and retry",
        )


async def prompt_bytes(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    item: dict[str, Any],
) -> bytes:
    """Read current workspace bytes for prompt tools and comparisons."""
    benchmark_id = await repository_benchmark(db, row)
    if benchmark_id:
        if github is None:
            raise HTTPException(503, "GitHub repositories are not configured")
        chunks = await workspace.read_prompt_file(
            db,
            storage,
            principal,
            github,
            benchmark_id,
            item["path"],
        )
        return await _prompt_content(chunks)
    task_id = UUID(item["task_id"])
    draft = await create_or_resume_draft(db, storage, principal, task_id)
    value = await read_draft_file(
        db, storage, principal, draft.draft_id, item["relative_path"]
    )
    return value.content.encode()


async def _prompt_content(chunks: AsyncIterator[bytes]) -> bytes:
    """Accumulate one prompt within the existing per-file byte limit."""
    data = bytearray()
    async for chunk in chunks:
        if len(data) + len(chunk) > MAX_FILE_BYTES:
            raise HTTPException(413, "Prompt exceeds 2 MiB")
        data.extend(chunk)
    return bytes(data)


async def _prepared_prompt_bytes(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    item: dict[str, Any],
    inputs: PromptInputs,
    repo: workspace.RepoPrompts | None,
    *,
    budget: ManifestReadBudget | None = None,
) -> bytes:
    """Read current edits under caller locks using verified detached bases."""
    benchmark_id = await repository_benchmark(db, row)
    if benchmark_id is None:
        if budget is None:
            return await prompt_bytes(db, storage, principal, github, row, item)
        draft = await create_or_resume_draft(
            db, storage, principal, UUID(item["task_id"]), budget=budget
        )
        current = await read_draft_file(
            db, storage, principal, draft.draft_id, item["relative_path"], budget=budget
        )
        return current.content.encode()
    assert github is not None and repo is not None
    chunks = await workspace.read_prompt_file(
        db,
        storage,
        principal,
        github,
        benchmark_id,
        item["path"],
        prepared=repo,
        committed_blobs=inputs.committed_blobs,
        budget=budget,
    )
    return await _prompt_content(chunks)


async def prompt_tool(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    turn: TaskQaTurn,
    name: str,
    args: dict[str, Any],
    inputs: PromptInputs,
) -> Any:
    """Reading is scoped; a candidate remains separate until a user approves it."""
    if name not in PROMPT_TOOLS:
        raise HTTPException(422, "Unknown prompt tool")
    benchmark_id = await repository_benchmark(db, row)
    await authorize_context(db, principal, row.benchmark_id, turn.context)
    repo = None
    if benchmark_id is not None:
        await workspace.lock_source(db, benchmark_id)
        await workspace.lock_source_import(db, benchmark_id)
        base = await workspace.load_base(db, principal, benchmark_id, refresh=True)
        if inputs.prepared is None:
            raise HTTPException(409, "Repository source changed; retry the prompt tool")
        assert github is not None
        repo = await workspace.open_repo(db, base, github, prepared=inputs.prepared)
    if (
        benchmark_id is not None
        and await workspace.read_prompt_source_identity(db, benchmark_id)
        != inputs.discovery.source
    ):
        raise HTTPException(
            409, "Repository prompt source changed; retry the prompt tool"
        )
    available = inputs.discovery.files
    allowed = {
        item["path"]: item
        for item in available
        if item["path"] in turn.context.get("editable_paths", [])
    }
    if name == "prompts":
        return list(allowed.values())
    if name == "read_prompt":
        item = allowed.get(args["path"])
        if item is None:
            raise HTTPException(422, "This prompt was not selected for editing")
        data = await _prepared_prompt_bytes(
            db, storage, principal, github, row, item, inputs, repo
        )
        retained = await storage.put_bytes(
            data, content_type="text/plain; charset=utf-8"
        )
        source = {
            **item,
            "namespace": "prompt_snapshot",
            "digest": retained.digest,
            "size_bytes": retained.size_bytes,
            "state": "prompt snapshot",
            "benchmark_id": str(benchmark_id) if benchmark_id else None,
        }
        source_id = digest(json.dumps(source, sort_keys=True).encode()).removeprefix(
            "sha256:"
        )
        source.update(
            source_id=source_id,
            url=f"/task-qa/{row.session_id}/turns/{turn.turn_id}/sources/{source_id}",
        )
        source = record_evidence(turn, source)
        return {
            **item,
            "content": data.decode(),
            "digest": digest(data),
            "source": source,
        }
    request = QaPropose.model_validate(args)
    existing = await db.scalar(
        sa.select(TaskQaProposal).where(
            TaskQaProposal.turn_id == turn.turn_id,
            TaskQaProposal.request_id == request.request_id,
        )
    )
    if existing is not None:
        requested = [change.model_dump() for change in request.changes]
        previous = [
            {
                key: value
                for key, value in change.items()
                if key in ("path", "base_digest", "content")
            }
            for change in existing.changes
        ]
        if requested != previous or request.rationale != existing.rationale:
            raise HTTPException(
                409, "Proposal request ID already names different changes"
            )
        return {"proposal_id": str(existing.proposal_id), "status": existing.status}
    if len({change.path for change in request.changes}) != len(request.changes):
        raise HTTPException(422, "Each proposed path must be unique")
    changes = []
    for change in request.changes:
        item = allowed.get(change.path)
        if item is None:
            raise HTTPException(422, "This prompt was not selected for editing")
        before = await _prepared_prompt_bytes(
            db, storage, principal, github, row, item, inputs, repo
        )
        if digest(before) != change.base_digest:
            raise HTTPException(409, "Prompt changed; read it again before proposing")
        after = change.content.encode()
        if before == after:
            raise HTTPException(422, "A proposal must change the selected prompt")
        if len(after) > MAX_FILE_BYTES:
            raise HTTPException(413, "Prompt exceeds 2 MiB")
        changes.append(
            {
                **change.model_dump(),
                "target": item,
                "before": before.decode(),
                "digest": digest(after),
                "diff": "".join(
                    unified_diff(
                        before.decode().splitlines(keepends=True),
                        change.content.splitlines(keepends=True),
                        fromfile=change.path,
                        tofile=change.path,
                    )
                ),
            }
        )
    proposal = TaskQaProposal(
        session_id=row.session_id,
        turn_id=turn.turn_id,
        request_id=request.request_id,
        rationale=request.rationale,
        changes=changes,
    )
    db.add(proposal)
    await db.flush()
    await append_event(
        db,
        row,
        "proposal",
        {"proposal_id": str(proposal.proposal_id)},
        turn_id=turn.turn_id,
    )
    return {
        "proposal_id": str(proposal.proposal_id),
        "status": "proposed",
        "instruction": "The user must review and approve this candidate in the panel.",
    }


async def approve_proposal(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    proposal: TaskQaProposal,
    inputs: ApprovalInputs,
) -> None:
    """Compare every base before applying all changes in the same transaction."""
    benchmark_id = await repository_benchmark(db, row)
    if proposal.status == "approved":
        return
    if proposal.status != "proposed":
        raise HTTPException(409, "This proposal is no longer awaiting approval")
    repo = None
    if benchmark_id is not None:
        await workspace.lock_source(db, benchmark_id)
        await workspace.lock_source_import(db, benchmark_id)
        base = await workspace.load_base(
            db, principal, benchmark_id, writable=True, refresh=True
        )
        if inputs.prepared is None:
            raise HTTPException(
                409, "Repository source changed; reload before approval"
            )
        workspace.revalidate_repo_read(base, inputs.prepared)
        if github is None:
            raise HTTPException(503, "GitHub repositories are not configured")
        repo = await workspace.open_repo(db, base, github, prepared=inputs.prepared)
        await workspace.synchronize_workspace(db, storage, principal, base, create=True)
    context = await prompt_context(
        db,
        storage,
        principal,
        github,
        row,
        row.context,
        mode="snapshot",
        discovery=inputs.discovery,
    )
    available = {item["path"]: item for item in inputs.discovery.files}
    for change in proposal.changes:
        item = available.get(change["path"])
        if item != change["target"] or change["path"] not in context.get(
            "editable_paths", []
        ):
            raise HTTPException(409, "Prompt selection or imported revision changed")
        current = await _prepared_prompt_bytes(
            db,
            storage,
            principal,
            github,
            row,
            item,
            inputs,
            repo,
        )
        if digest(current) != change["base_digest"]:
            raise HTTPException(
                409, "Prompt changed since this proposal; request a fresh candidate"
            )
        del current
    receipts = []
    for change in proposal.changes:
        item = change["target"]
        if benchmark_id:
            if github is None:
                raise HTTPException(503, "GitHub repositories are not configured")
            saved = await workspace.save_prompt_file(
                db,
                storage,
                principal,
                github,
                benchmark_id,
                change["path"],
                change["content"].encode(),
                prepared=repo,
            )
            receipts.append(saved.model_dump(mode="json"))
        else:
            draft = await create_or_resume_draft(
                db, storage, principal, UUID(item["task_id"])
            )
            draft_file = await read_draft_file(
                db, storage, principal, draft.draft_id, item["relative_path"]
            )
            saved_draft = await write_draft_file(
                db,
                storage,
                principal,
                draft.draft_id,
                item["relative_path"],
                change["content"],
                expected_revision=draft_file.revision_id,
            )
            receipts.append(
                {
                    "path": change["path"],
                    "draft_id": str(saved_draft.draft_id),
                    "revision_id": str(saved_draft.current_revision_id),
                }
            )
    proposal.status, proposal.approved_by, proposal.approved_at = (
        "approved",
        principal.user_id,
        datetime.now(UTC),
    )
    proposal.result = {"applied": receipts}
    await append_event(
        db,
        row,
        "approved",
        {"proposal_id": str(proposal.proposal_id)},
        turn_id=proposal.turn_id,
    )


async def comparison_diffs(
    db: AsyncSession,
    storage: ObjectStorage,
    drafts: dict[str, Any],
    *,
    budget: ManifestReadBudget | None = None,
) -> list[dict[str, str]]:
    """Expose every prompt delta in the frozen task arms, including prior edits."""
    budget = budget or ManifestReadBudget(
        remaining=prompt_listing_limits.MAX_MANIFEST_READ_BYTES
    )
    diffs = []
    for task_id, reference in drafts.items():
        task = await db.get_one(Task, UUID(task_id))
        revision = await db.get_one(
            DraftRevision, UUID(reference["expected_revision_id"])
        )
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
    task = await db.get_one(Task, task_id)
    assert task.archive_digest is not None
    entries = (await budget.read(storage, [task.archive_digest]))[task.archive_digest]
    declared = await workspace.instruction_paths(storage, entries, budget=budget)
    revision, changed = await workspace.task_draft_changes(
        db, storage, task_id, draft_id, base_entries=entries, budget=budget
    )
    if set(changed) - set(declared):
        raise HTTPException(
            409, "This draft also changes code or grading; use a prompt-only draft"
        )
    return revision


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
    budget = inputs.discovery.budget or ManifestReadBudget(
        remaining=prompt_listing_limits.MAX_MANIFEST_READ_BYTES
    )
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
        repo = await workspace.open_repo(db, base, github, prepared=inputs.prepared)
        if (
            await workspace.read_prompt_source_identity(db, benchmark_id)
            != inputs.discovery.source
        ):
            raise HTTPException(
                409, "Repository prompt source changed; reload before comparison"
            )
        # The validated bind may have applied GitHub's canonical repository metadata.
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
            budget=budget,
        )
        if digest(current) != change["digest"]:
            raise HTTPException(409, "Approved prompt changed; prepare a new proposal")
    if benchmark_id is None:
        drafts = {}
        for task_id in context.get("task_ids", []):
            draft = await create_or_resume_draft(
                db, storage, principal, UUID(task_id), budget=budget
            )
            revision = await _prompt_draft_revision(
                db, storage, UUID(task_id), draft.draft_id, budget=budget
            )
            drafts[task_id] = {
                "draft_id": str(draft.draft_id),
                "expected_revision_id": str(revision),
            }
        proposal.experiment = {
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
        return proposal.experiment
    if github is None:
        raise HTTPException(503, "GitHub repositories are not configured")
    listing = await workspace.list_prompts(
        db, storage, principal, benchmark_id, github, prepared=prepared, budget=budget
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
    overlays = await workspace.build_overlays(
        db,
        storage,
        principal,
        github,
        benchmark_id,
        key_prefix=key_prefix,
        prepared=prepared,
    )
    diffs = await comparison_diffs(db, storage, drafts, budget=budget)
    base = await workspace.load_base(db, principal, benchmark_id)
    assert repo is not None
    entries = {entry.path: entry for entry in repo.tree}
    for skill in listing.skills:
        for file in skill.files:
            if not file.edited:
                continue
            previous = b""
            async for chunk in github.blob(
                repo.token, base.source.full_name, entries[file.path].sha
            ):
                previous += chunk
                if len(previous) > MAX_FILE_BYTES:
                    raise HTTPException(413, "Prompt exceeds 2 MiB")
            chunks = await workspace.read_prompt_file(
                db, storage, principal, github, benchmark_id, file.path, prepared=repo
            )
            current = await _prompt_content(chunks)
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


async def validate_experiment(
    db: AsyncSession,
    principal: Principal,
    proposal_id: UUID,
    body: Any,
    *,
    rerun: bool = False,
) -> TaskQaProposal:
    """A QA comparison changes only frozen prompt arms, with all other settings
    equal."""
    from ge_api.services.task_qa import session_for

    proposal = await db.get(TaskQaProposal, proposal_id)
    if proposal is None:
        raise HTTPException(404, "Proposal not found")
    refinement = None
    if proposal.status == "evaluation_ready":
        from ge_api.services.skill_refinement import authorized_refinement

        refinement = await authorized_refinement(
            db,
            principal,
            UUID(proposal.result["refinement_id"]),
            lock=True,
            activation_lock=True,
        )
    proposal = await db.get(
        TaskQaProposal, proposal_id, with_for_update=True, populate_existing=True
    )
    if proposal is None:
        raise HTTPException(404, "Proposal not found")
    row = await session_for(db, principal, proposal.session_id)
    if (
        not principal.is_admin
        or proposal.status not in {"approved", "evaluation_ready"}
        or not proposal.experiment
    ):
        raise HTTPException(409, "Prepare the approved proposal's experiment first")
    spec = proposal.experiment
    benchmark_id = row.benchmark_id
    if proposal.status == "evaluation_ready":
        if (
            refinement is None
            or str(refinement.refinement_id) != proposal.result["refinement_id"]
            or refinement.proposal_id != proposal_id
            or refinement.status != "proposed"
        ):
            raise HTTPException(
                409, "This candidate is no longer available for evaluation"
            )
        from ge_api.services.skill_refinement import require_refinement_baseline

        await require_refinement_baseline(db, principal, refinement)
        benchmark_id = UUID(spec["benchmark_id"])
    if (
        (benchmark_id is not None and body.custom_benchmark_id != benchmark_id)
        or body.custom_benchmark_id is None
        or len(body.runs) != 2
    ):
        raise HTTPException(
            422, "A Task QA experiment has two arms in its private benchmark"
        )
    if body.selection.mode != "subset" or not set(
        map(str, body.selection.task_ids)
    ).issubset(set(spec["task_ids"])):
        raise HTTPException(422, "Choose tasks from the frozen experiment")
    before, after = [run.model_dump(mode="json") for run in body.runs]
    if not set(map(str, body.selection.task_ids)).intersection(
        spec["affected_task_ids"]
    ):
        raise HTTPException(422, "Select at least one task changed by this proposal")
    expected_drafts = {
        key: value
        for key, value in spec["task_drafts"].items()
        if key in set(map(str, body.selection.task_ids))
    }
    for arm, overlay, drafts in (
        (before, spec["committed_overlay_id"], {}),
        (after, spec["edited_overlay_id"], expected_drafts),
    ):
        if (
            arm.pop("use_active_skill", False)
            or arm.pop("skill_overlay_id") != overlay
            or arm.pop("task_drafts") != drafts
        ):
            raise HTTPException(
                409, "The comparison no longer matches the frozen prompt revisions"
            )
    if before != after:
        raise HTTPException(
            422,
            "Keep model, judge, effort, sampling and lane fixed between prompt arms",
        )
    approved = spec.get("approved_request")
    request = body.model_dump(mode="json")
    if rerun and approved:
        request["idempotency_key"] = approved["idempotency_key"]
    if approved and approved != request:
        raise HTTPException(
            409, "This proposal already has a different approved experiment"
        )
    proposal.experiment = {**spec, "approved_request": request}
    return proposal


async def record_experiment_result(
    db: AsyncSession, proposal: TaskQaProposal, result: Any
) -> None:
    """Retain evaluation history and bind new groups to their frozen proposal."""
    from ge_api.db.tables import RunGroup

    current = {
        "comparison_id": str(result.comparison_id),
        "benchmark_id": str(result.groups[0].custom_benchmark_id),
        "group_ids": [str(group.group_id) for group in result.groups],
    }
    previous = {key: proposal.result[key] for key in current if key in proposal.result}
    history = list(proposal.result.get("evaluation_history", []))
    if any(item.get("comparison_id") == current["comparison_id"] for item in history):
        return
    if (
        previous.get("comparison_id")
        and previous != current
        and previous not in history
    ):
        history.append(previous)
    proposal.result = {**proposal.result, **current, "evaluation_history": history}
    groups = await db.scalars(
        sa.select(RunGroup).where(
            RunGroup.group_id.in_([group.group_id for group in result.groups])
        )
    )
    for group in groups:
        group.launch_request = {
            **(group.launch_request or {}),
            "qa_proposal_id": str(proposal.proposal_id),
        }
