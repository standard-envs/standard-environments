"""Durable Task QA conversation state and source authorization."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus, PluginLaunch
from ge_api.db.tables import (
    Analysis,
    DraftRevision,
    DraftRevisionRun,
    JobSubmission,
    PluginSettings,
    RunGroup,
    RunGroupTask,
    RunGroupTaskRevision,
    Task,
    UserCredential,
)
from ge_api.db.tables.task_qa import TaskQaEvent, TaskQaSession, TaskQaTurn
from ge_api.services.analyses import analysis_facts
from ge_api.services.authoring import AuthoringNotFound, get_draft
from ge_api.services.credentials import credential_health
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.launch_gate import require_prepaid_launch_balance
from ge_api.services.plugin_runs import (
    PluginRunRefused,
    freeze_gateway_route,
    launch_picks,
    load,
    parties_active,
    picked_model,
    plugin_launch,
    switch_refusal,
)
from ge_api.services.run_group_membership import (
    credited_membership,
    group_job_membership,
)
from ge_api.services.run_groups import can_read_run_group, read_run_group
from ge_api.services.runs import skill_overlay_read, viewer_owns
from ge_api.services.skill_overlays import SkillOverlayNotFound, load_skill_overlay
from ge_api.services.task_qa_wakes import TASK_QA_EVENT_CHANNEL
from ge_api.services.transfer_metering import MeteredStreamingResponse, TransferMeta
from ge_api.services.visibility import (
    job_evidence_allowed,
    trial_visible_to,
    visible_to,
)
from ge_api.task_qa_schemas import (
    MAX_SELECTED_RUNS,
    QaContext,
    QaCreate,
    QaMessage,
    QaRuntimeEvent,
)
from ge_cli_core.scrubber import scrub, scrub_structure
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.bundle import SKILL_OVERLAY_CONFIG_KEY, skill_reference_digests
from ge_core.conversation import conversation_clis
from ge_core.conversation_tools import OPERATIONS, Operation
from ge_core.models.credential import RUNNABLE_HEALTH
from ge_core.ports.identity import Principal
from ge_core.ports.meter import SpendRefused
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import DEFAULT_ROLE, Plugin

ACTIVE_TURNS = ("queued", "running")
TERMINAL_JOBS = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)


def digest(data: bytes) -> str:
    """An exact content identity, shared by citations and edit preconditions."""
    return "sha256:" + hashlib.sha256(data).hexdigest()


def record_evidence(turn: TaskQaTurn, source: dict[str, Any]) -> dict[str, Any]:
    """Record exact reads separately from files merely listed as available."""
    source = {**source, "basis": "retrieved"}
    if source not in turn.evidence:
        turn.evidence = [*turn.evidence, source]
    return source


def selected_context(context: dict[str, Any]) -> dict[str, Any]:
    """Send selected IDs to the model; frozen run bodies stay behind the read tools."""
    defaults = QaContext().model_dump(mode="json")
    selected = {name: context.get(name, default) for name, default in defaults.items()}
    if context.get("analyze_snapshot") is not None:
        selected["analyze_snapshot"] = context["analyze_snapshot"]
    if context.get("intent") in {"question", "refine"}:
        selected["intent"] = context["intent"]
    return selected


def _published_source(task: Task) -> dict[str, Any]:
    """The published task identity, without an execution or injected skill overlay."""
    return {
        "task_id": str(task.task_id),
        "job_id": None,
        "group_id": None,
        "manifest_digest": task.archive_digest,
        "task_digest": task.digest,
        "draft_id": None,
        "revision_id": None,
        "skill_overlay": None,
        "skill_overlay_unavailable": False,
    }


def _checked_sources(
    context: dict[str, Any], sources: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Refuse any source identity change after the conversation froze its evidence."""
    if context.get("task_sources") is not None and context["task_sources"] != sources:
        raise HTTPException(
            409, "Task evidence no longer matches its saved source identity"
        )
    return sources


async def _job_skill_overlay(
    db: AsyncSession, principal: Principal, config: dict[str, Any]
) -> tuple[dict[str, Any] | None, bool]:
    """Authorize the frozen injected manifest; flag legacy unbound skills explicitly."""
    recorded = skill_overlay_read(config)
    referenced = skill_reference_digests(config)
    if recorded is None:
        return None, bool(referenced or config.get(SKILL_OVERLAY_CONFIG_KEY))
    try:
        overlay = await load_skill_overlay(db, principal, recorded.overlay_id)
    except SkillOverlayNotFound as exc:
        raise HTTPException(404, "The executed skill overlay is unavailable") from exc
    if (
        overlay.manifest_digest != recorded.manifest_digest
        or list(overlay.folders) != recorded.folders
    ):
        raise HTTPException(409, "The executed skill overlay identity changed")
    return {
        "overlay_id": str(overlay.overlay_id),
        "manifest_digest": overlay.manifest_digest,
        "folders": list(overlay.folders),
    }, any(value != overlay.manifest_digest for value in referenced)


async def task_sources(
    db: AsyncSession, principal: Principal, context: dict[str, Any]
) -> list[dict[str, Any]]:
    """Resolve and reauthorize each selected execution's immutable task manifest."""
    job_ids = {UUID(value) for value in context.get("job_ids", [])} | {
        UUID(value)
        for values in context.get("jobs_by_group", {}).values()
        for value in values
    }
    if not job_ids:
        ids = {UUID(value) for value in context.get("task_ids", [])}
        selected_tasks = list(
            await db.scalars(
                sa.select(Task).where(Task.task_id.in_(ids), visible_to(principal))
            )
        )
        if {task.task_id for task in selected_tasks} != ids:
            raise HTTPException(404, "A selected task is unavailable")
        return _checked_sources(
            context,
            [
                _published_source(task)
                for task in sorted(selected_tasks, key=lambda row: str(row.task_id))
            ],
        )
    jobs = (
        await db.execute(
            sa.select(
                JobSubmission.job_id,
                JobSubmission.task_id,
                JobSubmission.harbor_job_config,
            ).where(JobSubmission.job_id.in_(job_ids))
        )
    ).all()
    if {job.job_id for job in jobs} != job_ids:
        raise HTTPException(404, "A selected execution is unavailable")
    ids = {UUID(value) for value in context.get("task_ids", [])} | {
        job.task_id for job in jobs if job.task_id is not None
    }
    tasks = {
        task.task_id: task
        for task in await db.scalars(
            sa.select(Task).where(Task.task_id.in_(ids), visible_to(principal))
        )
    }
    if set(tasks) != ids:
        raise HTTPException(404, "A selected task is unavailable")
    found = group_job_membership(job_ids=job_ids)
    membership_rows = await db.execute(sa.select(found.c.job_id, found.c.group_id))
    memberships = {job_id: group_id for job_id, group_id in membership_rows}
    # Review (PR 1450, regrade slot pins): a regrade has no run here on purpose, since
    # `retry_grading_job` runs its task's published archive, never the run's slot or
    # draft pins, so that archive is its source.
    groups = set(memberships.values())
    slots = {
        (row.group_id, row.task_id): row
        for row in await db.scalars(
            sa.select(RunGroupTask).where(RunGroupTask.group_id.in_(groups))
        )
    }
    overrides = {
        (row.group_id, row.task_id): row
        for row in await db.scalars(
            sa.select(RunGroupTaskRevision).where(
                RunGroupTaskRevision.group_id.in_(groups)
            )
        )
    }
    bindings = {
        row.job_id: row
        for row in await db.scalars(
            sa.select(DraftRevisionRun).where(DraftRevisionRun.job_id.in_(job_ids))
        )
    }
    revision_ids = {row.revision_id for row in overrides.values()} | {
        row.revision_id for row in bindings.values()
    }
    revisions = {
        row.revision_id: row
        for row in await db.scalars(
            sa.select(DraftRevision).where(DraftRevision.revision_id.in_(revision_ids))
        )
    }
    sources: list[dict[str, Any]] = []
    authorized_drafts: set[UUID] = set()
    overlay_cache: dict[str, tuple[dict[str, Any] | None, bool]] = {}
    for job in sorted(jobs, key=lambda row: str(row.job_id)):
        if job.task_id is None:
            raise HTTPException(404, "The selected execution has no task identity")
        task = tasks[job.task_id]
        group_id = memberships.get(job.job_id)
        slot = slots.get((group_id, task.task_id)) if group_id is not None else None
        override = (
            overrides.get((group_id, task.task_id)) if group_id is not None else None
        )
        binding = bindings.get(job.job_id)
        source = {
            **_published_source(task),
            "task_id": str(task.task_id),
            "job_id": str(job.job_id),
            "group_id": str(group_id) if group_id else None,
            "manifest_digest": slot.archive_digest if slot else task.archive_digest,
            "task_digest": slot.task_digest if slot else task.digest,
            "draft_id": None,
            "revision_id": None,
        }
        revision_id = (
            override.revision_id
            if override
            else binding.revision_id
            if binding
            else None
        )
        if revision_id is not None:
            revision = revisions.get(revision_id)
            if revision is None:
                raise HTTPException(404, "The executed draft revision is unavailable")
            if (
                binding
                and (
                    binding.revision_id != revision_id
                    or binding.digest != revision.harbor_digest
                )
            ) or (
                override
                and (
                    override.manifest_digest != revision.manifest_digest
                    or override.revision_digest != revision.harbor_digest
                    or override.draft_id != revision.draft_id
                )
            ):
                raise HTTPException(409, "The executed draft identity changed")
            if revision.draft_id not in authorized_drafts:
                try:
                    await get_draft(db, principal, revision.draft_id)
                except AuthoringNotFound as exc:
                    raise HTTPException(
                        404, "The executed draft is unavailable"
                    ) from exc
                authorized_drafts.add(revision.draft_id)
            source.update(
                manifest_digest=revision.manifest_digest,
                task_digest=revision.harbor_digest,
                revision_id=str(revision_id),
                draft_id=str(revision.draft_id),
            )
        config = job.harbor_job_config or {}
        overlay_key = json.dumps(
            {
                "record": config.get(SKILL_OVERLAY_CONFIG_KEY),
                "references": skill_reference_digests(config),
            },
            sort_keys=True,
        )
        if overlay_key not in overlay_cache:
            overlay_cache[overlay_key] = await _job_skill_overlay(db, principal, config)
        source["skill_overlay"], source["skill_overlay_unavailable"] = overlay_cache[
            overlay_key
        ]
        sources.append(source)
    executed = {source["task_id"] for source in sources}
    sources.extend(
        _published_source(task)
        for task in sorted(tasks.values(), key=lambda row: str(row.task_id))
        if str(task.task_id) not in executed
    )
    return _checked_sources(context, sources)


def validate_selection_capacity(context: dict[str, Any]) -> None:
    """Bound new work without preventing authorized reads of retained history."""
    if len(context.get("group_ids", [])) > MAX_SELECTED_RUNS:
        raise HTTPException(
            413, f"Select at most {MAX_SELECTED_RUNS} runs; narrow the evidence group"
        )


async def validate_execution_capacity(
    db: AsyncSession, context: dict[str, Any], principal: Principal
) -> None:
    """Refuse too many runs, or runs and executions the principal cannot read."""
    validate_selection_capacity(context)
    implicit_groups = {
        UUID(value)
        for value in context.get("group_ids", [])
        if value not in (context.get("selected_jobs") or {})
        and value not in (context.get("jobs_by_group") or {})
    }
    group_ids = {UUID(value) for value in context.get("group_ids", [])}
    readable_groups = sa.select(RunGroup.group_id).where(
        RunGroup.group_id.in_(group_ids),
        sa.or_(
            RunGroup.submitted_by == principal.user_id,
            sa.and_(sa.literal(principal.is_admin), RunGroup.owner_only.is_(False)),
        ),
    )
    if group_ids and set(await db.scalars(readable_groups)) != group_ids:
        raise HTTPException(404, "A selected run is unavailable in this workspace")
    if implicit_groups:
        membership = group_job_membership(group_ids=implicit_groups)
        hidden_job = await db.scalar(
            sa.select(membership.c.job_id)
            .join(JobSubmission, JobSubmission.job_id == membership.c.job_id)
            .where(~job_evidence_allowed(principal))
            .limit(1)
        )
        if hidden_job is not None:
            raise HTTPException(404, "A selected execution is unavailable")


async def _readable_issue(
    db: AsyncSession,
    principal: Principal,
    benchmark_id: UUID | None,
    context: dict[str, Any],
) -> str | None:
    """The context's issue while this reader reads it on this benchmark; one that is
    gone only loses the link, as the conversation's evidence stands without it."""
    named = context.get("issue_id")
    if named is None:
        return None
    from ge_api.services.improvement_issues import readable_issue_on

    readable = await readable_issue_on(
        db, principal, UUID(named), custom_benchmark_id=benchmark_id
    )
    return named if readable else None


async def authorize_context(
    db: AsyncSession,
    principal: Principal,
    benchmark_id: UUID | None,
    context: dict[str, Any],
) -> dict[str, Any]:
    """Resolve selected sources and freeze report identities without widening scope."""
    from ge_api.services.task_qa_analyze import freeze_analyze_context

    context = await freeze_analyze_context(db, principal, benchmark_id, context)
    if benchmark_id is not None:
        try:
            await load_owned(db, principal, benchmark_id)
        except CustomBenchmarkNotFound as exc:
            raise HTTPException(404, "Private benchmark not found") from exc
    task_ids = [UUID(value) for value in context.get("task_ids", [])]
    if task_ids:
        found = set(
            await db.scalars(
                sa.select(Task.task_id).where(
                    Task.task_id.in_(task_ids), visible_to(principal)
                )
            )
        )
        if found != set(task_ids):
            raise HTTPException(404, "A selected task is unavailable")
    group_ids = [UUID(value) for value in context.get("group_ids", [])]
    selected_jobs = context.get("selected_jobs")
    if selected_jobs is not None and set(selected_jobs) != set(map(str, group_ids)):
        raise HTTPException(422, "Selected executions must name each selected run")
    jobs_by_group = {}
    group_snapshots = {}
    for group_id in group_ids:
        group = await db.get(RunGroup, group_id)
        if not can_read_run_group(group, principal) or (
            benchmark_id is not None and group.custom_benchmark_id != benchmark_id
        ):
            raise HTTPException(404, "A selected run is unavailable in this workspace")
        requested = (selected_jobs or {}).get(str(group_id))
        frozen = context.get("jobs_by_group", {}).get(str(group_id))
        probe = requested if requested is not None else frozen
        membership = group_job_membership(group_ids=[group_id])
        selected = sa.select(membership.c.job_id)
        if probe is not None:
            # A named regrade counts in the run it regraded, as Analyze names it.
            named = credited_membership(
                [UUID(value) for value in probe], group_ids=[group_id]
            )
            selected = sa.select(named.c.job_id)
        job_ids = set(await db.scalars(selected))
        if requested is not None:
            requested_ids = {UUID(value) for value in requested}
            if not requested_ids or not requested_ids <= job_ids:
                raise HTTPException(404, "A selected execution is outside this run")
            job_ids = requested_ids
        if frozen is not None:
            frozen_ids = {UUID(value) for value in frozen}
            if not frozen_ids.issubset(job_ids):
                raise HTTPException(404, "A selected execution is no longer available")
            job_ids = frozen_ids
        members = (
            await db.execute(
                sa.select(JobSubmission.status, JobSubmission.task_id).where(
                    JobSubmission.job_id.in_(job_ids)
                )
            )
        ).all()
        jobs_by_group[str(group_id)] = sorted(map(str, job_ids))
        snapshot = context.get("group_snapshots", {}).get(str(group_id))
        group_snapshots[str(group_id)] = snapshot or (
            await read_run_group(db, group_id, principal)
        ).model_dump(mode="json")
        if not members or any(job.status not in TERMINAL_JOBS for job in members):
            raise HTTPException(
                409, "Select completed runs; failed and cancelled runs are supported"
            )
        if benchmark_id is None and any(job.task_id not in task_ids for job in members):
            raise HTTPException(
                422, "The selected run contains tasks outside this conversation"
            )
    direct_jobs = [UUID(value) for value in context.get("job_ids", [])]
    if direct_jobs:
        jobs = list(
            await db.scalars(
                sa.select(JobSubmission).where(JobSubmission.job_id.in_(direct_jobs))
            )
        )
        if len(jobs) != len(direct_jobs) or any(
            job.task_id not in task_ids or not viewer_owns(job, principal)
            for job in jobs
        ):
            raise HTTPException(404, "A selected task run is unavailable")
        if any(job.status not in TERMINAL_JOBS for job in jobs):
            raise HTTPException(409, "Select completed task runs")
    selected_job_ids = set(direct_jobs) | {
        UUID(job) for jobs in jobs_by_group.values() for job in jobs
    }
    # Trial IDs identify artifacts globally; run membership only authorizes their jobs.
    # The picker applies one filter across all selected runs, not per-run model choices.
    trial_ids = context.get("trial_ids")
    if trial_ids is not None:
        from ge_api.db.tables import Trial

        found_trials = set(
            await db.scalars(
                sa.select(Trial.trial_id).where(
                    Trial.trial_id.in_([UUID(value) for value in trial_ids]),
                    Trial.job_id.in_(selected_job_ids),
                    trial_visible_to(principal),
                )
            )
        )
        if found_trials != {UUID(value) for value in trial_ids}:
            raise HTTPException(404, "A selected trial is outside these executions")
    analysis_ids = [UUID(value) for value in context.get("analysis_ids", [])]
    manifests = {}
    for analysis_id in analysis_ids:
        analysis = await db.get(Analysis, analysis_id)
        if analysis is None or analysis.status != AnalysisStatus.READY:
            raise HTTPException(404, "A selected analysis is unavailable")
        facts = await analysis_facts(db, [analysis], principal)
        analysed_jobs = set(facts.job_ids.get(analysis_id, []))
        # A jobs target (a model row over several runs) has no run group; its jobs
        # are its scope.
        underlying = (
            analysis.group_id in group_ids
            if analysis.group_id is not None
            else bool(analysed_jobs) and analysed_jobs <= selected_job_ids
        )
        if analysis_id not in facts.readable or not underlying:
            raise HTTPException(
                404, "Select the completed run underlying this analysis first"
            )
        old = context.get("analysis_manifests", {}).get(str(analysis_id))
        if old is not None and old != analysis.manifest_digest:
            raise HTTPException(
                409, "The selected report no longer matches its saved evidence"
            )
        manifests[str(analysis_id)] = analysis.manifest_digest
    return {
        **context,
        "issue_id": await _readable_issue(db, principal, benchmark_id, context),
        "analysis_manifests": manifests,
        "jobs_by_group": jobs_by_group,
        "group_snapshots": group_snapshots,
        "task_sources": await task_sources(
            db, principal, {**context, "jobs_by_group": jobs_by_group}
        ),
    }


def conversational_plugin(name: str) -> Plugin:
    """The shipped plugin called *name*, refused unless it holds conversations."""
    try:
        found = load(name)
    except PluginRunRefused as exc:
        raise HTTPException(404, str(exc)) from exc
    if not found.manifest.conversational:
        raise HTTPException(
            422, f"{found.manifest.title} is not a conversational plugin"
        )
    return found


def session_operation(row: TaskQaSession, name: str) -> Operation:
    """The registry row for *name*, refused unless the session's plugin lists it."""
    # Review (PR 1328): this rereads manifests on the event loop, measured at 1.3 ms a
    # call beside each call's database reads, so no cache or thread earns its place.
    found = conversational_plugin(row.plugin)
    if name not in found.manifest.conversation.operations:
        raise HTTPException(422, f"{found.manifest.title} has no {name} tool")
    return OPERATIONS[name]


async def chat_allowed(
    db: AsyncSession, name: str, principal: Principal
) -> tuple[PluginSettings | None, PluginLaunch]:
    """Plugin *name*'s saved settings and launch switch, refused when the switch keeps
    *principal* out: Off, or Admins only for anyone else."""
    found = conversational_plugin(name)
    settings = await db.get(PluginSettings, name)
    launch = plugin_launch(found, settings)
    if switch_refusal(launch, principal) is not None:
        raise HTTPException(
            403, f"{found.manifest.title} is disabled or restricted to admins"
        )
    return settings, launch


async def session_switch(
    db: AsyncSession, plugin: str, principal: Principal
) -> PluginSettings | None:
    """The saved settings of an existing conversation's *plugin*, refused when its
    launch switch keeps *principal* out; every write and runtime claim repeats it."""
    # The saved row alone, since this runs on every claim: the manifest is loaded only
    # to refuse, and a plugin never saved is Admins only, as in `plugin_launch`.
    settings = await db.get(PluginSettings, plugin)
    launch = PluginLaunch(settings.launch) if settings else PluginLaunch.ADMINS
    if switch_refusal(launch, principal) is not None:
        raise _switched_off(plugin)
    return settings


def _switched_off(plugin: str) -> HTTPException:
    """The refusal a chat gets when its plugin's switch, or its absence, stops it."""
    title = conversational_plugin(plugin).manifest.title
    return HTTPException(403, f"{title} is disabled or restricted to admins")


async def runtime_allowed(
    db: AsyncSession,
    row: TaskQaSession,
    principal: Principal,
    *,
    now: datetime | None = None,
) -> None:
    """Revocation stops queued and resumed work without changing its frozen model."""
    settings = await session_switch(db, row.plugin, principal)
    if settings is None:
        raise _switched_off(row.plugin)
    credential = (
        await db.get(UserCredential, row.credential_id) if row.credential_id else None
    )
    # On Everyone the session runs on its starter's pick, so the card's is not in use.
    cleared = (
        settings.launch != PluginLaunch.EVERYONE and settings.credential_id is None
    )
    if (
        credential is None
        or cleared
        or (
            credential_health(credential)
            if now is None
            else credential_health(credential, now=now)
        )
        not in RUNNABLE_HEALTH
    ):
        title = conversational_plugin(row.plugin).manifest.title
        raise HTTPException(409, f"The {title} credential is no longer available")
    # On Everyone a chat spends its starter's own credential, as a queued run does; one
    # frozen on the card's shared credential while Admins only stops here.
    if settings.launch == PluginLaunch.EVERYONE and credential.user_id != row.owner_id:
        raise HTTPException(
            409, "This conversation runs on someone else's credential; start a new one"
        )
    if not await parties_active(db, row.owner_id, credential.user_id):
        raise HTTPException(
            403, "The conversation owner or credential owner is inactive"
        )


def artifact_download(
    storage: ObjectStorage,
    session_id: UUID,
    index: int,
    item: dict[str, Any],
    *,
    transfer: TransferMeta | None = None,
) -> StreamingResponse:
    """One retained trace of a conversation as an attachment, streamed from the CAS
    64 KiB at a time and closed when the caller leaves."""
    reader = storage.open_reader(item["digest"], expected_size=item["size_bytes"])

    async def chunks() -> AsyncIterator[bytes]:
        """Stream retained bytes with bounded memory and close on disconnect."""
        try:
            while chunk := await asyncio.to_thread(reader.read, 65536):
                yield chunk
        finally:
            reader.close()

    suffix = "json" if item["format"] == "atif" else "jsonl"
    media_type = "application/json" if suffix == "json" else "application/x-ndjson"
    filename = f"task-qa-{session_id}-{index}.{suffix}"
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "private, no-store",
    }
    if transfer is not None:
        return MeteredStreamingResponse(
            chunks(), media_type=media_type, headers=headers, transfer=transfer
        )
    return StreamingResponse(chunks(), media_type=media_type, headers=headers)


async def owned_session(
    db: AsyncSession, principal: Principal, session_id: UUID, *, lock: bool = False
) -> TaskQaSession:
    """Check ownership without authorizing any retained conversation content."""
    row = await db.get(TaskQaSession, session_id, with_for_update=lock)
    if row is None or row.owner_id != principal.user_id:
        raise HTTPException(404, "Conversation not found")
    return row


async def session_for(
    db: AsyncSession,
    principal: Principal,
    session_id: UUID,
    *,
    lock: bool = False,
    contexts: list[dict[str, Any]] | None = None,
) -> TaskQaSession:
    """Check retained source scopes and optionally collect subscription IDs."""
    row = await owned_session(db, principal, session_id, lock=lock)
    resolved = await authorize_context(db, principal, row.benchmark_id, row.context)
    if contexts is not None:
        contexts.append(resolved)
    checked = {json.dumps(row.context, sort_keys=True)}
    for context in await db.scalars(
        sa.select(TaskQaTurn.context).where(TaskQaTurn.session_id == session_id)
    ):
        key = json.dumps(context, sort_keys=True)
        if key not in checked:
            resolved = await authorize_context(db, principal, row.benchmark_id, context)
            if contexts is not None:
                contexts.append(resolved)
            checked.add(key)
    return row


async def append_event(
    db: AsyncSession,
    row: TaskQaSession,
    kind: str,
    payload: dict[str, Any],
    *,
    turn_id: UUID | None = None,
    event_id: UUID | None = None,
) -> TaskQaEvent:
    """Append under the session row lock; retries reuse the producer's event ID."""
    event_id = event_id or uuid4()
    existing = await db.scalar(
        sa.select(TaskQaEvent).where(
            TaskQaEvent.session_id == row.session_id, TaskQaEvent.event_id == event_id
        )
    )
    if existing is not None:
        return existing
    event = TaskQaEvent(
        session_id=row.session_id,
        sequence=row.next_sequence,
        event_id=event_id,
        turn_id=turn_id,
        kind=kind,
        payload=payload,
    )
    row.next_sequence += 1
    row.updated_at = datetime.now(UTC)
    db.add(event)
    await db.flush()
    # PostgreSQL delivers this on commit, so no stream wakes for a rolled-back event.
    await db.execute(
        sa.text("SELECT pg_notify(:channel, :payload)"),
        {"channel": TASK_QA_EVENT_CHANNEL, "payload": str(row.session_id)},
    )
    return event


async def admit_execution(db: AsyncSession, row: TaskQaSession) -> None:
    """Charge *row*'s next execution to its owner's organization as of now, refused
    with 402 while that organization's prepaid credit is spent (ADR-0046)."""
    try:
        row.organization_id = await require_prepaid_launch_balance(
            db, user_id=row.owner_id
        )
    except SpendRefused as exc:
        raise HTTPException(402, str(exc)) from exc


async def open_session(
    db: AsyncSession, principal: Principal, row: TaskQaSession
) -> TaskQaSession:
    """Queue an idle or failed benchmark-builder chat so its runtime starts on open.
    A queued, starting or running chat is left as it is."""
    # Review finding (PR 3051, file past 1,000 lines) shown invalid: a size cap
    # with no recorded incident is not kept (Code rule 12). This stays with the
    # other session transitions.
    # Review finding (local review, hardcode the plugin) shown invalid: this ticket
    # starts the benchmark builder only. Another conversational plugin would add its
    # own row; Task QA stays out on purpose, and the PR names that.
    if row.plugin != "benchmark-builder":
        raise HTTPException(422, "Opening a chat starts the benchmark builder only")
    # Review finding (local review, a failed chat relaunches on every visit) shown
    # invalid: opening queues an idle or failed builder chat, which is how a failed
    # launch is tried again. The same page asks once; a refusal is shown there.
    if row.status not in ("idle", "failed"):
        return row
    await runtime_allowed(db, row, principal)
    await admit_execution(db, row)
    row.status, row.error = "queued", None
    return row


async def create_session(
    db: AsyncSession,
    principal: Principal,
    request: QaCreate,
    *,
    allowed: tuple[PluginSettings | None, PluginLaunch],
    services: Services,
    catalogs: ModelCatalogService | None = None,
) -> TaskQaSession:
    """Freeze the pick *principal*'s launch runs on (*allowed*, from `chat_allowed`) for
    a new private conversation, queued to launch now; API keys get a gateway route."""
    found = conversational_plugin(request.plugin)
    await validate_execution_capacity(
        db, request.context.model_dump(mode="json"), principal
    )
    settings, launch = allowed
    own = launch == PluginLaunch.EVERYONE
    saved = (await launch_picks(db, found, settings, principal))[DEFAULT_ROLE]
    if (
        not saved.model
        or not saved.credential_id
        or saved.agent not in conversation_clis()
    ):
        raise HTTPException(
            409,
            f"Configure a supported {found.manifest.title} harness "
            "in Settings → Plugins first",
        )
    context = await authorize_context(
        db, principal, request.benchmark_id, request.context.model_dump(mode="json")
    )
    await validate_execution_capacity(db, context, principal)
    credential = await db.get(UserCredential, saved.credential_id)
    pick = (
        picked_model(saved.model, saved.picked_model, credential)
        if credential is not None
        else None
    )
    row = TaskQaSession(
        owner_id=principal.user_id,
        plugin=found.name,
        benchmark_id=request.benchmark_id,
        title=request.title or found.manifest.title,
        context=context,
        plugin_version=found.version,
        skill_text=found.skill_entry.read_text(),
        agent=saved.agent,
        model=pick.cli_model if pick else saved.picked_model or saved.model,
        effort=saved.agent_options.get("reasoning_effort"),
        credential_id=saved.credential_id,
        # Review (pre-push), by design: every create launches, and an unused one idles
        # out after idle_seconds; a failed launch shows on the new conversation and its
        # first message requeues it (submit_message). The approved plan accepts both.
        status="queued",
    )
    await runtime_allowed(db, row, principal)
    await admit_execution(db, row)
    db.add(row)
    await db.flush()
    if credential is not None:
        try:
            route = await freeze_gateway_route(
                db,
                services,
                catalogs,
                credential,
                run_id=row.session_id,
                cli=row.agent,
                cli_model=row.model,
            )
        except PluginRunRefused as exc:
            raise HTTPException(409, str(exc)) from exc
        except JobSubmissionRefused as exc:
            raise HTTPException(
                409,
                "Your credential for this plugin is not usable; replace it in "
                "Settings → Plugins"
                if own
                else "The plugin's credential is not usable; an admin must replace it",
            ) from exc
        if route is not None:
            db.add(route)
            await db.flush()
    return row


async def existing_message(
    db: AsyncSession, row: TaskQaSession, request: QaMessage
) -> TaskQaTurn | None:
    """Return an accepted request only when its original content matches."""
    existing = await db.scalar(
        sa.select(TaskQaTurn).where(
            TaskQaTurn.session_id == row.session_id,
            TaskQaTurn.request_id == request.request_id,
        )
    )
    if existing is not None and (
        existing.message != request.message
        or existing.context_revision != request.context_revision
        or existing.context.get("intent", "question") != request.intent
    ):
        raise HTTPException(
            409, "This message ID was already used for different content"
        )
    return existing


async def submit_message(
    db: AsyncSession,
    principal: Principal,
    row: TaskQaSession,
    request: QaMessage,
    *,
    context: dict[str, Any] | None = None,
) -> TaskQaTurn:
    """Queue exactly one turn, preserving the evidence revision the sender saw."""
    existing = await existing_message(db, row, request)
    if existing is not None:
        return existing
    context = row.context if context is None else context
    await validate_execution_capacity(db, context, principal)
    await runtime_allowed(db, row, principal)
    if row.context_revision != request.context_revision:
        raise HTTPException(409, "Evidence selection changed; review it before sending")
    if await db.scalar(
        sa.select(TaskQaTurn.turn_id).where(
            TaskQaTurn.session_id == row.session_id, TaskQaTurn.status.in_(ACTIVE_TURNS)
        )
    ):
        raise HTTPException(409, "Wait for the current turn or stop it before sending")
    context = await authorize_context(db, principal, row.benchmark_id, context)
    await validate_execution_capacity(db, context, principal)
    # A message to a queued or live runtime is accepted work; one that starts it is not.
    if row.status not in ("queued", "starting", "running"):
        await admit_execution(db, row)
    if not await db.scalar(
        sa.select(TaskQaTurn.turn_id)
        .where(TaskQaTurn.session_id == row.session_id)
        .limit(1)
    ):
        row.title = request.message.strip()[:100]
    turn = TaskQaTurn(
        session_id=row.session_id,
        request_id=request.request_id,
        message=request.message,
        context={**context, "intent": request.intent},
        context_revision=row.context_revision,
    )
    db.add(turn)
    await db.flush()
    if row.status not in ("starting", "running"):
        row.status, row.error = "queued", None
    await append_event(
        db,
        row,
        "user",
        {"message": request.message, "context_revision": row.context_revision},
        turn_id=turn.turn_id,
    )
    return turn


async def broker_session(
    db: AsyncSession,
    session_id: UUID,
    generation: int,
    token: str,
    *,
    lock: bool = True,
) -> TaskQaSession:
    """A short-lived capability is valid only for the current runtime generation."""
    row = await db.get(
        TaskQaSession, session_id, with_for_update=lock, populate_existing=True
    )
    actual = hashlib.sha256(token.encode()).hexdigest()
    if (
        row is None
        or not row.token_hash
        or not hmac.compare_digest(row.token_hash, actual)
        or row.generation != generation
        or row.status not in ("starting", "running")
    ):
        raise HTTPException(401, "Runtime lease expired")
    if lock:
        row.heartbeat_at = datetime.now(UTC)
    return row


def terminal_error(payload: dict[str, Any]) -> str | None:
    """Project provider error objects as safe text for live and restored turns."""
    error = payload.get("error")
    if error is None:
        return None
    safe = scrub_structure(error, scrub)
    return (safe if isinstance(safe, str) else json.dumps(safe, sort_keys=True)) or None


async def failed_turn_errors(
    db: AsyncSession, session_id: UUID
) -> dict[UUID, str | None]:
    """Read terminal reasons from their existing durable events in one history query."""
    events = await db.scalars(
        sa.select(TaskQaEvent)
        .where(
            TaskQaEvent.session_id == session_id,
            TaskQaEvent.kind == "failed",
            TaskQaEvent.turn_id.is_not(None),
        )
        .order_by(TaskQaEvent.sequence)
    )
    return {
        event.turn_id: terminal_error(event.payload)
        for event in events
        if event.turn_id is not None
    }


async def accept_runtime_event(
    db: AsyncSession, row: TaskQaSession, event: QaRuntimeEvent
) -> None:
    """Apply each runtime event once, rejecting turns outside the active session."""
    if await db.scalar(
        sa.select(TaskQaEvent.sequence).where(
            TaskQaEvent.session_id == row.session_id,
            TaskQaEvent.event_id == event.event_id,
        )
    ):
        return
    turn = await db.get(TaskQaTurn, event.turn_id) if event.turn_id else None
    if event.turn_id and (
        turn is None or turn.session_id != row.session_id or turn.status != "running"
    ):
        raise HTTPException(409, "This turn is no longer running")
    if event.kind == "text" and turn is not None:
        turn.answer += str(event.payload.get("text", ""))
    elif event.kind in ("completed", "failed", "interrupted") and turn is not None:
        turn.status = event.kind
        if event.kind == "failed":
            event.payload = {**event.payload, "error": terminal_error(event.payload)}
        if event.payload.get("usage"):
            turn.usage = event.payload["usage"]
    elif event.kind == "checkpoint":
        row.thread_id = event.payload["thread_id"]
        row.checkpoint_digest = event.payload["digest"]
        row.artifacts = event.payload.get("artifacts", [])
        row.token_totals = event.payload.get("token_totals", {})
    elif event.kind == "idle":
        pending = await db.scalar(
            sa.select(TaskQaTurn.turn_id).where(
                TaskQaTurn.session_id == row.session_id,
                TaskQaTurn.status.in_(ACTIVE_TURNS),
            )
        )
        row.status = "queued" if pending else "idle"
        row.token_hash = None
    await append_event(
        db,
        row,
        event.kind,
        event.payload,
        turn_id=event.turn_id,
        event_id=event.event_id,
    )
