"""Private Task QA sessions and the capability-authenticated runtime broker."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from time import monotonic
from typing import Annotated, Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute

from ge_api.db.session import get_sessionmaker
from ge_api.db.tables.task_qa import (
    TaskQaEvent,
    TaskQaProposal,
    TaskQaSession,
    TaskQaTurn,
)
from ge_api.deps import (
    Admin,
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    ModelCatalogs,
    OptionalGithub,
    Storage,
    UploadSlot,
)
from ge_api.plugin_inputs import run_reads
from ge_api.refinement_schemas import (
    RefinementCreate,
    RefinementDecision,
    RefinementExperiment,
    SkillReset,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.task_qa import (
    ACTIVE_TURNS,
    accept_runtime_event,
    append_event,
    authorize_context,
    broker_session,
    create_session,
    existing_message,
    failed_turn_errors,
    owned_session,
    runtime_allowed,
    selected_context,
    session_for,
    submit_message,
    validate_execution_capacity,
)
from ge_api.services.task_qa_tools import QaTools
from ge_api.services.task_tree import TaskTreeError, read_manifest_file
from ge_api.task_qa_schemas import (
    QaAnalyzeSelection,
    QaContextUpdate,
    QaCreate,
    QaEvidenceChoices,
    QaFeedback,
    QaMessage,
    QaRuntimeEvent,
    QaToolCall,
)
from ge_api.workspace_errors import WORKSPACE_FAILURES, workspace_error
from ge_core.conversation_tools import PROMPT_TOOLS
from ge_core.layer_manifest import LayerEntry
from ge_core.scrubber import scrub


class QaRoute(APIRoute):
    """Translate workspace refusals consistently across conversation operations."""

    def get_route_handler(self):
        """The prompt service uses the same errors inside and outside chat."""
        handler = super().get_route_handler()

        async def handle(request: Request):
            """Expose only the existing workspace error contract to the caller."""
            try:
                return await handler(request)
            except WORKSPACE_FAILURES as exc:
                raise workspace_error(exc) from exc

        return handle


router = APIRouter(prefix="/task-qa", tags=["task-qa"], route_class=QaRoute)


def _session(row: TaskQaSession) -> dict[str, Any]:
    """Expose conversation state without broker capabilities or credential
    identifiers."""
    return {
        name: getattr(row, name)
        for name in (
            "session_id",
            "benchmark_id",
            "title",
            "context",
            "context_revision",
            "plugin_version",
            "agent",
            "model",
            "effort",
            "status",
            "error",
            "created_at",
            "updated_at",
        )
    }


def _turn(row: TaskQaTurn, error: str | None = None) -> dict[str, Any]:
    """Expose the exact question, answer, scope, usage and retrieval evidence."""
    result = {
        name: getattr(row, name)
        for name in (
            "turn_id",
            "request_id",
            "message",
            "context_revision",
            "context",
            "status",
            "answer",
            "usage",
            "evidence",
            "feedback",
            "created_at",
        )
    }
    result["error"] = error if row.status == "failed" else None
    return result


def _event(row: TaskQaEvent) -> dict[str, Any]:
    """A stable sequence drives both initial history and stream reconnection."""
    return {
        name: getattr(row, name)
        for name in ("sequence", "turn_id", "kind", "payload", "created_at")
    }


def _proposal(row: TaskQaProposal) -> dict[str, Any]:
    """Return the reviewable candidate and any approved experiment receipts."""
    return {
        name: getattr(row, name)
        for name in (
            "proposal_id",
            "turn_id",
            "rationale",
            "changes",
            "status",
            "experiment",
            "result",
            "approved_at",
        )
    }


@router.get(
    "/benchmarks/{benchmark_id}/evidence-choices", response_model=QaEvidenceChoices
)
async def benchmark_evidence_choices(
    benchmark_id: UUID,
    principal: Admin,
    db: DbSession,
) -> dict[str, Any]:
    """Read saved comparison choices and retained failures without launching work."""
    from ge_api.services.task_qa_choices import evidence_choices

    return await evidence_choices(db, principal, benchmark_id)


@router.post("/benchmarks/{benchmark_id}/analyze-context")
async def preview_analyze_context(
    benchmark_id: UUID,
    body: QaAnalyzeSelection,
    principal: Admin,
    db: DbSession,
) -> dict[str, Any]:
    """Preview exact Analyze evidence without changing a chat or running compute."""
    from ge_api.services.task_qa_analyze import analyze_context

    context = await analyze_context(db, principal, benchmark_id, body)
    await validate_execution_capacity(db, context, principal)
    frozen = await authorize_context(db, principal, benchmark_id, context)
    return selected_context(frozen)


@router.get("/sessions")
async def list_sessions(
    principal: CurrentUser,
    db: DbSession,
    benchmark_id: UUID | None = None,
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """List the creator's own conversation titles within the current workspace."""
    rows = list(
        await db.scalars(
            sa.select(TaskQaSession)
            .where(
                TaskQaSession.owner_id == principal.user_id,
                TaskQaSession.benchmark_id == benchmark_id,
            )
            .order_by(TaskQaSession.updated_at.desc(), TaskQaSession.session_id)
            .offset(offset)
            .limit(51)
        )
    )
    return {
        "items": [
            {"session_id": row.session_id, "title": row.title} for row in rows[:50]
        ],
        "next_offset": offset + 50 if len(rows) > 50 else None,
    }


@router.post("/sessions", status_code=201)
async def start_session(
    body: QaCreate,
    principal: Admin,
    db: DbSession,
    github: OptionalGithub,
    storage: Storage,
) -> dict[str, Any]:
    """Start a conversation without launching compute until its first message."""
    from ge_api.services.task_qa_proposals import (
        prepare_prompt_discovery,
        prompt_context,
    )

    await validate_execution_capacity(
        db, body.context.model_dump(mode="json"), principal
    )
    context = await authorize_context(
        db, principal, body.benchmark_id, body.context.model_dump(mode="json")
    )
    candidate = TaskQaSession(benchmark_id=body.benchmark_id)
    discovery = await prepare_prompt_discovery(
        db,
        storage,
        principal,
        github,
        candidate,
        context,
        mode="update" if context.get("editable_paths") else "snapshot",
    )
    projected = await prompt_context(
        db,
        storage,
        principal,
        github,
        candidate,
        context,
        mode="update" if context.get("editable_paths") else "snapshot",
        discovery=discovery,
    )
    row = await create_session(db, principal, body)
    row.context = {
        **row.context,
        "editable_paths": projected["editable_paths"],
        "prompt_selection": projected.get("prompt_selection"),
    }
    await db.commit()
    return _session(row)


@router.get("/sessions/{session_id}")
async def read_session(
    session_id: UUID,
    principal: CurrentUser,
    db: DbSession,
    github: OptionalGithub,
    storage: Storage,
) -> dict[str, Any]:
    """Restore a conversation after navigation, reconnect or runtime shutdown."""
    from ge_api.services.task_qa_proposals import (
        prepare_prompt_discovery,
        prompt_context,
    )

    row = await owned_session(db, principal, session_id)
    projected_revision = row.context_revision
    prompt_selection_error = None
    projected = None
    try:
        discovery = await prepare_prompt_discovery(
            db, storage, principal, github, row, row.context, mode="read"
        )
        async with db.begin_nested():
            projected = await prompt_context(
                db,
                storage,
                principal,
                github,
                row,
                row.context,
                mode="read",
                discovery=discovery,
            )
    except WORKSPACE_FAILURES as exc:
        prompt_selection_error = str(workspace_error(exc).detail)
    except HTTPException as exc:
        prompt_selection_error = str(exc.detail)
    # Finish workspace synchronization before taking the conversation lock.
    await db.commit()
    # This existing lock protects the history/cursor read against broker appends.
    # It starts after remote prompt IO, which does not hold the session lock.
    refreshed = await db.get(
        TaskQaSession, session_id, with_for_update=True, populate_existing=True
    )
    if refreshed is None:
        raise HTTPException(404, "Task QA conversation not found")
    row = await session_for(db, principal, session_id)
    context = row.context
    if (
        projected is not None
        and projected.get("prompt_selection") is not None
        and row.context_revision == projected_revision
    ):
        context = {
            **context,
            "editable_paths": projected["editable_paths"],
            "prompt_selection": projected["prompt_selection"],
        }
    turns = await db.scalars(
        sa.select(TaskQaTurn)
        .where(TaskQaTurn.session_id == session_id)
        .order_by(TaskQaTurn.created_at, TaskQaTurn.turn_id)
    )
    proposals = await db.scalars(
        sa.select(TaskQaProposal)
        .where(TaskQaProposal.session_id == session_id)
        .order_by(TaskQaProposal.created_at)
    )
    errors = await failed_turn_errors(db, session_id)
    return {
        **_session(row),
        "context": context,
        "prompt_selection_error": prompt_selection_error,
        "turns": [_turn(turn, errors.get(turn.turn_id)) for turn in turns],
        "proposals": [
            _proposal(proposal)
            for proposal in proposals
            if not proposal.result.get("refinement_id")
        ],
        "cursor": row.next_sequence - 1,
        "artifacts": row.artifacts,
    }


@router.put("/sessions/{session_id}/context")
async def update_context(
    session_id: UUID,
    body: QaContextUpdate,
    principal: Admin,
    db: DbSession,
    github: OptionalGithub,
    storage: Storage,
) -> dict[str, Any]:
    """Explicit selection changes affect future turns, never an in-flight question."""
    from ge_api.services.task_qa_analyze import (
        freeze_analyze_context,
        retain_analyze_snapshot,
    )
    from ge_api.services.task_qa_proposals import (
        prepare_prompt_discovery,
        prompt_context,
    )

    row = await owned_session(db, principal, session_id)
    await validate_execution_capacity(
        db, body.context.model_dump(mode="json"), principal
    )
    if row.context_revision != body.expected_revision:
        raise HTTPException(409, "Evidence selection changed in another tab")
    requested = retain_analyze_snapshot(
        body.context.model_dump(mode="json"), row.context
    )
    requested = await freeze_analyze_context(db, principal, row.benchmark_id, requested)
    requested = await authorize_context(db, principal, row.benchmark_id, requested)
    discovery = await prepare_prompt_discovery(
        db, storage, principal, github, row, requested, mode="update"
    )
    # Refresh under the lock so an intervening update replaces the identity-map row.
    await db.refresh(row, with_for_update=True)
    row = await session_for(db, principal, session_id)
    if row.context_revision != body.expected_revision:
        raise HTTPException(409, "Evidence selection changed in another tab")
    if await db.scalar(
        sa.select(TaskQaTurn.turn_id).where(
            TaskQaTurn.session_id == session_id, TaskQaTurn.status.in_(ACTIVE_TURNS)
        )
    ):
        raise HTTPException(409, "Wait for the active turn before changing evidence")
    context = await authorize_context(db, principal, row.benchmark_id, requested)
    await validate_execution_capacity(db, context, principal)
    context = await prompt_context(
        db,
        storage,
        principal,
        github,
        row,
        context,
        mode="update",
        discovery=discovery,
    )
    row.context, row.context_revision = context, row.context_revision + 1
    await append_event(
        db, row, "context", {"revision": row.context_revision, "context": context}
    )
    return _session(row)


@router.post("/sessions/{session_id}/messages")
async def send_message(
    session_id: UUID,
    body: QaMessage,
    principal: Admin,
    db: DbSession,
    github: OptionalGithub,
    storage: Storage,
) -> dict[str, Any]:
    """Queue an idempotent turn for the deployment's durable dispatcher."""
    from ge_api.services.task_qa_proposals import (
        prepare_prompt_discovery,
        prompt_context,
    )

    row = await session_for(db, principal, session_id)
    existing = await existing_message(db, row, body)
    if existing is not None:
        return _turn(existing)
    discovery = await prepare_prompt_discovery(
        db,
        storage,
        principal,
        github,
        row,
        row.context,
        mode="snapshot",
    )
    refreshed = await db.get(
        TaskQaSession, session_id, with_for_update=True, populate_existing=True
    )
    if refreshed is None:
        raise HTTPException(404, "Task QA conversation not found")
    row = await session_for(db, principal, session_id)
    existing = await existing_message(db, row, body)
    if existing is not None:
        return _turn(existing)
    context = await prompt_context(
        db,
        storage,
        principal,
        github,
        row,
        row.context,
        mode="snapshot",
        discovery=discovery,
    )
    return _turn(await submit_message(db, principal, row, body, context=context))


@router.post("/sessions/{session_id}/interrupt")
async def interrupt(
    session_id: UUID, principal: Admin, db: DbSession
) -> dict[str, Any]:
    """Stop only this conversation's active turn; evaluations have separate controls."""
    # The short read lock keeps the restored answers and SSE cursor consistent.
    row = await session_for(db, principal, session_id, lock=True)
    turns = await db.scalars(
        sa.select(TaskQaTurn).where(
            TaskQaTurn.session_id == session_id, TaskQaTurn.status.in_(ACTIVE_TURNS)
        )
    )
    for turn in turns:
        turn.interrupt_requested = True
        if turn.status == "queued":
            turn.status = "interrupted"
            await append_event(db, row, "interrupted", {}, turn_id=turn.turn_id)
    if row.status in ("queued", "starting"):
        row.status, row.token_hash = "idle", None
    return {"requested": True}


@router.put("/sessions/{session_id}/turns/{turn_id}/feedback")
async def feedback(
    session_id: UUID,
    turn_id: UUID,
    body: QaFeedback,
    principal: CurrentUser,
    db: DbSession,
) -> dict[str, Any]:
    """Retain explicit feedback for later conversation evaluation and curation."""
    await session_for(db, principal, session_id)
    turn = await db.get(TaskQaTurn, turn_id)
    if turn is None or turn.session_id != session_id:
        raise HTTPException(404, "Turn not found")
    turn.feedback = body.value
    return _turn(turn, (await failed_turn_errors(db, session_id)).get(turn_id))


@router.get("/sessions/{session_id}/stream")
async def stream(
    session_id: UUID,
    request: Request,
    principal: CurrentUser,
    after: int = Query(0, ge=0),
    last_event_id: Annotated[str | None, Header()] = None,
) -> StreamingResponse:
    """Replay ordered events, releasing database sessions between stream ticks."""
    factory = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    try:
        cursor = max(after, int(last_event_id or 0))
    except ValueError as exc:
        raise HTTPException(422, "Invalid event cursor") from exc
    async with factory() as db:
        await session_for(db, principal, session_id)

    async def frames() -> AsyncIterator[str]:
        """Reauthorize the viewer on every batch and resume from the last sequence."""
        nonlocal cursor
        last_authorized = monotonic()
        while not await request.is_disconnected():
            async with factory() as db:
                rows = list(
                    await db.scalars(
                        sa.select(TaskQaEvent)
                        .where(
                            TaskQaEvent.session_id == session_id,
                            TaskQaEvent.sequence > cursor,
                        )
                        .order_by(TaskQaEvent.sequence)
                        .limit(200)
                    )
                )
                if rows or monotonic() - last_authorized >= 15:
                    current = await DatabasePrincipalRepository.read_principal(
                        db, principal.user_id
                    )
                    if current is None:
                        yield "event: unavailable\ndata: {}\n\n"
                        return
                    try:
                        await session_for(db, current, session_id)
                    except HTTPException:
                        yield "event: unavailable\ndata: {}\n\n"
                        return
                    last_authorized = monotonic()
            for event in rows:
                cursor = event.sequence
                payload = json.dumps(jsonable_encoder(_event(event)))
                yield f"id: {cursor}\ndata: {payload}\n\n"
            if not rows:
                yield ": heartbeat\n\n"
                await asyncio.sleep(1)

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/sessions/{session_id}/export")
async def export(
    session_id: UUID,
    principal: CurrentUser,
    db: DbSession,
    github: OptionalGithub,
    storage: Storage,
) -> dict[str, Any]:
    """Export provenance and feedback without enrolling any conversation in training."""
    return {
        "schema": "ge.task-qa.export.v1",
        "conversation": await read_session(session_id, principal, db, github, storage),
    }


@router.post("/runtime/{session_id}/{generation}/next")
async def runtime_next(
    session_id: UUID,
    generation: int,
    db: DbSession,
    x_qa_capability: Annotated[str, Header()],
) -> dict[str, Any]:
    """Claim one queued turn or return the active turn's interrupt flag."""
    row = await broker_session(db, session_id, generation, x_qa_capability)
    principal = await DatabasePrincipalRepository.read_principal(db, row.owner_id)
    if principal is None:
        raise HTTPException(403, "Conversation owner is inactive")
    await runtime_allowed(db, row, principal)
    row.status = "running"
    turn = await db.scalar(
        sa.select(TaskQaTurn)
        .where(TaskQaTurn.session_id == session_id, TaskQaTurn.status.in_(ACTIVE_TURNS))
        .order_by(TaskQaTurn.created_at)
        .limit(1)
    )
    if turn is None:
        return {"command": "idle"}
    await session_for(db, principal, session_id)
    if turn.status == "running":
        return {
            "command": "interrupt" if turn.interrupt_requested else "turn",
            "turn_id": turn.turn_id,
            "message": turn.message,
            "context": selected_context(turn.context),
            "effort": row.effort,
        }
    turn.status = "running"
    await append_event(db, row, "started", {}, turn_id=turn.turn_id)
    return {
        "command": "turn",
        "turn_id": turn.turn_id,
        "message": turn.message,
        "context": selected_context(turn.context),
        "effort": row.effort,
    }


@router.post("/runtime/{session_id}/{generation}/events")
async def runtime_event(
    session_id: UUID,
    generation: int,
    body: QaRuntimeEvent,
    db: DbSession,
    x_qa_capability: Annotated[str, Header()],
) -> dict[str, bool]:
    """Accept masked events only from the fenced session container."""
    row = await broker_session(db, session_id, generation, x_qa_capability)
    await accept_runtime_event(db, row, body)
    return {"accepted": True}


@router.post("/runtime/{session_id}/{generation}/tools")
async def runtime_tool(
    session_id: UUID,
    generation: int,
    body: QaToolCall,
    db: DbSession,
    services: CoreServices,
    config: ApiConfig,
    github: OptionalGithub,
    x_qa_capability: Annotated[str, Header()],
) -> Any:
    """A container capability grants only this active turn's registered tool set."""
    writes_proposal = body.name == "prepare_proposal"
    row = await broker_session(
        db, session_id, generation, x_qa_capability, lock=writes_proposal
    )
    principal = await DatabasePrincipalRepository.read_principal(db, row.owner_id)
    if principal is None:
        raise HTTPException(403, "Conversation owner is inactive")
    await runtime_allowed(db, row, principal)
    await session_for(db, principal, session_id)
    turn = await db.get(TaskQaTurn, body.turn_id)
    _active_tool_turn(turn, session_id)
    assert turn is not None
    if not writes_proposal:
        db.expunge(turn)
    try:
        if body.name in PROMPT_TOOLS:
            from ge_api.services.task_qa_proposals import prompt_tool

            result = await prompt_tool(
                db,
                services.storage,
                principal,
                github,
                row,
                turn,
                body.name,
                body.arguments,
            )
        else:
            tools = QaTools(db, principal, row, turn, run_reads(services, config))
            result = await tools.call(body.name, body.arguments)
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(422, "Invalid evidence tool arguments") from exc
    if not writes_proposal:
        # Reads hold no session lock during storage I/O; fence again before returning.
        row = await broker_session(db, session_id, generation, x_qa_capability)
        await runtime_allowed(db, row, principal)
        current = await db.get(TaskQaTurn, body.turn_id, populate_existing=True)
        _active_tool_turn(current, session_id)
        assert current is not None
        current.evidence = current.evidence + [
            source for source in turn.evidence if source not in current.evidence
        ]
    return result


def _active_tool_turn(turn: TaskQaTurn | None, session_id: UUID) -> None:
    """Reject a tool result after Stop, completion or a foreign turn selection."""
    if (
        turn is None
        or turn.session_id != session_id
        or turn.status != "running"
        or turn.interrupt_requested
    ):
        raise HTTPException(409, "Turn is no longer active")


@router.get("/sessions/{session_id}/prompts")
async def prompts(
    session_id: UUID,
    principal: Admin,
    db: DbSession,
    storage: Storage,
    github: OptionalGithub,
) -> list[dict[str, Any]]:
    """List eligible prompt files for explicit selection by the user."""
    from ge_api.services.task_qa_proposals import editable_prompts

    row = await session_for(db, principal, session_id)
    return await editable_prompts(db, storage, principal, github, row, row.context)


@router.post("/sessions/{session_id}/proposals/{proposal_id}/approve")
async def approve(
    session_id: UUID,
    proposal_id: UUID,
    principal: Admin,
    db: DbSession,
    storage: Storage,
    github: OptionalGithub,
) -> dict[str, Any]:
    """Approve exactly the displayed candidate, rejecting stale prompt bytes."""
    from ge_api.services.task_qa_approval import approval_state, prepare_approval_inputs
    from ge_api.services.task_qa_proposals import approve_proposal

    row = await session_for(db, principal, session_id)
    proposal = await db.get(TaskQaProposal, proposal_id)
    if proposal is None or proposal.session_id != session_id:
        raise HTTPException(404, "Proposal not found")
    if proposal.status == "approved":
        return _proposal(proposal)
    if proposal.status != "proposed":
        raise HTTPException(409, "This proposal is no longer awaiting approval")
    inputs = await prepare_approval_inputs(
        db, storage, principal, github, row, proposal
    )
    locked = await db.get(
        TaskQaSession, session_id, populate_existing=True, with_for_update=True
    )
    if locked is None:
        raise HTTPException(404, "Task QA conversation not found")
    row = await session_for(db, principal, session_id)
    proposal = await db.get(
        TaskQaProposal, proposal_id, populate_existing=True, with_for_update=True
    )
    if proposal is None or proposal.session_id != session_id:
        raise HTTPException(404, "Proposal not found")
    if proposal.status == "approved":
        return _proposal(proposal)
    if approval_state(row, proposal) != inputs.state:
        raise HTTPException(
            409, "Conversation or proposal changed; reload before approval"
        )
    await approve_proposal(
        db,
        storage,
        principal,
        github,
        row,
        proposal,
        discovery=inputs.discovery,
        prepared=inputs.prepared,
        committed_blobs=inputs.committed_blobs,
    )
    return _proposal(proposal)


@router.post("/sessions/{session_id}/proposals/{proposal_id}/experiment")
async def experiment(
    session_id: UUID,
    proposal_id: UUID,
    principal: Admin,
    db: DbSession,
    services: CoreServices,
    github: OptionalGithub,
) -> dict[str, Any]:
    """Freeze prompt revisions before the user configures and approves a comparison."""
    from ge_api.services.task_qa_proposals import prepare_experiment

    row = await session_for(db, principal, session_id, lock=True)
    proposal = await db.get(TaskQaProposal, proposal_id)
    if proposal is None or proposal.session_id != session_id:
        raise HTTPException(404, "Proposal not found")
    return await prepare_experiment(
        db,
        services.storage,
        principal,
        github,
        row,
        proposal,
        services.settings.identity.api_key_prefix,
    )


@router.get("/sessions/{session_id}/task-runs")
async def task_runs(
    session_id: UUID, principal: Admin, db: DbSession, offset: int = Query(0, ge=0)
) -> dict[str, Any]:
    """Page through completed runs of the explicitly selected My Tasks."""
    from ge_api.db.tables import JobSubmission
    from ge_api.services.task_qa import TERMINAL_JOBS
    from ge_api.services.visibility import job_evidence_allowed

    row = await session_for(db, principal, session_id)
    ids = [UUID(value) for value in row.context.get("task_ids", [])]
    jobs = list(
        await db.scalars(
            sa.select(JobSubmission)
            .where(
                JobSubmission.task_id.in_(ids),
                JobSubmission.status.in_(TERMINAL_JOBS),
                job_evidence_allowed(principal),
            )
            .order_by(JobSubmission.submitted_at.desc(), JobSubmission.job_id)
            .offset(offset)
            .limit(51)
        )
    )
    return {
        "items": [
            {
                "job_id": str(job.job_id),
                "task_id": str(job.task_id),
                "status": job.status,
                "created_at": job.submitted_at,
            }
            for job in jobs[:50]
        ],
        "next_offset": offset + 50 if len(jobs) > 50 else None,
    }


@router.get("/sessions/{session_id}/artifacts/{index}")
async def artifact(
    session_id: UUID,
    index: int,
    principal: CurrentUser,
    db: DbSession,
    storage: Storage,
) -> StreamingResponse:
    """Download an authorized masked native trace or Harbor ATIF conversion."""
    row = await session_for(db, principal, session_id)
    if index < 0 or index >= len(row.artifacts):
        raise HTTPException(404, "Conversation artifact not found")
    item = row.artifacts[index]
    reader = storage.open_reader(item["digest"], expected_size=item["size_bytes"])

    async def chunks() -> AsyncIterator[bytes]:
        """Stream retained bytes with bounded memory and close on disconnect."""
        try:
            while chunk := await asyncio.to_thread(reader.read, 65536):
                yield chunk
        finally:
            reader.close()

    suffix = "json" if item["format"] == "atif" else "jsonl"
    return StreamingResponse(
        chunks(),
        media_type="application/json" if suffix == "json" else "application/x-ndjson",
        headers={
            "Content-Disposition": (
                f'attachment; filename="task-qa-{session_id}-{index}.{suffix}"'
            ),
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/sessions/{session_id}/turns/{turn_id}/sources/{source_id}")
async def read_cited_source(
    session_id: UUID,
    turn_id: UUID,
    source_id: str,
    principal: CurrentUser,
    db: DbSession,
    services: CoreServices,
    config: ApiConfig,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Any:
    """Read a cited file from its frozen turn source without opening a mutable draft."""
    row = await session_for(db, principal, session_id)
    turn = await db.get(TaskQaTurn, turn_id)
    if turn is None or turn.session_id != row.session_id:
        raise HTTPException(404, "Conversation source not found")
    source = next(
        (item for item in turn.evidence if item.get("source_id") == source_id), None
    )
    if source is None:
        raise HTTPException(404, "Conversation source not found")
    if source.get("namespace") == "prompt_snapshot":
        if source["path"] not in turn.context.get("editable_paths", []):
            raise HTTPException(404, "Conversation source not found")
        try:
            value = await read_manifest_file(
                services.storage,
                (
                    LayerEntry(
                        source["path"],
                        source["digest"],
                        source["size_bytes"],
                        mode=0o644,
                    ),
                ),
                source["path"],
                subject="prompt snapshot",
            )
        except TaskTreeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return QaTools.text_window(scrub(value.content), {"offset": offset}, source)
    db.expunge(turn)
    result = await QaTools(db, principal, row, turn, run_reads(services, config)).call(
        "task_file",
        {
            "task_id": source["task_id"],
            "job_id": source["job_id"],
            "path": source["path"],
            "source": source["namespace"],
            "offset": offset,
        },
    )
    if result["source"]["source_id"] != source_id:
        raise HTTPException(
            409, "The cited source no longer matches its retained identity"
        )
    return result


# Refinement routes share conversation authorization; orchestration lives in services.
# CLAUDE.md's size guideline concerns PRs; splitting adds no contract boundary.
@router.get("/sessions/{session_id}/refinement-targets")
async def refinement_targets(
    session_id: UUID,
    principal: CurrentUser,
    db: DbSession,
    github: OptionalGithub,
) -> list[dict[str, Any]]:
    """List existing skill bundles without changing the conversation's evidence."""
    from ge_api.services.skill_refinement import (
        live_refinement_benchmark,
        target_options,
    )

    conversation = await session_for(db, principal, session_id)
    await live_refinement_benchmark(db, conversation.benchmark_id)
    # QaRoute maps repository failures; Refinement displays them even without options.
    return await target_options(
        db,
        principal,
        benchmark_id=conversation.benchmark_id,
        github=github,
    )


@router.get("/sessions/{session_id}/refinements")
async def refinements(
    session_id: UUID,
    principal: CurrentUser,
    db: DbSession,
    storage: Storage,
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=50),
    active_only: bool = False,
) -> list[dict[str, Any]]:
    """Read saved refinement state without collecting or changing candidates."""
    from ge_api.services.skill_refinement import (
        authorized_refinement,
        detailed_record,
        refinement_page_ids,
    )

    await owned_session(db, principal, session_id)
    ids = await refinement_page_ids(
        db, principal, session_id, offset, limit, active_only
    )
    from ge_api.db.tables.skill_refinements import SkillActivation
    from ge_api.services.skill_refinement import owned_refinement

    records: list[dict[str, Any]] = []
    for refinement_id in ids:
        try:
            row = await authorized_refinement(db, principal, refinement_id)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            row = await owned_refinement(db, principal, refinement_id)
            activation = await db.get(
                SkillActivation, (principal.user_id, row.target["key"])
            )
            records.append(
                {
                    "refinement_id": str(row.refinement_id),
                    "status": row.status,
                    "objective": "Evidence unavailable",
                    "target": {},
                    "candidate": {},
                    "feedback": [],
                    "experiment": None,
                    "evaluation": {},
                    "proposal_id": None,
                    "evidence_unavailable": True,
                    "active_refinement_id": str(activation.refinement_id)
                    if activation and activation.refinement_id
                    else None,
                }
            )
            continue
        records.append(await detailed_record(db, storage, principal, row))
    return records


@router.post("/sessions/{session_id}/refinements/refresh")
async def refresh_refinements(
    session_id: UUID,
    principal: CurrentUser,
    db: DbSession,
    storage: Storage,
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=50),
    active_only: bool = False,
) -> list[dict[str, Any]]:
    """Collect completed candidates, committing each revision independently."""
    from ge_api.db.tables.skill_refinements import SkillRefinement
    from ge_api.services.skill_refinement import (
        authorized_refinement,
        collect_candidate,
        refinement_page_ids,
    )

    await owned_session(db, principal, session_id)
    page_ids = await refinement_page_ids(
        db, principal, session_id, offset, limit, active_only
    )
    ids = list(
        await db.scalars(
            sa.select(SkillRefinement.refinement_id).where(
                SkillRefinement.refinement_id.in_(page_ids),
                SkillRefinement.candidate_overlay_id.is_(None),
                SkillRefinement.analysis_id.is_not(None),
                SkillRefinement.status.not_in(
                    ["rejected", "invalid", "no_candidate", "failed", "cancelled"]
                ),
            )
        )
    )
    from ge_api.services.skill_overlays import SkillOverlayNotFound
    from ge_api.services.task_tree import TaskTreeError

    unavailable: set[str] = set()
    for refinement_id in ids:
        try:
            row = await authorized_refinement(db, principal, refinement_id, lock=True)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            await db.rollback()
            continue
        try:
            await collect_candidate(db, storage, principal, row)
        except (TaskTreeError, OSError, SkillOverlayNotFound):
            # CAS reads can recover; rollback partial collection and continue siblings.
            unavailable.add(str(refinement_id))
            await db.rollback()
            continue
        except (ValueError, HTTPException) as exc:
            if isinstance(exc, HTTPException) and exc.status_code not in {
                404,
                409,
                422,
            }:
                raise
            row.status = "invalid"
            row.feedback = [
                *row.feedback,
                {
                    "outcome": str(
                        exc.detail if isinstance(exc, HTTPException) else exc
                    ),
                    "decision": "validation_failed",
                },
            ]
        await db.commit()
    records = await refinements(
        session_id, principal, db, storage, offset, limit, active_only
    )
    for record in records:
        if record["refinement_id"] in unavailable:
            record["artifact_unavailable"] = True
            record["error"] = (
                "Retained refinement artifacts are unavailable; retry refresh."
            )
    return records


@router.post("/sessions/{session_id}/refinements")
async def prepare_refinement(
    session_id: UUID,
    body: RefinementCreate,
    principal: Admin,
    db: DbSession,
    storage: Storage,
    github: OptionalGithub,
    services: CoreServices,
    _slot: UploadSlot,
) -> dict[str, Any]:
    """Freeze a reviewable refinement request without launching paid work."""
    from ge_api.services.skill_refinement import create_refinement, refinement_record

    conversation = await session_for(db, principal, session_id)
    row = await create_refinement(
        db,
        storage,
        principal,
        conversation,
        body,
        github=github,
        key_prefix=services.settings.identity.api_key_prefix,
    )
    return refinement_record(row)


@router.post("/sessions/{session_id}/refinements/{refinement_id}/launch")
async def launch_refinement(
    session_id: UUID,
    refinement_id: UUID,
    principal: Admin,
    db: DbSession,
    services: CoreServices,
    config: ApiConfig,
    catalogs: ModelCatalogs,
) -> dict[str, Any]:
    """Authorize the prepared induction job through the ordinary plugin launcher."""
    from ge_api.analysis_targets import AnalysisTarget
    from ge_api.services.analyses import AnalysisTargetSpec
    from ge_api.services.plugin_runs import PluginRunRefused, launch_plugin_run
    from ge_api.services.skill_refinement import (
        PLUGIN,
        authorized_refinement,
        refinement_record,
        require_refinement_baseline,
    )

    row = await authorized_refinement(
        db, principal, refinement_id, lock=True, activation_lock=True
    )
    if row.session_id != session_id:
        raise HTTPException(404, "Refinement is not in this conversation")
    if row.status not in {"prepared", "queued"}:
        raise HTTPException(409, "Create a revision to run refinement again")
    if row.analysis_id is None:
        await require_refinement_baseline(db, principal, row)
    try:
        analysis = await launch_plugin_run(
            db,
            services,
            config,
            AnalysisTargetSpec(
                kind=AnalysisTarget.REFINEMENT, refinement_id=refinement_id
            ),
            principal,
            PLUGIN,
            catalogs=catalogs,
        )
    except PluginRunRefused as exc:
        raise HTTPException(409, str(exc)) from exc
    row.analysis_id, row.status = analysis.analysis_id, "queued"
    return refinement_record(row, analysis)


@router.post("/sessions/{session_id}/refinements/{refinement_id}/experiment")
async def refinement_experiment(
    session_id: UUID,
    refinement_id: UUID,
    body: RefinementExperiment,
    principal: Admin,
    db: DbSession,
    storage: Storage,
) -> dict[str, Any]:
    """Create frozen overlay arms; the existing launcher authorizes execution."""
    from ge_api.services.skill_refinement import (
        authorized_refinement,
        prepare_comparison,
    )

    row = await authorized_refinement(db, principal, refinement_id, lock=True)
    if row.session_id != session_id:
        raise HTTPException(404, "Refinement is not in this conversation")
    proposal = await prepare_comparison(
        db, storage, principal, row, body.task_ids, body.benchmark_id
    )
    return {"proposal_id": str(proposal.proposal_id), "spec": proposal.experiment}


@router.post("/sessions/{session_id}/refinements/{refinement_id}/decision")
async def refinement_decision(
    session_id: UUID,
    refinement_id: UUID,
    body: RefinementDecision,
    principal: Admin,
    db: DbSession,
    storage: Storage,
    github: OptionalGithub,
    services: CoreServices,
    _slot: UploadSlot,
) -> dict[str, Any]:
    """Authenticated users review candidates before saving drafts or activation."""
    from ge_api.services.skill_refinement import decide, owned_refinement

    row = await owned_refinement(db, principal, refinement_id)
    if row.session_id != session_id:
        raise HTTPException(404, "Refinement is not in this conversation")
    await decide(
        db,
        principal,
        row,
        body,
        storage=storage,
        github=github,
        key_prefix=services.settings.identity.api_key_prefix,
    )
    return {"saved": True, "outcome": row.feedback[-1].get("outcome")}


@router.get("/sessions/{session_id}/refinements/{refinement_id}/evidence")
async def refinement_evidence(
    session_id: UUID,
    refinement_id: UUID,
    source_id: str,
    principal: CurrentUser,
    db: DbSession,
    storage: Storage,
) -> dict[str, Any]:
    """Read an exact retained excerpt cited by a candidate's change rationale."""
    from ge_api.services.skill_refinement import authorized_refinement, source_excerpt

    row = await authorized_refinement(db, principal, refinement_id)
    if row.session_id != session_id:
        raise HTTPException(404, "Refinement evidence not found")
    return await source_excerpt(storage, row, source_id)


@router.get("/skill-activations")
async def skill_activations(
    principal: CurrentUser, db: DbSession
) -> list[dict[str, Any]]:
    """Expose only ownership metadata so revoked evidence never prevents recovery."""
    from ge_api.db.tables.skill_refinements import SkillActivation, SkillRefinement
    from ge_core.run_plugins import PluginManifestError, load_plugins, plugins_root

    root = plugins_root()
    try:
        installed = (
            {found.name: found.version for found in load_plugins(root)} if root else {}
        )
    except PluginManifestError:
        # Registry failure prevents compatibility claims, not ownership-only recovery.
        installed = {}
    rows = await db.execute(
        sa.select(SkillActivation, SkillRefinement)
        .outerjoin(
            SkillRefinement,
            SkillRefinement.refinement_id == SkillActivation.refinement_id,
        )
        .where(SkillActivation.owner_id == principal.user_id)
    )
    return [
        {
            "target_key": activation.target_key,
            "refinement_id": str(activation.refinement_id),
            "compatible": not row.target.get("plugin")
            or installed.get(row.target["plugin"]) == row.target.get("plugin_version"),
        }
        for activation, row in rows
        if activation.refinement_id and row
    ]


@router.post("/skill-activations/reset")
async def reset_skill_activation(
    body: SkillReset, principal: CurrentUser, db: DbSession
) -> dict[str, bool]:
    """Clear an owned pointer even when its source conversation is unavailable."""
    from ge_api.db.tables.skill_refinements import SkillActivation
    from ge_api.services.skill_refinement import owned_refinement

    row = await owned_refinement(
        db,
        principal,
        body.expected_active_id,
        lock=True,
        activation_lock=True,
        allow_archived=True,
    )
    if row.target["key"] != body.target_key:
        raise HTTPException(409, "Active skill changed; refresh before resetting")
    activation = await db.get(
        SkillActivation, (principal.user_id, body.target_key), with_for_update=True
    )
    if activation is None or activation.refinement_id != body.expected_active_id:
        raise HTTPException(409, "Active skill changed; refresh before resetting")
    activation.history = [
        *activation.history,
        {
            "decision": "reset",
            "refinement_id": str(activation.refinement_id),
            "actor": principal.user_id,
        },
    ]
    row.status = "rolled_back"
    row.feedback = [
        *row.feedback,
        {
            "decision": "reset",
            "reason": "",
            "outcome": "Reset to the shipped skill in Settings",
            "actor": principal.user_id,
        },
    ]
    activation.refinement_id = None
    return {"saved": True}
