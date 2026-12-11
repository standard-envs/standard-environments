"""Coordinate refinement through shared analysis, overlay and proposal services.
The core packet schema and plugin runtime remain independent of this orchestration."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from difflib import unified_diff
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.async_tasks import gather_without_cancelling
from ge_api.db.tables import Analysis, CustomBenchmark, RepoBenchmark, SkillOverlay
from ge_api.db.tables.skill_refinements import SkillActivation, SkillRefinement
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession, TaskQaTurn
from ge_api.refinement_schemas import RefinementCreate, RefinementDecision
from ge_api.services import skill_overlays
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.skill_overlays import SkillOverlayNotFound, load_skill_overlay
from ge_api.services.skill_refinement_discussion import discussion_answer_contexts
from ge_api.services.skill_refinement_discussion import (
    discussion_snapshot as discussion_snapshot,
)
from ge_api.services.skill_refinement_drafts import apply_prompt_draft
from ge_api.services.skill_refinement_drafts import prompt_snapshot as snapshot
from ge_api.services.skill_refinement_targets import (
    editable_overlay_path,
    prompt_default_paths,
    prompt_sources,
    prompt_workspace_baseline,
)
from ge_api.services.task_qa import (
    ACTIVE_TURNS,
    append_event,
    authorize_context,
    task_sources,
    validate_execution_capacity,
)
from ge_api.services.task_tree import (
    TaskTreeError,
    TaskTreeUnavailable,
    read_manifest,
    read_manifest_file,
)
from ge_api.services.upload_secrets import check_written_files
from ge_api.workspace_errors import WORKSPACE_FAILURES, workspace_error
from ge_cli_core.scrubber import scrub
from ge_core.bundle import skill_reference_parts
from ge_core.github_app import GithubApp
from ge_core.harbor.verifier_details import is_grader_path
from ge_core.layer_manifest import LayerEntry, encode_layer_manifest
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import (
    PluginManifestError,
    load_plugins,
    plugin,
    plugins_root,
    publish_skill,
)
from ge_core.skill_refinement import (
    Candidate,
    Packet,
    SkillFile,
    Source,
    activation_chain,
    content_digest,
    validate_candidate,
)

PLUGIN = "skill-refinement"
MAX_PACKET_BYTES = 16 * 1024 * 1024
#: What a citation shows, and how far its scrub reads: past the cut, so a key block
#: the cut would split is still masked. Review (#1320), shown invalid: a block closing
#: past the window would hold 48 KiB of key, and of 42 blocks in 16,562 production run
#: files none did; the longest closed one was 225 bytes.
_EXCERPT_BYTES = 16_000
_EXCERPT_WINDOW_BYTES = 64 * 1024
EVIDENCE_LIMIT_ERROR = "Refinement packet exceeds 16 MiB; select fewer files or runs"


#: Revisions a run's report can no longer change.
CLOSED_STATUSES = ("rejected", "invalid", "no_candidate")
#: Revisions with nothing left to collect from their run.
SETTLED_STATUSES = (*CLOSED_STATUSES, "failed", "cancelled")


async def live_refinement_benchmark(
    db: AsyncSession,
    benchmark_id: UUID | None,
    *,
    lock: bool = False,
    allow_archived: bool = False,
) -> CustomBenchmark | None:
    """Fence new refinement work against archived or deleting sources."""
    if benchmark_id is None:
        return None
    query = sa.select(CustomBenchmark).where(
        CustomBenchmark.benchmark_id == benchmark_id
    )
    if lock:
        query = query.with_for_update(read=True)
    benchmark = await db.scalar(query.execution_options(populate_existing=True))
    if benchmark is None:
        raise HTTPException(404, "Skill refinement not found")
    if benchmark.deletion_started_at is not None:
        raise HTTPException(
            409,
            "Source benchmark deletion has started; "
            "finish deletion and choose another source",
        )
    if benchmark.archived_at is not None and not allow_archived:
        raise HTTPException(409, "Source benchmark is archived; choose another source")
    return benchmark


async def owned_refinement(
    db: AsyncSession,
    principal: Principal,
    refinement_id: UUID | None,
    *,
    lock: bool = False,
    activation_lock: bool = False,
    allow_archived: bool = False,
) -> SkillRefinement:
    """Load an owned revision without reading any of its source evidence."""
    row = (
        await db.get(SkillRefinement, refinement_id, populate_existing=lock)
        if refinement_id
        else None
    )
    if row is None:
        raise HTTPException(404, "Skill refinement not found")
    conversation = await db.get(TaskQaSession, row.session_id)
    if conversation is None or conversation.owner_id != principal.user_id:
        raise HTTPException(404, "Skill refinement not found")
    if lock:
        await live_refinement_benchmark(
            db, conversation.benchmark_id, lock=True, allow_archived=allow_archived
        )
        if activation_lock:
            await db.execute(
                sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                {"scope": f"skill-activation:{principal.user_id}:{row.target['key']}"},
            )
        row = await db.get(
            SkillRefinement, refinement_id, with_for_update=True, populate_existing=True
        )
        if row is None:
            raise HTTPException(404, "Skill refinement not found")
    return row


async def authorized_refinement(
    db: AsyncSession,
    principal: Principal,
    refinement_id: UUID | None,
    *,
    lock: bool = False,
    activation_lock: bool = False,
    checked: set[str] | None = None,
) -> SkillRefinement:
    """Reauthorize the frozen sources only when refinement evidence is read; a list
    passes one *checked* so revisions sharing a context pay for one check."""
    row = await owned_refinement(
        db, principal, refinement_id, lock=lock, activation_lock=activation_lock
    )
    conversation = await db.get(TaskQaSession, row.session_id)
    assert conversation
    seen = set() if checked is None else checked
    for context in [
        row.context,
        *await discussion_answer_contexts(
            db, conversation, row.context.get("refinement_discussion", {})
        ),
    ]:
        key = json.dumps(context, sort_keys=True)
        if key not in seen:
            await authorize_context(db, principal, conversation.benchmark_id, context)
            seen.add(key)
    return row


async def refinement_page_ids(
    db: AsyncSession,
    principal: Principal,
    session_id: UUID,
    offset: int,
    limit: int,
    active_only: bool,
) -> list[UUID]:
    """Bound history reads and keep active revisions directly reachable."""
    query = sa.select(SkillRefinement.refinement_id).where(
        SkillRefinement.session_id == session_id
    )
    if active_only:
        query = query.where(
            SkillRefinement.refinement_id.in_(
                sa.select(SkillActivation.refinement_id).where(
                    SkillActivation.owner_id == principal.user_id
                )
            )
        )
    return list(
        await db.scalars(
            query.order_by(
                SkillRefinement.created_at.desc(), SkillRefinement.refinement_id.desc()
            )
            .offset(offset)
            .limit(limit)
        )
    )


async def overlay_from_entries(
    db: AsyncSession,
    storage: ObjectStorage,
    owner: str,
    entries: list[LayerEntry],
    label: str,
) -> SkillOverlay:
    """Retain a complete immutable skill tree, including unchanged executable assets."""
    unpacked_bytes = sum(e.size or 0 for e in entries)
    if len(entries) > skill_overlays.MAX_OVERLAY_ENTRIES:
        raise ValueError("Generated skill overlay exceeds the entry limit")
    if unpacked_bytes > skill_overlays.MAX_OVERLAY_UNPACKED_BYTES:
        raise ValueError("Generated skill overlay exceeds the unpacked byte limit")
    stored = await storage.put_bytes(
        encode_layer_manifest(sorted(entries, key=lambda e: e.path))
    )
    row = SkillOverlay(
        owner_only=True,
        owner_id=owner,
        manifest_digest=stored.digest,
        folders=sorted(e.path for e in entries if e.directory and "/" not in e.path),
        file_count=sum(not e.directory for e in entries),
        unpacked_bytes=unpacked_bytes,
        label=label[:200],
    )
    db.add(row)
    await db.flush()
    return row


async def target_options(
    db: AsyncSession,
    principal: Principal,
    *,
    benchmark_id: UUID | None = None,
    github: GithubApp | None = None,
) -> list[dict[str, Any]]:
    """Offer a benchmark's enabled Prompts skills, or registered plugins in My Tasks."""
    if benchmark_id is not None:
        benchmark = await live_refinement_benchmark(db, benchmark_id)
        if (
            benchmark is None
            or benchmark.visibility != "private"
            or await db.get(RepoBenchmark, benchmark_id) is None
        ):
            return []
        if github is None:
            raise HTTPException(
                503, "GitHub repositories are not configured on this deployment"
            )
        sources, skill_roots = await prompt_sources(db, principal, benchmark_id, github)
        return (
            [
                {
                    "key": "benchmark:" + str(benchmark_id),
                    "label": "Benchmark Prompts skills",
                    "prompt_workspace": True,
                    "paths": list(sources),
                    "source_paths": sources,
                    "default_paths": await prompt_default_paths(
                        db, principal, benchmark_id, sources, skill_roots=skill_roots
                    ),
                }
            ]
            if sources
            else []
        )
    root = plugins_root()
    try:
        installed = load_plugins(root) if root else ()
    except PluginManifestError:
        installed = ()
    return [
        {
            "key": "plugin:" + found.name,
            "plugin": found.name,
            "label": found.manifest.title,
            "paths": [f"{found.skill.name}/{path}" for path in found.skill.editable],
        }
        for found in installed
        if found.manifest.skill is not None and found.skill.editable
    ]


async def require_refinement_baseline(
    db: AsyncSession, principal: Principal, row: SkillRefinement
) -> None:
    """Refuse paid admission against a changed pointer under the target lock."""
    activation = await db.get(
        SkillActivation, (principal.user_id, row.target["key"]), populate_existing=True
    )
    current = (
        str(activation.refinement_id)
        if activation and activation.refinement_id
        else None
    )
    if current != row.target.get("expected_active_id"):
        raise HTTPException(409, "Active skill changed; prepare a new refinement")


async def _existing_refinement(
    db: AsyncSession,
    principal: Principal,
    conversation: TaskQaSession,
    request: RefinementCreate,
) -> SkillRefinement | None:
    """Replay the original authorized request without rebuilding its frozen bundle."""
    prior = await db.scalar(
        sa.select(SkillRefinement).where(
            SkillRefinement.session_id == conversation.session_id,
            SkillRefinement.request_id == request.request_id,
        )
    )
    if prior:
        if RefinementCreate.model_validate(prior.target["request"]).model_dump(
            mode="json"
        ) != request.model_dump(mode="json"):
            raise HTTPException(409, "Request ID already identifies another refinement")
        return await authorized_refinement(db, principal, prior.refinement_id)
    return None


async def create_refinement(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    conversation: TaskQaSession,
    request: RefinementCreate,
    *,
    github: GithubApp | None = None,
    key_prefix: str = "ge-sk-",
) -> SkillRefinement:
    """Freeze one authorized baseline and source scope in an idempotent transaction.
    Shared schema, overlay storage and execution remain in their own services."""
    benchmark = await live_refinement_benchmark(
        db, conversation.benchmark_id, lock=True
    )
    prior = await _existing_refinement(db, principal, conversation, request)
    if prior:
        return prior
    if benchmark is not None and benchmark.visibility != "private":
        raise HTTPException(
            422, "Open Task QA in a private benchmark to refine its skills"
        )
    locked_conversation = await db.get(
        TaskQaSession,
        conversation.session_id,
        with_for_update=True,
        populate_existing=True,
    )
    if locked_conversation is None or locked_conversation.owner_id != principal.user_id:
        raise HTTPException(404, "Task QA conversation not found")
    conversation = locked_conversation
    # Another request may have committed this UUID while the conversation lock waited.
    prior = await _existing_refinement(db, principal, conversation, request)
    if prior:
        return prior
    if conversation.context_revision != request.expected_context_revision:
        raise HTTPException(
            409, "Evidence changed; refresh before preparing refinement"
        )
    if await db.scalar(
        sa.select(TaskQaTurn.turn_id)
        .where(
            TaskQaTurn.session_id == conversation.session_id,
            TaskQaTurn.status.in_(ACTIVE_TURNS),
        )
        .limit(1)
    ):
        raise HTTPException(
            409, "Wait for the active discussion before preparing a refinement"
        )
    await validate_execution_capacity(db, conversation.context, principal)
    context = await authorize_context(
        db, principal, conversation.benchmark_id, conversation.context
    )
    await validate_execution_capacity(db, context, principal)
    if (
        not context.get("job_ids")
        and not context.get("jobs_by_group")
        and not context.get("analysis_ids")
    ):
        raise HTTPException(
            422, "Attach a completed run or analysis for skill refinement"
        )
    source_analyses = list(
        await db.scalars(
            sa.select(Analysis).where(
                Analysis.analysis_id.in_(
                    [UUID(value) for value in context.get("analysis_ids", [])]
                )
            )
        )
    )
    if any(
        analysis.status != "ready" or not analysis.manifest_digest
        for analysis in source_analyses
    ):
        raise HTTPException(422, "Select completed analyses with retained reports")
    if any(analysis.target_kind == "refinement" for analysis in source_analyses):
        raise HTTPException(
            422, "Use the original execution evidence, not another refinement report"
        )
    prompt_baseline = None
    # target_options refuses missing GitHub for repository benchmarks; the baseline
    # helper refuses absent benchmark/eligible paths, so no Prompts row stores None.
    prompt_snapshot = None
    if conversation.benchmark_id is not None and not request.prompt_workspace:
        raise HTTPException(
            422,
            "Select this benchmark's enabled Prompts skills "
            "to prepare a new refinement",
        )
    if request.prompt_workspace:
        options = (
            await target_options(
                db,
                principal,
                benchmark_id=conversation.benchmark_id,
                github=github,
            )
            if conversation.benchmark_id
            else []
        )
        if conversation.benchmark_id is not None and github is not None:
            try:
                prompt_snapshot = (
                    await snapshot(
                        db, storage, principal, conversation.benchmark_id, github
                    )
                ).provenance
            except WORKSPACE_FAILURES as exc:
                raise workspace_error(exc) from exc
        prompt_baseline = await prompt_workspace_baseline(
            db,
            storage,
            principal,
            request,
            options[0]["paths"] if options else None,
            conversation.benchmark_id,
            github,
            key_prefix,
        )
    if prompt_baseline is not None:
        baseline = prompt_baseline
        entries = await read_manifest(storage, baseline.manifest_digest)
        allowed = {
            e.path for e in entries if not e.directory and editable_overlay_path(e.path)
        }
        target = {
            "key": "benchmark:" + str(conversation.benchmark_id),
            "benchmark_id": str(conversation.benchmark_id),
            "prompt_workspace": True,
            "prompt_baseline_digest": baseline.manifest_digest,
            "prompt_snapshot": prompt_snapshot,
        }
    elif request.plugin:
        root = plugins_root()
        if root is None:
            raise HTTPException(503, "Plugin packages are unavailable")
        try:
            found = plugin(request.plugin, root)
        except PluginManifestError as exc:
            raise HTTPException(422, str(exc)) from exc
        # An external plugin ships no skill, so it has no editable files either.
        allowed = (
            {f"{found.skill.name}/{path}" for path in found.skill.editable}
            if found.manifest.skill is not None
            else set()
        )
        if not allowed:
            raise HTTPException(
                422, "This plugin does not declare editable skill files"
            )
        reference = skill_reference_parts(await publish_skill(found, storage))
        assert reference
        baseline = await overlay_from_entries(
            db,
            storage,
            principal.user_id,
            list(await read_manifest(storage, reference[0])),
            f"{found.name} {found.version}",
        )
        target = {
            "key": "plugin:" + found.name,
            "plugin": found.name,
            "plugin_version": found.version,
            "skill_name": found.skill.name,
        }
    else:
        raise HTTPException(
            422, "Open Task QA in a private benchmark to refine its Prompts skills"
        )
    if not set(request.editable_paths).issubset(allowed):
        raise HTTPException(422, "A selected file is not an editable instruction")
    activation = await db.get(SkillActivation, (principal.user_id, target["key"]))
    if target.get("plugin") and activation and activation.refinement_id:
        active = await owned_refinement(db, principal, activation.refinement_id)
        if active.candidate_overlay_id and active.target.get(
            "plugin_version"
        ) == target.get("plugin_version"):
            baseline = await load_skill_overlay(
                db, principal, active.candidate_overlay_id
            )
    feedback = []
    if request.parent_id:
        parent = await authorized_refinement(db, principal, request.parent_id)
        if (
            parent.session_id != conversation.session_id
            or parent.target["key"] != target["key"]
        ):
            raise HTTPException(
                422, "Revision parent belongs to another target or conversation"
            )
        feedback = parent.feedback
    row = SkillRefinement(
        refinement_id=uuid4(),
        session_id=conversation.session_id,
        request_id=request.request_id,
        parent_id=request.parent_id,
        target={
            **target,
            "paths": request.editable_paths,
            "request": request.model_dump(mode="json"),
            "expected_active_id": str(activation.refinement_id)
            if activation and activation.refinement_id
            else None,
        },
        context={
            **context,
            "refinement_discussion": await discussion_snapshot(db, conversation),
        },
        objective=request.objective,
        base_overlay_id=baseline.overlay_id,
        feedback=feedback,
        issue_id=UUID(context["issue_id"]) if context.get("issue_id") else None,
    )
    try:
        baseline_entries = await read_manifest(storage, baseline.manifest_digest)
        files = await _editable_files(storage, row, baseline_entries)
        _packet_bytes(row, baseline, files, [])
    except (TaskTreeError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    db.add(row)
    await db.flush()
    return row


async def refinement_inputs(
    db: AsyncSession, reads: Any, principal: Principal, refinement_id: UUID | None
) -> list[LayerEntry]:
    """Collect artifacts, then reauthorize and freeze one input snapshot."""
    storage = reads.services.storage
    row = await authorized_refinement(db, principal, refinement_id)
    if row.inputs_digest:
        return list(await read_manifest(storage, row.inputs_digest))
    root = plugins_root()
    assert root
    await db.commit()
    entries, baseline, baseline_entries = await _collect_refinement_evidence(
        db, reads, principal, row, root
    )
    packet_digest, manifest_digest = await _store_refinement_packet(
        storage, row, baseline, baseline_entries, entries
    )
    row = await authorized_refinement(db, principal, refinement_id, lock=True)
    if row.inputs_digest:
        return list(await read_manifest(storage, row.inputs_digest))
    row.packet_digest = packet_digest
    row.inputs_digest = manifest_digest
    await db.commit()
    return entries


async def _collect_refinement_evidence(
    db: AsyncSession,
    reads: Any,
    principal: Principal,
    row: SkillRefinement,
    root: Path,
) -> tuple[list[LayerEntry], SkillOverlay, tuple[LayerEntry, ...]]:
    """Collect authorized executions, their identities and the complete baseline."""
    from ge_api.analysis_targets import AnalysisTarget
    from ge_api.plugin_inputs import record_inputs
    from ge_api.services.analyses import (
        AnalysisTargetSpec,
        iter_analysis_files,
        may_read_analysis_metrics,
    )

    storage = reads.services.storage
    context = row.context
    await validate_execution_capacity(db, context, principal)
    jobs = sorted(
        {UUID(j) for j in context.get("job_ids", [])}
        | {
            UUID(j)
            for group in context.get("jobs_by_group", {}).values()
            for j in group
        }
    )
    # Re-enter the shared recorder with JOBS, never REFINEMENT: dispatch cannot recurse.
    entries = await record_inputs(
        db,
        reads,
        principal,
        AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=tuple(jobs)),
        plugin(PLUGIN, root),
        selected_trials=set(context["trial_ids"])
        if context.get("trial_ids") is not None
        else None,
    )
    # Review (PR 1301), declined: the owner asked for grader logic here, and the packet
    # already gives this runner task-authored text (test-stdout, trajectories), so
    # graders add no new trust boundary. `solution/` stays out.
    entries.extend(await _task_grader_entries(db, storage, principal, context))
    baseline = await load_skill_overlay(db, principal, row.base_overlay_id)
    baseline_entries = await read_manifest(storage, baseline.manifest_digest)
    analyses = []
    for analysis_id in context.get("analysis_ids", []):
        analysis = await db.get(Analysis, UUID(analysis_id))
        assert analysis and analysis.manifest_digest
        async for found in iter_analysis_files(
            db,
            storage,
            analysis,
            narrative_only=not may_read_analysis_metrics(analysis, principal),
        ):
            entries.append(
                LayerEntry(
                    f"reports/{analysis_id}/{found.path}",
                    found.digest,
                    found.size_bytes,
                    mode=found.mode,
                )
            )
        analyses.append(analysis)
        executed = (
            await load_skill_overlay(db, principal, analysis.skill_overlay_id)
            if analysis.skill_overlay_id
            else None
        )
        if executed:
            if executed.owner_id != principal.user_id:
                raise SkillOverlayNotFound(
                    "Executed skill overlay is not owned by this user"
                )
            entries.extend(
                replace(e, path=f"executed-skills/{analysis_id}/{e.path}")
                for e in await read_manifest(storage, executed.manifest_digest)
            )
        metadata = json.dumps(
            {
                "analysis_id": str(analysis.analysis_id),
                "producer": analysis.producer,
                "model": analysis.model,
                "agent": analysis.agent,
                "executed_skill_overlay_id": str(analysis.skill_overlay_id)
                if analysis.skill_overlay_id
                else None,
                "executed_skill_manifest_digest": executed.manifest_digest
                if executed
                else None,
                "executed_skill_path": f"executed-skills/{analysis_id}/"
                if executed
                else None,
                "editable_baseline_overlay_id": str(baseline.overlay_id),
                "editable_baseline_manifest_digest": baseline.manifest_digest,
                "executed_matches_editable_baseline": (
                    executed.manifest_digest == baseline.manifest_digest
                    if executed
                    else None
                ),
                "historical_bundle": "retained override"
                if analysis.skill_overlay_id
                else "not retained; current baseline is not proof of executed bytes",
            },
            sort_keys=True,
        ).encode()
        receipt = await storage.put_bytes(metadata)
        entries.append(
            LayerEntry(
                f"execution-receipts/{analysis_id}.json",
                receipt.digest,
                len(metadata),
            )
        )
    if row.parent_id:
        parent = await authorized_refinement(db, principal, row.parent_id)
        if parent.candidate_overlay_id:
            prior = await candidate_document(db, storage, principal, parent)
            prior_bytes = prior.model_dump_json().encode()
            prior_blob = await storage.put_bytes(prior_bytes)
            entries.append(
                LayerEntry(
                    "previous-candidate.json", prior_blob.digest, len(prior_bytes)
                )
            )
    files = await _editable_files(storage, row, baseline_entries)
    sources = [
        _evidence_source(entry)
        for entry in entries
        if not entry.directory and entry.digest
    ]
    remaining = MAX_PACKET_BYTES - len(_packet_bytes(row, baseline, files, sources))
    for analysis in analyses:
        traces = await analysis_trace_entries(
            reads, analysis, max_source_bytes=remaining
        )
        entries.extend(traces)
        remaining -= sum(_source_bytes(entry) for entry in traces)
    return entries, baseline, baseline_entries


async def _task_grader_entries(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    context: dict[str, Any],
) -> list[LayerEntry]:
    """Stage what scored each selected execution, once per executed manifest, by CAS
    reference, with an index from each job to its task, revision and manifest."""
    entries: list[LayerEntry] = []
    folders: dict[str | None, str | None] = {}
    index: list[dict[str, Any]] = []
    # Review (PR 1301), declined: a selected task with no run also stages its graders.
    # None of the 28 stored contexts with runs selects one; its grader is selected too.
    sources = await task_sources(db, principal, context)
    manifests = list(dict.fromkeys(source["manifest_digest"] for source in sources))
    reads = await gather_without_cancelling(
        [_grader_files(storage, manifest) for manifest in manifests]
    )
    for manifest, found in zip(manifests, reads, strict=True):
        if isinstance(found, BaseException):
            raise found
        folders[manifest] = _grader_folder(manifest) if found is not None else None
        entries.extend(found or ())
    for source in sources:
        manifest = source["manifest_digest"]
        folder = folders[manifest]
        index.append(
            {
                "job_id": source["job_id"],
                "task_id": source["task_id"],
                "revision_id": source["revision_id"],
                "manifest_digest": manifest,
                "grader_files": folder,
                "unavailable": folder is None,
            }
        )
    body = json.dumps(index, sort_keys=True).encode()
    stored = await storage.put_bytes(body)
    entries.append(LayerEntry("task-graders/index.json", stored.digest, len(body)))
    return entries


def _grader_folder(manifest: str) -> str:
    """Where one executed manifest's grader files sit in the inputs folder."""
    return f"task-graders/{manifest.removeprefix('sha256:')}"


async def _grader_files(
    storage: ObjectStorage, manifest: str | None
) -> list[LayerEntry] | None:
    """*manifest*'s grader files under its folder, or None when it cannot be read."""
    if manifest is None:
        return None
    try:
        files = await read_manifest(storage, manifest)
    except TaskTreeError:
        return None
    folder = _grader_folder(manifest)
    return [
        replace(entry, path=f"{folder}/{entry.path}")
        for entry in files
        if not entry.directory and is_grader_path(entry.path)
    ]


async def _store_refinement_packet(
    storage: ObjectStorage,
    row: SkillRefinement,
    baseline: SkillOverlay,
    baseline_entries: tuple[LayerEntry, ...],
    entries: list[LayerEntry],
) -> tuple[str, str]:
    """Store the file inventory and input manifest without reading evidence bodies."""
    files = await _editable_files(storage, row, baseline_entries)
    sources = [
        _evidence_source(entry)
        for entry in entries
        if not entry.directory and entry.digest
    ]
    data = _packet_bytes(row, baseline, files, sources)
    stored = await storage.put_bytes(data)
    packet_digest = stored.digest
    entries.append(LayerEntry("packet.json", stored.digest, len(data)))
    entries.append(LayerEntry("baseline", directory=True))
    entries.extend(
        replace(entry, path=f"baseline/{entry.path}") for entry in baseline_entries
    )
    # Full source artifacts remain staged; a packet excerpt never replaces evidence.
    manifest = await storage.put_bytes(
        encode_layer_manifest(sorted(entries, key=lambda e: e.path))
    )
    return packet_digest, manifest.digest


def _evidence_source(entry: LayerEntry) -> Source:
    """Bind a discoverable file to its immutable bytes without an eager excerpt."""
    assert entry.digest
    if entry.path == "previous-candidate.json":
        kind = "previous_proposal"
    elif entry.path.startswith("analyst-traces/"):
        kind = "analyst_execution"
    elif entry.path.startswith("executed-skills/"):
        kind = "executed_skill"
    elif entry.path.startswith("task-graders/"):
        kind = "task_grader"
    elif entry.path.startswith(("reports/", "execution-receipts/")):
        kind = "analysis_report"
    else:
        kind = "benchmark_execution"
    return Source(
        id=content_digest(entry.path.encode()) + ":" + entry.digest,
        kind=kind,
        digest=entry.digest,
        path=entry.path,
        locator="full file staged at this path; read before citing",
        text="",
        omitted_bytes=entry.size or 0,
    )


def _source_bytes(entry: LayerEntry) -> int:
    """Count serialized inventory bytes including the list separator."""
    return len(_evidence_source(entry).model_dump_json().encode()) + 1


async def _editable_files(
    storage: ObjectStorage, row: SkillRefinement, entries: tuple[LayerEntry, ...]
) -> list[SkillFile]:
    """Verify each selected baseline file before preparation or packet assembly."""
    files = []
    for path in row.target["paths"]:
        value = await read_manifest_file(storage, entries, path)
        files.append(SkillFile(path=path, digest=value.digest, content=value.content))
    return files


def _packet_bytes(
    row: SkillRefinement,
    baseline: SkillOverlay,
    files: list[SkillFile],
    sources: list[Source],
) -> bytes:
    """Apply the same serialized packet limit before preparation and after evidence."""
    sources = [
        *sources,
        *[
            Source.model_validate(source)
            for source in row.context.get("refinement_discussion", {}).get(
                "sources", []
            )
        ],
    ]
    objective_bytes = row.objective.encode()
    sources.append(
        Source(
            id="human-objective",
            kind="human_requirement",
            digest=content_digest(objective_bytes),
            path="objective",
            locator="authenticated refinement request",
            text=row.objective,
        )
    )
    packet = Packet(
        refinement_id=str(row.refinement_id),
        objective=row.objective,
        base_digest=baseline.manifest_digest,
        files=files,
        sources=sources,
        feedback=[
            item["reason"]
            for item in row.feedback
            if item.get("reason") and item.get("actor")
        ],
    )
    data = packet.model_dump_json().encode()
    if len(data) > MAX_PACKET_BYTES:
        raise ValueError(EVIDENCE_LIMIT_ERROR)
    return data


async def read_packet(storage: ObjectStorage, digest: str) -> Packet:
    """Read bounded retained packet bytes and verify their address before parsing."""
    data = await storage.get_prefix(digest, MAX_PACKET_BYTES + 1)
    if len(data) > MAX_PACKET_BYTES or content_digest(data) != digest:
        raise TaskTreeUnavailable("Retained packet does not match its content address")
    return Packet.model_validate_json(data)


async def collect_candidate(
    db: AsyncSession, storage: ObjectStorage, principal: Principal, row: SkillRefinement
) -> SkillRefinement:
    """Validate a proposal against retained inputs before exposing its revision."""
    from ge_api.services.analyses import find_analysis_file, read_analysis_file

    if row.candidate_overlay_id or not row.analysis_id or row.status in CLOSED_STATUSES:
        return row
    analysis = await db.get(Analysis, row.analysis_id)
    if analysis and analysis.status in {"failed", "cancelled"}:
        row.status = analysis.status
        return row
    if analysis is None or analysis.status != "ready":
        return row
    if not row.packet_digest:
        raise HTTPException(409, "Refinement has no retained input packet")
    packet = await read_packet(storage, row.packet_digest)
    if not analysis.manifest_digest:
        raise TaskTreeUnavailable("Completed refinement has no retained report")
    if await find_analysis_file(db, storage, analysis, "candidate.json") is None:
        summary = await read_analysis_file(db, storage, analysis, "SUMMARY.md")
        if not summary.content.strip():
            raise ValueError("A refinement needs a nonempty summary")
        row.status = "no_candidate"
        row.feedback = [
            *row.feedback,
            {
                "decision": "no_candidate",
                "outcome": summary.content[:4096],
                "analysis_id": str(analysis.analysis_id),
                "path": "SUMMARY.md",
            },
        ]
        return row
    document = await read_analysis_file(db, storage, analysis, "candidate.json")
    candidate = Candidate.model_validate_json(document.content)
    validate_candidate(packet, candidate)
    baseline = await load_skill_overlay(db, principal, row.base_overlay_id)
    entries = list(await read_manifest(storage, baseline.manifest_digest))
    replacements = {}
    for change in candidate.changes:
        body = change.content.encode()
        blob = await storage.put_bytes(body)
        old = next((e for e in entries if e.path == change.path), None)
        if old is None:
            raise ValueError(f"Candidate path is missing from baseline: {change.path}")
        replacements[change.path] = replace(old, digest=blob.digest, size=len(body))
    await check_written_files(storage, list(replacements.values()))
    overlay = await overlay_from_entries(
        db,
        storage,
        principal.user_id,
        [replacements.get(e.path, e) for e in entries],
        f"Skill candidate {row.refinement_id}",
    )
    row.candidate_overlay_id = overlay.overlay_id
    row.candidate = candidate.model_dump(
        mode="json", exclude={"changes": {"__all__": {"content"}}}
    )
    row.status = "proposed"
    return row


async def announce_refinement(db: AsyncSession, row: SkillRefinement) -> None:
    """Tell an open conversation to re-read this revision; the caller commits."""
    conversation = await db.get(
        TaskQaSession, row.session_id, with_for_update=True, populate_existing=True
    )
    if conversation is not None:
        await append_event(
            db, conversation, "refinement", {"refinement_id": str(row.refinement_id)}
        )


async def announce_run(db: AsyncSession, analysis_id: UUID) -> None:
    """Announce the revision a plugin run belongs to, if any; the caller commits."""
    row = await db.scalar(
        sa.select(SkillRefinement).where(SkillRefinement.analysis_id == analysis_id)
    )
    if row is not None:
        await announce_refinement(db, row)


async def collect_finished(
    db: AsyncSession, storage: ObjectStorage, refinement_id: UUID
) -> bool:
    """Collect one ended run as its conversation's owner and tell the page, committing.
    False leaves the row for the reconcile: storage failed or a source was revoked."""
    row = await db.get(SkillRefinement, refinement_id)
    conversation = await db.get(TaskQaSession, row.session_id) if row else None
    principal = (
        await DatabasePrincipalRepository.read_principal(db, conversation.owner_id)
        if conversation
        else None
    )
    if principal is None:
        return False
    try:
        row = await authorized_refinement(db, principal, refinement_id, lock=True)
    except HTTPException:
        await db.rollback()
        return False
    before = (row.status, row.candidate_overlay_id)
    try:
        await collect_candidate(db, storage, principal, row)
    except (TaskTreeUnavailable, OSError):
        # CAS reads can recover; rollback partial collection and retry on the reconcile.
        await db.rollback()
        return False
    except (ValueError, HTTPException, TaskTreeError, SkillOverlayNotFound) as exc:
        # Review (PR 1305): no orphan overlay can commit here. Nothing raises after
        # `overlay_from_entries` flushes; `collect_candidate` only assigns attributes.
        if isinstance(exc, HTTPException) and exc.status_code not in {404, 409, 422}:
            raise
        row.status = "invalid"
        row.feedback = [
            *row.feedback,
            {
                "outcome": str(exc.detail if isinstance(exc, HTTPException) else exc),
                "decision": "validation_failed",
            },
        ]
    if (row.status, row.candidate_overlay_id) != before:
        await announce_refinement(db, row)
    await db.commit()
    return True


async def collect_run(
    db: AsyncSession, storage: ObjectStorage, analysis_id: UUID
) -> bool:
    """Collect the revision a plugin run was launched for, if it has one."""
    refinement_id = await db.scalar(
        sa.select(SkillRefinement.refinement_id).where(
            SkillRefinement.analysis_id == analysis_id
        )
    )
    return refinement_id is not None and await collect_finished(
        db, storage, refinement_id
    )


async def uncollected_refinements(db: AsyncSession, deployment: str) -> list[UUID]:
    """Revisions whose run ended on *deployment* and that nothing collected yet."""
    return list(
        await db.scalars(
            sa.select(SkillRefinement.refinement_id)
            .join(Analysis, Analysis.analysis_id == SkillRefinement.analysis_id)
            .where(
                Analysis.deployment == deployment,
                Analysis.status != AnalysisStatus.QUEUED,
                SkillRefinement.candidate_overlay_id.is_(None),
                SkillRefinement.status.not_in(SETTLED_STATUSES),
            )
        )
    )


def refinement_record(
    row: SkillRefinement, analysis: Analysis | None = None
) -> dict[str, Any]:
    """Expose candidate state separately from execution and adoption."""
    discussion = row.context.get("refinement_discussion", {})
    execution_status: str | None = analysis.status if analysis else None
    if (
        analysis is not None
        and analysis.status == AnalysisStatus.QUEUED
        and analysis.execution
        and analysis.started_at is not None
    ):
        execution_status = "launched"
    return {
        "discussion": {
            name: discussion.get(name, [] if name == "turn_ids" else 0)
            for name in ("turn_ids", "omitted_turns", "omitted_bytes")
        },
        "refinement_id": str(row.refinement_id),
        "target": row.target,
        "objective": row.objective,
        "status": row.status,
        "candidate": row.candidate,
        "analysis_id": str(row.analysis_id) if row.analysis_id else None,
        "execution_status": execution_status,
        "error": analysis.error if analysis else None,
        "proposal_id": str(row.proposal_id) if row.proposal_id else None,
        "base_overlay_id": str(row.base_overlay_id),
        "candidate_overlay_id": str(row.candidate_overlay_id)
        if row.candidate_overlay_id
        else None,
        "feedback": row.feedback,
        "created_at": row.created_at.isoformat(),
    }


async def prepare_comparison(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    row: SkillRefinement,
    task_ids: list[UUID],
    benchmark_id: UUID,
) -> TaskQaProposal:
    """Prepare inactive overlay arms for the existing fixed-configuration launcher."""
    from ge_api.db.tables import CustomBenchmarkTask, Task
    from ge_api.services.custom_benchmarks import (
        CustomBenchmarkConflict,
        CustomBenchmarkNotFound,
        load_owned,
        require_live,
    )
    from ge_api.services.visibility import visible_to

    try:
        benchmark = await load_owned(db, principal, benchmark_id, for_share=True)
        require_live(benchmark)
    except CustomBenchmarkNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except CustomBenchmarkConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if row.target.get("benchmark_id") and row.target["benchmark_id"] != str(
        benchmark_id
    ):
        raise HTTPException(422, "Evaluate benchmark skills in their target benchmark")
    if benchmark.visibility != "private":
        raise HTTPException(422, "Evaluate skill revisions in a private benchmark")

    if row.status != "proposed" or not row.candidate_overlay_id:
        raise HTTPException(
            409, "Wait for a valid candidate before configuring evaluation"
        )
    ids = sorted(set(task_ids))
    visible = set(
        await db.scalars(
            sa.select(Task.task_id).where(Task.task_id.in_(ids), visible_to(principal))
        )
    )
    if visible != set(ids):
        raise HTTPException(404, "An evaluation task is unavailable")
    members = set(
        await db.scalars(
            sa.select(CustomBenchmarkTask.task_id).where(
                CustomBenchmarkTask.benchmark_id == benchmark_id,
                CustomBenchmarkTask.task_id.in_(ids),
            )
        )
    )
    if not ids or members != set(ids):
        raise HTTPException(
            422, "Select evaluation tasks that belong to this benchmark"
        )
    if row.proposal_id:
        proposal = await db.get(TaskQaProposal, row.proposal_id)
        assert proposal
        if set(proposal.experiment["task_ids"]) != set(
            map(str, ids)
        ) or proposal.experiment["benchmark_id"] != str(benchmark_id):
            raise HTTPException(
                409, "This candidate already has a different evaluation task set"
            )
        return proposal
    turn = await db.scalar(
        sa.select(TaskQaTurn)
        .where(TaskQaTurn.session_id == row.session_id)
        .order_by(TaskQaTurn.created_at.desc())
        .limit(1)
    )
    diffs = await candidate_diffs(db, storage, principal, row)
    proposal = TaskQaProposal(
        session_id=row.session_id,
        turn_id=turn.turn_id if turn else None,
        request_id=uuid4(),
        rationale=row.candidate["rationale"],
        changes=[],
        status="evaluation_ready",
        result={"refinement_id": str(row.refinement_id)},
        experiment={
            "benchmark_id": str(benchmark_id),
            "kind": "skill_refinement",
            "prompt_diffs": diffs,
            "task_ids": list(map(str, ids)),
            "affected_task_ids": list(map(str, ids)),
            "task_drafts": {},
            "committed_overlay_id": str(row.base_overlay_id),
            "edited_overlay_id": str(row.candidate_overlay_id),
            "commit": "immutable skill revisions",
        },
    )
    db.add(proposal)
    await db.flush()
    row.proposal_id = proposal.proposal_id
    return proposal


async def decide(
    db: AsyncSession,
    principal: Principal,
    row: SkillRefinement,
    decision: RefinementDecision,
    *,
    storage: ObjectStorage | None = None,
    github: GithubApp | None = None,
    key_prefix: str = "ge-sk-",
) -> None:
    """Record human rejection or compare-and-swap a privately active skill revision."""
    row = await owned_refinement(
        db,
        principal,
        row.refinement_id,
        lock=True,
        activation_lock=True,
        allow_archived=decision.decision == "rollback",
    )
    if decision.decision != "rollback":
        row = await authorized_refinement(db, principal, row.refinement_id)
    record: dict[str, Any] = {
        "decision": decision.decision,
        "reason": decision.reason,
        "actor": principal.user_id,
        "at": datetime.now(UTC).isoformat(),
    }
    if decision.decision == "apply_draft":
        if storage is None or github is None:
            raise HTTPException(
                503, "GitHub repositories are not configured on this deployment"
            )
        await apply_prompt_draft(
            db,
            principal,
            row,
            decision.reviewed_candidate_overlay_id,
            record,
            storage,
            github,
            key_prefix,
        )
        return
    if decision.decision == "reject":
        if row.status != "proposed":
            raise HTTPException(409, "Only an inactive proposal can be rejected")
        row.status = "rejected"
        row.feedback = [*row.feedback, record]
        return
    if decision.decision == "activate" and row.target.get("prompt_workspace"):
        raise HTTPException(409, "Apply this candidate to Prompts drafts instead")
    activation = await db.get(
        SkillActivation, (principal.user_id, row.target["key"]), with_for_update=True
    )
    current = activation.refinement_id if activation else None
    if current != decision.expected_active_id:
        raise HTTPException(409, "Active skill changed; refresh before deciding")
    if decision.decision == "rollback":
        if current != row.refinement_id or activation is None:
            raise HTTPException(409, "This revision is not active")
        chain = activation_chain(str(current), activation.history)
        predecessor = chain[1] if len(chain) > 1 else None
        previous = (
            await owned_refinement(db, principal, UUID(predecessor))
            if predecessor
            else None
        )
        if previous and previous.target.get("plugin_version") != row.target.get(
            "plugin_version"
        ):
            # Incompatible predecessors remain historical; they must not become active.
            record["outcome"] = (
                "Restored the shipped skill because the previous revision uses"
                " a different plugin version. Prepare a new refinement"
                " for this baseline."
            )
            previous = None
            predecessor = None
        if previous:
            previous.status = "active"
        activation.refinement_id = UUID(predecessor) if predecessor else None
        activation.history = [
            *activation.history,
            {
                **record,
                "refinement_id": str(row.refinement_id),
                "restored_id": predecessor,
            },
        ]
        row.status = "rolled_back"
        row.feedback = [*row.feedback, record]
        return
    if row.status != "proposed" or not row.candidate_overlay_id or not row.proposal_id:
        raise HTTPException(409, "Evaluate an inactive candidate before adoption")
    if (str(current) if current else None) != row.target.get("expected_active_id"):
        raise HTTPException(409, "Candidate baseline is no longer the active revision")
    if row.target.get("plugin"):
        root = plugins_root()
        try:
            installed_version = (
                plugin(row.target["plugin"], root).version if root else None
            )
        except PluginManifestError:
            installed_version = None
        if installed_version != row.target["plugin_version"]:
            raise HTTPException(
                409, "Prepare a new refinement for the installed plugin version"
            )
    proposal = await db.get(TaskQaProposal, row.proposal_id)
    groups = (proposal.result if proposal else {}).get("group_ids", [])
    if len(groups) != 2:
        raise HTTPException(
            409, "Launch the reviewed baseline/candidate comparison first"
        )
    from ge_api.services.run_groups import read_run_group

    results = [await read_run_group(db, UUID(group), principal) for group in groups]
    # Adoption is a human judgment; completed runs alone never assert improvement.
    if any(
        result.progress.running_count
        or result.progress.queued_count
        or result.progress.failed_count
        or result.progress.cancelled_count
        or result.planned_trial_count < 1
        or result.attempts.scored_count != result.planned_trial_count
        for result in results
    ):
        raise HTTPException(
            409, "Wait for both evaluation arms to complete before adoption"
        )
    record["evaluation"] = [
        result.model_dump(
            mode="json",
            include={"group_id", "planned_trial_count", "attempts", "retained_metrics"},
        )
        for result in results
    ]
    if activation is None:
        activation = SkillActivation(
            owner_id=principal.user_id, target_key=row.target["key"], history=[]
        )
        db.add(activation)
    activation.history = [
        *activation.history,
        {
            **record,
            "refinement_id": str(row.refinement_id),
            "previous_id": str(current) if current else None,
        },
    ]
    if current:
        previous = await owned_refinement(db, principal, current)
        previous.status = "superseded"
    activation.refinement_id = row.refinement_id
    row.status = "active"
    row.feedback = [*row.feedback, record]


async def active_plugin_overlay(
    db: AsyncSession, principal: Principal, name: str, version: str
) -> UUID | None:
    """Freeze this user's private plugin override when a new execution is admitted."""
    activation = await db.get(SkillActivation, (principal.user_id, "plugin:" + name))
    if activation is None or activation.refinement_id is None:
        return None
    row = await owned_refinement(db, principal, activation.refinement_id)
    if row.target.get("plugin_version") != version or not row.candidate_overlay_id:
        return None
    return row.candidate_overlay_id


async def publish_override(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    found: Any,
    overlay_id: UUID,
    inputs: list[LayerEntry],
) -> str:
    """Stage a previously authorized exact bundle with this run's recorded inputs."""
    from ge_core.bundle import skill_reference

    overlay = await load_skill_overlay(db, principal, overlay_id)
    entries = list(await read_manifest(storage, overlay.manifest_digest))
    prefix = f"{found.skill.name}/{found.inputs.folder}"
    if any(e.path == prefix or e.path.startswith(prefix + "/") for e in entries):
        raise ValueError("a skill revision cannot contain execution inputs")
    entries.append(LayerEntry(prefix, directory=True))
    entries.extend(replace(e, path=f"{prefix}/{e.path}") for e in inputs)
    folders = {str(parent) for e in entries for parent in PurePosixPath(e.path).parents}
    existing = {e.path for e in entries}
    entries.extend(
        LayerEntry(path, directory=True)
        for path in sorted(folders)
        if path not in existing and path != "."
    )
    blob = await storage.put_bytes(
        encode_layer_manifest(sorted(entries, key=lambda e: e.path))
    )
    return skill_reference(blob.digest, found.skill.name)


async def analysis_trace_entries(
    reads: Any, analysis: Analysis, *, max_source_bytes: int = MAX_PACKET_BYTES
) -> list[LayerEntry]:
    """Stage the analyst's retained traces, ATIF in place of each paired native.

    A report stands without them: none retained, or no trace storage, stages nothing.
    """
    # Review (PR 1301), declined: a selected report reaches the refiner by the owner's
    # choice ("all the analysis if selected"), and the packet already holds
    # task-authored text, so this adds no trust boundary. No stored report lacks an
    # agent execution.
    from ge_core.gcp_batch.objects import GcsNamedObjectStore
    from ge_core.plugin_exec import run_files

    config = reads.services.settings.storage
    if not config.bucket or not config.project:
        return []
    store = GcsNamedObjectStore(config.bucket, project=config.project)
    prefix = run_files(analysis.analysis_id) + "traces/"
    entries: list[LayerEntry] = []
    try:
        # Review (PR 1301): pairing needs the whole list, and it stays small; 40 recent
        # plugin runs kept at most 34 trace files.
        names = [name async for name in store.names(prefix)]
        for name in _without_paired_natives(names, prefix):
            relative = name.removeprefix(prefix)
            if not relative or ".." in PurePosixPath(relative).parts:
                raise ValueError("Invalid analyst trace path")

            path = f"analyst-traces/{analysis.analysis_id}/{relative}"
            minimum = LayerEntry(path, "sha256:" + "0" * 64, 0)
            if _source_bytes(minimum) > max_source_bytes:
                raise ValueError(EVIDENCE_LIMIT_ERROR)
            stream = await asyncio.to_thread(store.open_read, name)
            try:
                size = await asyncio.to_thread(stream.seek, 0, 2)
                if _source_bytes(replace(minimum, size=size)) > max_source_bytes:
                    raise ValueError(EVIDENCE_LIMIT_ERROR)
                await asyncio.to_thread(stream.seek, 0)
                blob = await reads.services.storage.put_stream(stream, size=size)
            finally:
                await asyncio.to_thread(stream.close)
            entry = LayerEntry(path, blob.digest, blob.size_bytes)
            max_source_bytes -= _source_bytes(entry)
            if max_source_bytes < 0:
                raise ValueError(EVIDENCE_LIMIT_ERROR)
            entries.append(entry)
    finally:
        await store.close()
    return entries


def _without_paired_natives(names: list[str], prefix: str) -> list[str]:
    """Drop each `home/<x>` whose `home/<x>.trajectory.json` was retained beside it."""
    present = set(names)
    return [
        name
        for name in names
        if not name.startswith(prefix + "home/")
        or f"{name}.trajectory.json" not in present
    ]


async def detailed_record(
    db: AsyncSession, storage: ObjectStorage, principal: Principal, row: SkillRefinement
) -> dict[str, Any]:
    """Return review diffs, evaluation lineage and the current adoption pointer."""
    analysis = await db.get(Analysis, row.analysis_id) if row.analysis_id else None
    result = refinement_record(row, analysis)
    activation = await db.get(SkillActivation, (principal.user_id, row.target["key"]))
    result["active_refinement_id"] = (
        str(activation.refinement_id)
        if activation and activation.refinement_id
        else None
    )
    result["experiment"] = None
    result["evaluation"] = {}
    if row.proposal_id:
        proposal = await db.get(TaskQaProposal, row.proposal_id)
        if proposal:
            result["experiment"] = proposal.experiment
            result["evaluation"] = proposal.result
    if row.candidate:
        try:
            result["diffs"] = await candidate_diffs(db, storage, principal, row)
        except (TaskTreeError, OSError, SkillOverlayNotFound, ValueError):
            result["artifact_unavailable"] = True
            result["error"] = (
                "Retained refinement artifacts are unavailable; retry to read them."
            )
    return result


async def benchmark_skill_default(
    db: AsyncSession, principal: Principal, body: Any
) -> Any:
    """Resolve private defaults only for new launches without an explicit overlay."""
    if (
        not body.run.use_active_skill
        or body.run.skill_overlay_id is not None
        or body.custom_benchmark_id is None
    ):
        return body
    activation = await db.get(
        SkillActivation,
        (principal.user_id, "benchmark:" + str(body.custom_benchmark_id)),
    )
    if activation is None or activation.refinement_id is None:
        return body
    row = await owned_refinement(db, principal, activation.refinement_id)
    return body.model_copy(
        update={
            "run": body.run.model_copy(
                update={"skill_overlay_id": row.candidate_overlay_id}
            )
        }
    )


async def candidate_document(
    db: AsyncSession, storage: ObjectStorage, principal: Principal, row: SkillRefinement
) -> Candidate:
    """Reconstruct proposal text from its immutable overlay, not SQL metadata."""
    if not row.candidate_overlay_id:
        raise HTTPException(409, "This refinement has no candidate")
    overlay = await load_skill_overlay(db, principal, row.candidate_overlay_id)
    entries = await read_manifest(storage, overlay.manifest_digest)
    changes = []
    for change in row.candidate["changes"]:
        value = await read_manifest_file(storage, entries, change["path"])
        changes.append({**change, "content": value.content})
    return Candidate.model_validate({**row.candidate, "changes": changes})


async def candidate_diffs(
    db: AsyncSession, storage: ObjectStorage, principal: Principal, row: SkillRefinement
) -> list[dict[str, str]]:
    """Use the same immutable file diff for review and the frozen experiment."""
    baseline = await load_skill_overlay(db, principal, row.base_overlay_id)
    entries = await read_manifest(storage, baseline.manifest_digest)
    diffs = []
    candidate = await candidate_document(db, storage, principal, row)
    for item in candidate.changes:
        change = item.model_dump()
        value = await read_manifest_file(storage, entries, change["path"])
        diffs.append(
            {
                "path": change["path"],
                "diff": "".join(
                    unified_diff(
                        value.content.splitlines(True),
                        change["content"].splitlines(True),
                        fromfile="baseline/" + change["path"],
                        tofile="candidate/" + change["path"],
                    )
                ),
            }
        )
    return diffs


async def source_excerpt(
    storage: ObjectStorage, row: SkillRefinement, source_id: str
) -> dict[str, Any]:
    """Resolve a cited excerpt after the caller has authorized the refinement."""
    if not row.packet_digest:
        raise HTTPException(404, "Refinement evidence not found")
    try:
        packet = await read_packet(storage, row.packet_digest)
    except (OSError, TaskTreeError, ValueError) as exc:
        raise HTTPException(409, "Retained refinement evidence is unavailable") from exc
    source = next((item for item in packet.sources if item.id == source_id), None)
    if source is None:
        raise HTTPException(404, "Source is outside the retained refinement packet")
    if not source.text and source.kind != "human_requirement":
        try:
            body = await storage.get_prefix(source.digest, _EXCERPT_WINDOW_BYTES)
        except (OSError, ValueError) as exc:
            raise HTTPException(
                409, "Retained refinement evidence is unavailable"
            ) from exc
        text = await asyncio.to_thread(scrub, body.decode("utf-8", errors="replace"))
        masked = text.encode()
        fits = len(masked) <= _EXCERPT_BYTES
        shown = len(body) if fits else min(len(body), _EXCERPT_BYTES)
        source = source.model_copy(
            update={
                "text": masked[:_EXCERPT_BYTES].decode(errors="replace"),
                "omitted_bytes": max(0, source.omitted_bytes - shown),
            }
        )
    return source.model_dump()
