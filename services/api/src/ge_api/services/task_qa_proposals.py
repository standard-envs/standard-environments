"""Explicitly selected prompt text, isolated candidates and atomic approval."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Awaitable
from contextlib import aclosing
from datetime import UTC, datetime
from difflib import unified_diff
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import DraftRevision, RepoBenchmark
from ge_api.db.tables.skill_refinements import SkillRefinement
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession, TaskQaTurn
from ge_api.schemas import ComparisonOriginRequest
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.authoring import (
    MAX_FILE_BYTES,
    AuthoringFile,
    AuthoringNotFound,
    create_or_resume_draft,
    read_draft_revision_file,
    write_draft_file,
)
from ge_api.services.prompt_discovery import PROMPT_TOO_LARGE, BlobTooLarge
from ge_api.services.task_qa import (
    append_event,
    authorize_context,
    digest,
    record_evidence,
)
from ge_api.services.task_qa_prompt_discovery import (
    discover_prompt_files,
    repository_benchmark,
)
from ge_api.services.task_qa_prompt_discovery import (
    fetch_prompt_sources as fetch_prompt_sources,
)
from ge_api.services.task_qa_prompt_discovery import (
    prepare_prompt_sources as prepare_prompt_sources,
)
from ge_api.services.task_qa_prompt_types import (
    ApprovalInputs,
    PromptCall,
    PromptDiscovery,
    PromptInputs,
)
from ge_core.github_app import GithubApp
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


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
) -> PromptDiscovery:
    """End read and discovery transactions around remote IO before route mutations."""
    source = await prepare_prompt_sources(db, principal, row)
    await db.commit()
    prepared = await fetch_prompt_sources(source, github)
    async with db.begin_nested():
        discovery = await prompt_context_files(
            db, storage, principal, github, row, context, prepared=prepared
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
    lock: bool,
    discovery: PromptDiscovery | None = None,
) -> dict[str, Any]:
    """Editable files for the next turn: the Prompts ticks, or a collection's picks."""
    benchmark_id = await repository_benchmark(db, row)
    context = {
        key: value for key, value in context.items() if key != "prompt_selection"
    }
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
    eligible = {item["path"] for item in discovery.files}
    if benchmark_id is not None and lock:
        await workspace.lock_source(db, benchmark_id)
        # The row lock blocks finish_import and make_current until admission commits.
        await workspace.lock_source_import(db, benchmark_id)
        # An untick in Prompts waits until a write that read these ticks commits.
        await workspace.lock_view(db, principal, benchmark_id)
    await _validate_prompt_source(db, row, discovery)
    if benchmark_id is None:
        _require_prompt_paths(paths, eligible)
        return context
    view = await workspace.read_view(db, principal, benchmark_id)
    ticked = workspace.effective_prompt_paths(
        view,
        discovery.tick_skills,
        discovery.tick_instructions,
        skill_roots=discovery.skill_roots,
    )
    reasons = {item["path"]: item["reason"] for item in discovery.unavailable}
    return {
        **context,
        "editable_paths": [path for path in ticked if path in eligible],
        "unavailable_prompts": [
            {"path": path, "reason": reasons.get(path, NOT_PROMPT)}
            for path in ticked
            if path not in eligible
        ],
    }


#: Why a ticked template or other listed non-prompt file stays read-only here.
NOT_PROMPT = "Not an executable prompt; Task QA edits skills and task instructions"


def apply_refusal(path: str, context: dict[str, Any]) -> str:
    """Why Apply cannot write *path*: unavailable for a reason, or not ticked."""
    for item in context.get("unavailable_prompts", []):
        if item["path"] == path:
            return f"{path} cannot be edited in Task QA: {item['reason']}"
    return f"{path} is not ticked in Prompts; tick it to apply"


def with_prompt_paths(
    context: dict[str, Any], projected: dict[str, Any]
) -> dict[str, Any]:
    """Carry a projection's prompt files onto a context, dropping the old baseline."""
    kept = {key: value for key, value in context.items() if key != "prompt_selection"}
    return kept | {
        key: projected[key]
        for key in ("editable_paths", "unavailable_prompts")
        if key in projected
    }


async def _validate_prompt_source(
    db: AsyncSession, row: TaskQaSession, discovery: PromptDiscovery
) -> None:
    """Reject discovery whose locked import or normalized picked roots changed."""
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


async def _collection_prompt_file(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    item: dict[str, Any],
) -> tuple[UUID, AuthoringFile]:
    """Read one authorized revision; a missing declared instruction is empty."""
    draft = await create_or_resume_draft(db, storage, principal, UUID(item["task_id"]))
    revision = await db.get_one(DraftRevision, draft.current_revision_id)
    try:
        value = await read_draft_revision_file(storage, revision, item["relative_path"])
    except AuthoringNotFound:
        value = AuthoringFile(
            revision_id=revision.revision_id, path=item["relative_path"], content=""
        )
    return draft.draft_id, value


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
        return await _workspace_prompt(
            workspace.read_prompt_file(
                db,
                storage,
                principal,
                github,
                benchmark_id,
                item["path"],
            )
        )
    _, value = await _collection_prompt_file(db, storage, principal, item)
    return value.content.encode()


async def _workspace_prompt(read: Awaitable[AsyncGenerator[bytes]]) -> bytes:
    """One workspace prompt read; GitHub bytes past the file cap are a 413."""
    try:
        chunks = await read
    except BlobTooLarge as exc:
        raise HTTPException(413, PROMPT_TOO_LARGE) from exc
    return await _prompt_content(chunks)


async def _prompt_content(chunks: AsyncGenerator[bytes]) -> bytes:
    """Accumulate one prompt within the existing per-file byte limit."""
    data = bytearray()
    async with aclosing(chunks) as source:
        async for chunk in source:
            if len(data) + len(chunk) > MAX_FILE_BYTES:
                raise HTTPException(413, PROMPT_TOO_LARGE)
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
) -> bytes:
    """Read current edits under caller locks using verified detached bases."""
    benchmark_id = await repository_benchmark(db, row)
    if benchmark_id is None:
        return await prompt_bytes(db, storage, principal, github, row, item)
    assert github is not None and repo is not None
    return await _workspace_prompt(
        workspace.read_prompt_file(
            db,
            storage,
            principal,
            github,
            benchmark_id,
            item["path"],
            prepared=repo,
            committed_blobs=inputs.committed_blobs,
        )
    )


async def prompt_tool(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    turn: TaskQaTurn,
    call: PromptCall,
    inputs: PromptInputs,
) -> Any:
    """Reading is scoped; a candidate remains separate until a user approves it."""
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
        repo = await workspace.open_repo(
            db, base, github, principal, prepared=inputs.prepared
        )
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
    if call.name == "prompts":
        return list(allowed.values())
    if call.path is not None:
        item = allowed.get(call.path)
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
    request = call.proposal
    assert request is not None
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
            raise HTTPException(413, PROMPT_TOO_LARGE)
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
    # Source/import and view locks cover byte checks and atomic writes.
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
        if github is None:
            workspace.revalidate_repo_read(base, inputs.prepared)
            raise HTTPException(503, "GitHub repositories are not configured")
        repo = await workspace.open_repo(
            db, base, github, principal, prepared=inputs.prepared
        )
        await workspace.synchronize_workspace(db, storage, principal, base, create=True)
    context = await prompt_context(
        db,
        storage,
        principal,
        github,
        row,
        row.context,
        lock=True,
        discovery=inputs.discovery,
    )
    available = {item["path"]: item for item in inputs.discovery.files}
    for change in proposal.changes:
        if change["path"] not in context.get("editable_paths", []):
            raise HTTPException(409, apply_refusal(change["path"], context))
        item = available.get(change["path"])
        if item != change["target"]:
            raise HTTPException(
                409, "Prompt changed since this proposal; request a fresh candidate"
            )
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
            draft_id, draft_file = await _collection_prompt_file(
                db, storage, principal, item
            )
            saved_draft = await write_draft_file(
                db,
                storage,
                principal,
                draft_id,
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
    from ge_api.services.task_qa import session_for, session_switch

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
    await session_switch(db, row.plugin, principal)
    if (
        proposal.status not in {"approved", "evaluation_ready"}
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
    # The origin comes from the proposal; requests approved earlier never held one.
    request = body.model_dump(mode="json", exclude={"origin"})
    compared = request
    if rerun and approved:
        # Review finding (import at module top) shown invalid: this function imports
        # its services locally, task_qa and skill_refinement included.
        from ge_api.services.run_group_reruns import RERUN_KEYS

        request["idempotency_key"] = approved["idempotency_key"]
        # Run again swaps a key that no longer runs for the launcher's pick (PR 2846),
        # so the match uses the approved keys and the stored request keeps the new ones.
        # Review findings shown invalid: the router's request from `_keys_now` is the
        # one rerun caller, so a stricter key check only refuses an older group's rerun;
        # `approved_request` holds two arms, written after the 422 check since #913.
        compared = {
            **request,
            "runs": [
                {**run, **{field: arm.get(field) for field in RERUN_KEYS}}
                for run, arm in zip(request["runs"], approved["runs"], strict=True)
            ],
        }
    if approved and approved != compared:
        raise HTTPException(
            409, "This proposal already has a different approved experiment"
        )
    proposal.experiment = {**spec, "approved_request": request}
    return proposal


async def experiment_origin(
    db: AsyncSession, proposal: TaskQaProposal
) -> ComparisonOriginRequest | None:
    """The issue a refinement's evaluation tests; other experiments name none."""
    refinement_id = (proposal.result or {}).get("refinement_id")
    if refinement_id is None:
        return None
    issue_id = await db.scalar(
        sa.select(SkillRefinement.issue_id).where(
            SkillRefinement.refinement_id == UUID(refinement_id)
        )
    )
    return ComparisonOriginRequest(issue_id=issue_id) if issue_id else None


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
