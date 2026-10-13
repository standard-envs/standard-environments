"""Durable Task QA conversation state and source authorization."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus, PluginLaunch
from ge_api.db.tables import (
    Analysis,
    JobSubmission,
    PluginSettings,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    Task,
    UserCredential,
)
from ge_api.db.tables.task_qa import TaskQaEvent, TaskQaSession, TaskQaTurn
from ge_api.services.analyses import analysis_facts
from ge_api.services.credentials import credential_health
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.plugin_runs import load, parties_active
from ge_api.services.run_groups import can_read_run_group, read_run_group
from ge_api.services.visibility import visible_to
from ge_api.task_qa_schemas import QaContext, QaCreate, QaMessage, QaRuntimeEvent
from ge_core.conversation import CONVERSATION_HARNESSES
from ge_core.models.credential import RUNNABLE_HEALTH
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

PLUGIN = "task-qa"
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
    return {name: context.get(name, []) for name in QaContext.model_fields}


async def authorize_context(
    db: AsyncSession,
    principal: Principal,
    benchmark_id: UUID | None,
    context: dict[str, Any],
) -> dict[str, Any]:
    """Resolve selected sources and freeze report identities without widening scope."""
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
    jobs_by_group = {}
    group_snapshots = {}
    for group_id in group_ids:
        group = await db.get(RunGroup, group_id)
        if not can_read_run_group(group, principal) or (
            benchmark_id is not None and group.custom_benchmark_id != benchmark_id
        ):
            raise HTTPException(404, "A selected run is unavailable in this workspace")
        selected = sa.union(
            sa.select(RunGroupJob.job_id).where(RunGroupJob.group_id == group_id),
            sa.select(RunGroupAttemptExecution.job_id).where(
                RunGroupAttemptExecution.group_id == group_id
            ),
        )
        job_ids = set(await db.scalars(selected))
        frozen = context.get("jobs_by_group", {}).get(str(group_id))
        if frozen is not None:
            frozen_ids = {UUID(value) for value in frozen}
            if not frozen_ids.issubset(job_ids):
                raise HTTPException(404, "A selected execution is no longer available")
            job_ids = frozen_ids
        jobs = list(
            await db.scalars(
                sa.select(JobSubmission).where(JobSubmission.job_id.in_(job_ids))
            )
        )
        jobs_by_group[str(group_id)] = sorted(map(str, job_ids))
        snapshot = context.get("group_snapshots", {}).get(str(group_id))
        group_snapshots[str(group_id)] = snapshot or (
            await read_run_group(db, group_id, principal)
        ).model_dump(mode="json")
        if not jobs or any(job.status not in TERMINAL_JOBS for job in jobs):
            raise HTTPException(
                409, "Select completed runs; failed and cancelled runs are supported"
            )
        if benchmark_id is None and any(job.task_id not in task_ids for job in jobs):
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
            job.task_id not in task_ids
            or (not principal.is_admin and job.submitted_by != principal.user_id)
            for job in jobs
        ):
            raise HTTPException(404, "A selected task run is unavailable")
        if any(job.status not in TERMINAL_JOBS for job in jobs):
            raise HTTPException(409, "Select completed task runs")
    analysis_ids = [UUID(value) for value in context.get("analysis_ids", [])]
    manifests = {}
    for analysis_id in analysis_ids:
        analysis = await db.get(Analysis, analysis_id)
        if analysis is None or analysis.status != AnalysisStatus.READY:
            raise HTTPException(404, "A selected analysis is unavailable")
        facts = await analysis_facts(db, [analysis], principal)
        if analysis_id not in facts.readable or analysis.group_id not in group_ids:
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
        "analysis_manifests": manifests,
        "jobs_by_group": jobs_by_group,
        "group_snapshots": group_snapshots,
    }


async def runtime_allowed(
    db: AsyncSession, row: TaskQaSession, principal: Principal
) -> None:
    """Revocation stops queued and resumed work without changing its frozen model."""
    settings = await db.get(PluginSettings, PLUGIN)
    credential = (
        await db.get(UserCredential, row.credential_id) if row.credential_id else None
    )
    if (
        not principal.is_admin
        or settings is None
        or settings.launch == PluginLaunch.OFF
    ):
        raise HTTPException(403, "Task QA is disabled or restricted to admins")
    if (
        credential is None
        or settings.credential_id != row.credential_id
        or credential_health(credential) not in RUNNABLE_HEALTH
    ):
        raise HTTPException(409, "The Task QA credential is no longer available")
    if not await parties_active(db, row.owner_id, credential.user_id):
        raise HTTPException(
            403, "The conversation owner or credential owner is inactive"
        )


async def session_for(
    db: AsyncSession, principal: Principal, session_id: UUID, *, lock: bool = False
) -> TaskQaSession:
    """Check conversation ownership and all retained source scopes before reading."""
    row = await db.get(TaskQaSession, session_id, with_for_update=lock)
    if row is None or (row.owner_id != principal.user_id and not principal.is_admin):
        raise HTTPException(404, "Task QA conversation not found")
    await authorize_context(db, principal, row.benchmark_id, row.context)
    checked = {json.dumps(row.context, sort_keys=True)}
    for context in await db.scalars(
        sa.select(TaskQaTurn.context).where(TaskQaTurn.session_id == session_id)
    ):
        key = json.dumps(context, sort_keys=True)
        if key not in checked:
            await authorize_context(db, principal, row.benchmark_id, context)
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
    return event


async def create_session(
    db: AsyncSession, principal: Principal, request: QaCreate
) -> TaskQaSession:
    """Freeze the admin's plugin pick when starting a private conversation."""
    settings = await db.get(PluginSettings, PLUGIN)
    if (
        settings is None
        or not settings.model
        or not settings.credential_id
        or settings.agent not in CONVERSATION_HARNESSES
    ):
        raise HTTPException(
            409, "Configure a supported Task QA harness in Settings → Plugins first"
        )
    found = load(PLUGIN)
    row = TaskQaSession(
        owner_id=principal.user_id,
        benchmark_id=request.benchmark_id,
        title=request.title,
        context=await authorize_context(
            db, principal, request.benchmark_id, request.context.model_dump(mode="json")
        ),
        plugin_version=found.version,
        skill_text=found.skill_entry.read_text(),
        agent=settings.agent,
        model=settings.picked_model or settings.model,
        effort=settings.agent_options.get("reasoning_effort"),
        credential_id=settings.credential_id,
    )
    await runtime_allowed(db, row, principal)
    db.add(row)
    await db.flush()
    return row


async def submit_message(
    db: AsyncSession, principal: Principal, row: TaskQaSession, request: QaMessage
) -> TaskQaTurn:
    """Queue exactly one turn, preserving the evidence revision the sender saw."""
    existing = await db.scalar(
        sa.select(TaskQaTurn).where(
            TaskQaTurn.session_id == row.session_id,
            TaskQaTurn.request_id == request.request_id,
        )
    )
    if existing is not None:
        if (
            existing.message != request.message
            or existing.context_revision != request.context_revision
        ):
            raise HTTPException(
                409, "This message ID was already used for different content"
            )
        return existing
    await runtime_allowed(db, row, principal)
    if row.context_revision != request.context_revision:
        raise HTTPException(409, "Evidence selection changed; review it before sending")
    if await db.scalar(
        sa.select(TaskQaTurn.turn_id).where(
            TaskQaTurn.session_id == row.session_id, TaskQaTurn.status.in_(ACTIVE_TURNS)
        )
    ):
        raise HTTPException(409, "Wait for the current turn or stop it before sending")
    context = await authorize_context(db, principal, row.benchmark_id, row.context)
    if not context.get("task_ids") and not context.get("group_ids"):
        raise HTTPException(422, "Select tasks or completed runs before asking Task QA")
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
        context=context,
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
