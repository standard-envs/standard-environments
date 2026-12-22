"""Task QA conversation lifecycle, history and prompt proposal routes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from time import monotonic
from typing import Annotated, Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.encoders import jsonable_encoder
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.session import get_sessionmaker
from ge_api.db.tables.task_qa import (
    BENCHMARK_PICKS,
    PROMPT_PROPOSAL,
    TaskQaEvent,
    TaskQaProposal,
    TaskQaSession,
    TaskQaTurn,
)
from ge_api.deps import (
    CoreServices,
    CurrentUser,
    DbSession,
    ModelCatalogs,
    OptionalGithub,
    Storage,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.live_changes import BATCH_SECONDS, HEARTBEAT_SECONDS
from ge_api.services.task_qa import (
    ACTIVE_TURNS,
    append_event,
    authorize_context,
    chat_allowed,
    conversational_plugin,
    create_session,
    existing_message,
    failed_turn_errors,
    open_session,
    owned_session,
    session_for,
    session_switch,
    submit_message,
    validate_execution_capacity,
)
from ge_api.services.task_qa_commands import (
    command_listener_available,
    command_wakes,
    context_subjects,
)
from ge_api.services.task_qa_wakes import task_qa_wakes
from ge_api.services.worker_wakes import wait_for_change
from ge_api.task_qa_schemas import QaContextUpdate, QaCreate, QaFeedback, QaMessage
from ge_api.workspace_errors import WORKSPACE_FAILURES, workspace_error
from ge_core.conversation_tools import DEFAULT_PLUGIN
from ge_core.ports.identity import Principal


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


router = APIRouter(route_class=QaRoute)
proposals_router = APIRouter(route_class=QaRoute)


async def _chat_user(
    session_id: UUID, principal: CurrentUser, db: DbSession
) -> Principal:
    """The caller, refused when their own conversation's plugin switch keeps them out;
    a conversation that is not theirs is left to the route's own not-found."""
    # Columns only: a later locked read of the row must load it fresh.
    found = (
        await db.execute(
            sa.select(TaskQaSession.owner_id, TaskQaSession.plugin).where(
                TaskQaSession.session_id == session_id
            )
        )
    ).one_or_none()
    if found is not None and found.owner_id == principal.user_id:
        await session_switch(db, found.plugin, principal)
    return principal


async def _task_qa_user(principal: CurrentUser, db: DbSession) -> Principal:
    """The caller, refused when Task QA's launch switch keeps them out."""
    await chat_allowed(db, DEFAULT_PLUGIN, principal)
    return principal


async def _read_only_task_qa_user(principal: CurrentUser, db: DbSession) -> Principal:
    """Open one read-only repeatable snapshot before Task QA authorization."""
    await db.execute(
        sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    )
    return await _task_qa_user(principal, db)


#: A chat's owner acting on it while its plugin's launch switch still lets them in.
ChatUser = Annotated[Principal, Depends(_chat_user)]
#: A caller Task QA's launch switch lets in, for its routes that name no conversation.
TaskQaUser = Annotated[Principal, Depends(_task_qa_user)]
#: A Task QA caller authorized inside a consistent read-only repeatable snapshot.
ReadOnlyTaskQaUser = Annotated[Principal, Depends(_read_only_task_qa_user)]


def _session(row: TaskQaSession) -> dict[str, Any]:
    """Expose conversation state without broker capabilities or credential
    identifiers."""
    return {
        name: getattr(row, name)
        for name in (
            "session_id",
            "plugin",
            "benchmark_id",
            "built_benchmark_id",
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
    """Return a list as shown and built, or a candidate with its experiment receipts."""
    read = {
        name: getattr(row, name)
        for name in ("proposal_id", "turn_id", "kind", "status")
    }
    if row.kind == BENCHMARK_PICKS:
        return {
            **read,
            "picks": row.changes,
            "keep": row.experiment["keep"],
            "benchmark": row.experiment["fields"],
            "build": row.result,
        }
    return {
        **read,
        **{
            name: getattr(row, name)
            for name in ("rationale", "changes", "experiment", "result", "approved_at")
        },
    }


async def _prompt_proposal(
    db: AsyncSession, session_id: UUID, proposal_id: UUID, *, lock: bool = False
) -> TaskQaProposal:
    """The session's prompt candidate; a benchmark list is never approved."""
    proposal = await db.get(
        TaskQaProposal, proposal_id, populate_existing=lock, with_for_update=lock
    )
    if (
        proposal is None
        or proposal.session_id != session_id
        or proposal.kind != PROMPT_PROPOSAL
    ):
        raise HTTPException(404, "Proposal not found")
    return proposal


@router.get("/sessions")
async def list_sessions(
    principal: CurrentUser,
    db: DbSession,
    benchmark_id: UUID | None = None,
    plugin: str = DEFAULT_PLUGIN,
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """List the creator's own conversation titles within the current workspace."""
    rows = list(
        await db.scalars(
            sa.select(TaskQaSession)
            .where(
                TaskQaSession.owner_id == principal.user_id,
                TaskQaSession.benchmark_id == benchmark_id,
                TaskQaSession.plugin == plugin,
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
    principal: CurrentUser,
    db: DbSession,
    github: OptionalGithub,
    storage: Storage,
    services: CoreServices,
    catalogs: ModelCatalogs,
) -> dict[str, Any]:
    """Start a conversation without launching compute until its first message."""
    from ge_api.services.task_qa_proposals import (
        prepare_prompt_discovery,
        prompt_context,
        with_prompt_paths,
    )

    # Review note: starting a chat needs only the switch. A role a tool needs (the
    # builder's build_benchmark needs a contributor) is checked where the tool runs,
    # `runtime_tool` in routers/task_qa.py, against the chat's owner.
    # The switch first: a refused caller starts no evidence work and learns no task.
    allowed = await chat_allowed(db, body.plugin, principal)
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
    )
    projected = await prompt_context(
        db,
        storage,
        principal,
        github,
        candidate,
        context,
        lock=True,
        discovery=discovery,
    )
    row = await create_session(
        db, principal, body, allowed=allowed, services=services, catalogs=catalogs
    )
    row.context = with_prompt_paths(row.context, projected)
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
    from ge_api.services.task_qa_prompt_discovery import repository_benchmark
    from ge_api.services.task_qa_proposals import (
        prepare_prompt_discovery,
        prompt_context,
        with_prompt_paths,
    )

    row = await owned_session(db, principal, session_id)
    projected_revision = row.context_revision
    prompt_selection_error = None
    projected = None
    try:
        discovery = await prepare_prompt_discovery(
            db, storage, principal, github, row, row.context
        )
        async with db.begin_nested():
            projected = await prompt_context(
                db,
                storage,
                principal,
                github,
                row,
                row.context,
                lock=False,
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
        raise HTTPException(404, "Conversation not found")
    row = await session_for(db, principal, session_id)
    context = row.context
    if projected is not None and row.context_revision == projected_revision:
        context = with_prompt_paths(context, projected)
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
    found = conversational_plugin(row.plugin)
    return {
        **_session(row),
        "plugin_title": found.manifest.title,
        "evidence": found.manifest.conversation.evidence,
        "context": context,
        "prompts_tab": await repository_benchmark(db, row) is not None,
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
    principal: ChatUser,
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
    # A conversation's issue is set when it starts; an evidence edit never moves it.
    requested["issue_id"] = row.context.get("issue_id")
    requested = await freeze_analyze_context(db, principal, row.benchmark_id, requested)
    requested = await authorize_context(db, principal, row.benchmark_id, requested)
    discovery = await prepare_prompt_discovery(
        db, storage, principal, github, row, requested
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
        lock=True,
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
    principal: ChatUser,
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
    )
    refreshed = await db.get(
        TaskQaSession, session_id, with_for_update=True, populate_existing=True
    )
    if refreshed is None:
        raise HTTPException(404, "Conversation not found")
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
        lock=True,
        discovery=discovery,
    )
    return _turn(await submit_message(db, principal, row, body, context=context))


@router.post("/sessions/{session_id}/open")
async def open_conversation(
    session_id: UUID, principal: ChatUser, db: DbSession
) -> dict[str, Any]:
    """Queue a builder chat's runtime when its page opens, before a message."""
    row = await session_for(db, principal, session_id, lock=True)
    return _session(await open_session(db, principal, row))


@router.post("/sessions/{session_id}/interrupt")
async def interrupt(
    session_id: UUID, principal: CurrentUser, db: DbSession
) -> dict[str, Any]:
    """Stop only this conversation's active turn; evaluations have separate controls."""
    # Review note: Stop takes the owner alone, not `ChatUser`. The launch switch stops
    # new work; a caller it now keeps out must still be able to stop a turn already
    # queued or running, and stopping starts nothing.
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
    # Review note: rating an answer takes the owner alone, like Stop: it starts no
    # work and spends nothing, so the launch switch has nothing to stop here.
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
) -> Response:
    """Replay ordered events, releasing database sessions between stream ticks."""
    if not command_listener_available(request):
        return PlainTextResponse("Command listener reconnecting", status_code=503)
    factory = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    try:
        cursor = max(after, int(last_event_id or 0))
    except ValueError as exc:
        raise HTTPException(422, "Invalid event cursor") from exc
    async with factory() as db:
        await session_for(db, principal, session_id)

    async def frames() -> AsyncIterator[str]:
        """Recheck access before every batch, on the first pass and when a hint
        arrives; resume from the last sequence and wait for a notice or a hint."""
        nonlocal cursor
        next_batch_at = monotonic()
        revalidate = True
        # polling-allowed: lease-expiry stream.frames keepalive frame, reads nothing
        # polling-allowed: event-batch stream.frames hold after a batch or a hint
        shutdown: asyncio.Event | None = getattr(
            request.app.state, "stream_shutdown", None
        )
        if shutdown is not None and shutdown.is_set():
            return
        with (
            task_qa_wakes.subscribe(session_id) as events,
            command_wakes.subscribe(session_id, auth_only=True) as hints,
        ):
            while not await request.is_disconnected() and not (
                shutdown is not None and shutdown.is_set()
            ):
                hinted = hints.is_set()
                revalidate = revalidate or hinted
                # Cleared before the read, so a notice that lands mid-read survives.
                events.clear()
                hints.clear()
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
                    if rows or revalidate:
                        current = await DatabasePrincipalRepository.read_principal(
                            db, principal.user_id
                        )
                        if current is None:
                            yield "event: unavailable\ndata: {}\n\n"
                            return
                        contexts: list[dict[str, Any]] = []
                        try:
                            owned = await session_for(
                                db, current, session_id, contexts=contexts
                            )
                        except HTTPException:
                            yield "event: unavailable\ndata: {}\n\n"
                            return
                        subjects = {f"user:{current.user_id}"}
                        subjects.update(context_subjects(contexts))
                        if owned.benchmark_id:
                            subjects.add(f"benchmark:{owned.benchmark_id}")
                        command_wakes.identify(session_id, subjects)
                revalidate = False
                for event in rows:
                    cursor = event.sequence
                    payload = json.dumps(jsonable_encoder(_event(event)))
                    yield f"id: {cursor}\ndata: {payload}\n\n"
                # Events that committed during a batch are read at once: a hold here
                # would cap a streaming answer at one batch a second, a limit nobody
                # chose, and no incident asks for it.
                if rows or hinted:
                    next_batch_at = monotonic() + BATCH_SECONDS
                if not command_listener_available(request):
                    return
                if rows:
                    continue
                yield ": heartbeat\n\n"
                while not (events.is_set() or hints.is_set()):
                    if await request.is_disconnected() or (
                        shutdown is not None and shutdown.is_set()
                    ):
                        return
                    await wait_for_change(
                        events, hints, HEARTBEAT_SECONDS, shutdown=shutdown
                    )
                    if shutdown is not None and shutdown.is_set():
                        return
                    if not (events.is_set() or hints.is_set()):
                        yield ": heartbeat\n\n"
                if (hold := next_batch_at - monotonic()) > 0:
                    if shutdown is not None:
                        await wait_for_change(shutdown, shutdown, hold)
                        if shutdown.is_set():
                            return
                    else:
                        await asyncio.sleep(hold)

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


@proposals_router.get("/sessions/{session_id}/prompts")
async def prompts(
    session_id: UUID,
    principal: ChatUser,
    db: DbSession,
    storage: Storage,
    github: OptionalGithub,
) -> list[dict[str, Any]]:
    """List eligible prompt files for explicit selection by the user."""
    from ge_api.services.task_qa_proposals import (
        discover_prompt_files,
        fetch_prompt_sources,
        prepare_prompt_sources,
    )

    row = await session_for(db, principal, session_id)
    scope = (
        row.benchmark_id,
        row.context_revision,
        json.dumps(row.context, sort_keys=True),
    )
    source = await prepare_prompt_sources(db, principal, row)
    await db.commit()
    prepared = await fetch_prompt_sources(source, github)
    refreshed = await db.get(TaskQaSession, session_id, populate_existing=True)
    if refreshed is None:
        raise HTTPException(404, "Conversation not found")
    row = await session_for(db, principal, session_id)
    if scope != (
        row.benchmark_id,
        row.context_revision,
        json.dumps(row.context, sort_keys=True),
    ):
        raise HTTPException(409, "Conversation changed; reload before listing prompts")
    discovery = await discover_prompt_files(
        db, storage, principal, github, row, row.context, prepared=prepared
    )
    await db.commit()
    return discovery.files


@proposals_router.post(
    "/sessions/{session_id}/proposals/{proposal_id}/approve",
)
async def approve(
    session_id: UUID,
    proposal_id: UUID,
    principal: ChatUser,
    db: DbSession,
    storage: Storage,
    github: OptionalGithub,
) -> dict[str, Any]:
    """Approve exactly the displayed candidate, rejecting stale prompt bytes."""
    from ge_api.services.task_qa_approval import approval_state, prepare_approval_inputs
    from ge_api.services.task_qa_proposals import approve_proposal

    row = await session_for(db, principal, session_id)
    proposal = await _prompt_proposal(db, session_id, proposal_id)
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
        raise HTTPException(404, "Conversation not found")
    row = await session_for(db, principal, session_id)
    proposal = await _prompt_proposal(db, session_id, proposal_id, lock=True)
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
        inputs,
    )
    return _proposal(proposal)


@proposals_router.post(
    "/sessions/{session_id}/proposals/{proposal_id}/experiment",
)
async def experiment(
    session_id: UUID,
    proposal_id: UUID,
    principal: ChatUser,
    db: DbSession,
    services: CoreServices,
    github: OptionalGithub,
) -> dict[str, Any]:
    """Freeze prompt revisions before the user configures and approves a comparison."""
    from ge_api.services import prompt_workspaces as workspace
    from ge_api.services.task_qa_approval import approval_state
    from ge_api.services.task_qa_comparisons import prepare_experiment
    from ge_api.services.task_qa_prompt_discovery import repository_benchmark
    from ge_api.services.task_qa_prompt_reads import prepare_prompt_inputs

    row = await session_for(db, principal, session_id)
    proposal = await _prompt_proposal(db, session_id, proposal_id)
    inputs = None
    # prepare_experiment refuses repository proposals, so they skip source reads.
    if (
        proposal.status == "approved"
        and not proposal.experiment
        and await repository_benchmark(db, row) is None
    ):
        turn = await db.get(TaskQaTurn, proposal.turn_id)
        if turn is None or turn.session_id != session_id:
            raise HTTPException(404, "Proposal turn not found in this conversation")
        state = approval_state(row, proposal)
        source_identity = (
            await workspace.read_prompt_source_identity(db, row.benchmark_id)
            if row.benchmark_id is not None
            else None
        )
        inputs = await prepare_prompt_inputs(
            db,
            services.storage,
            principal,
            github,
            row,
            turn.context,
            {change["path"] for change in proposal.changes},
            source_identity=source_identity,
        )
        db.expire_all()
        row = await session_for(db, principal, session_id, lock=True)
        proposal = await _prompt_proposal(db, session_id, proposal_id, lock=True)
        if approval_state(row, proposal) != state:
            raise HTTPException(
                409, "Conversation or proposal changed; reload before comparison"
            )
    return await prepare_experiment(
        db,
        services.storage,
        principal,
        github,
        row,
        proposal,
        inputs,
    )
