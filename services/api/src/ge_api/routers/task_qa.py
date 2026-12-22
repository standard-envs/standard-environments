"""Task QA runtime broker, evidence artifacts and skill refinement routes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Coroutine
from typing import Annotated, Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.session import get_sessionmaker
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession, TaskQaTurn
from ge_api.deps import (
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    ModelCatalogs,
    OptionalGithub,
    Storage,
    UploadSlot,
    require_roles,
)
from ge_api.plugin_inputs import run_reads
from ge_api.refinement_schemas import (
    RefinementCreate,
    RefinementDecision,
    RefinementExperiment,
)
from ge_api.routers.task_qa_sessions import (
    ChatUser,
    QaRoute,
    ReadOnlyTaskQaUser,
    TaskQaUser,
    proposals_router,
)
from ge_api.routers.task_qa_sessions import (
    router as sessions_router,
)
from ge_api.services.benchmark_builder_tools import (
    BuilderTools,
    lock_built_benchmark,
)
from ge_api.services.forks import ForkSetChanged
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.local_transfer import (
    PAYMENT_REQUIRED,
    LocalTransfer,
    paid_download,
)
from ge_api.services.task_qa import (
    ACTIVE_TURNS,
    accept_runtime_event,
    append_event,
    artifact_download,
    authorize_context,
    broker_session,
    owned_session,
    runtime_allowed,
    selected_context,
    session_for,
    session_operation,
    validate_execution_capacity,
)
from ge_api.services.task_qa_prompt_types import (
    PromptCall,
    PromptInputs,
    parse_prompt_call,
)
from ge_api.services.task_qa_tools import QaTools
from ge_api.services.task_tree import TaskTreeError, read_manifest_file
from ge_api.task_qa_schemas import (
    QaAnalyzeSelection,
    QaEvidenceChoices,
    QaEvidenceGroups,
    QaEvidenceSelection,
    QaEvidenceSelectionRequest,
    QaIssueStart,
    QaRuntimeEvent,
    QaToolCall,
)
from ge_api.workspace_errors import WORKSPACE_FAILURES
from ge_cli_core.scrubber import scrub
from ge_core.conversation_tools import argument_problem
from ge_core.github_app import GithubApp
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.identity import Principal

router = APIRouter(prefix="/task-qa", tags=["task-qa"], route_class=QaRoute)


@router.get(
    "/benchmarks/{benchmark_id}/evidence-choices", response_model=QaEvidenceChoices
)
async def benchmark_evidence_choices(
    benchmark_id: UUID,
    principal: TaskQaUser,
    db: DbSession,
) -> dict[str, Any]:
    """Read saved comparison choices and retained failures without launching work."""
    from ge_api.services.task_qa_choices import evidence_choices

    return await evidence_choices(db, principal, benchmark_id)


@router.get(
    "/benchmarks/{benchmark_id}/evidence-groups", response_model=QaEvidenceGroups
)
async def benchmark_evidence_groups(
    benchmark_id: UUID,
    principal: ReadOnlyTaskQaUser,
    db: DbSession,
) -> dict[str, Any]:
    """Read selectable comparison group metadata without execution inventory."""
    from ge_api.services.task_qa_choices import evidence_groups

    return await evidence_groups(db, principal, benchmark_id)


@router.post(
    "/benchmarks/{benchmark_id}/evidence-selection",
    response_model=QaEvidenceSelection,
)
async def preview_benchmark_evidence_selection(
    benchmark_id: UUID,
    body: QaEvidenceSelectionRequest,
    principal: ReadOnlyTaskQaUser,
    db: DbSession,
) -> dict[str, Any]:
    """Read filter choices, matching run pages and bounded evidence for one group."""
    from ge_api.services.task_qa_choices import evidence_selection

    return await evidence_selection(db, principal, benchmark_id, body)


@router.post("/benchmarks/{benchmark_id}/analyze-context")
async def preview_analyze_context(
    benchmark_id: UUID,
    body: QaAnalyzeSelection,
    principal: TaskQaUser,
    db: DbSession,
) -> dict[str, Any]:
    """Preview exact Analyze evidence without changing a chat or running compute."""
    from ge_api.services.task_qa_analyze import analyze_context

    context = await analyze_context(db, principal, benchmark_id, body)
    await validate_execution_capacity(db, context, principal)
    frozen = await authorize_context(db, principal, benchmark_id, context)
    return selected_context(frozen)


@router.get(
    "/benchmarks/{benchmark_id}/issues/{issue_id}/start", response_model=QaIssueStart
)
async def start_from_issue(
    benchmark_id: UUID,
    issue_id: UUID,
    principal: TaskQaUser,
    db: DbSession,
) -> dict[str, Any]:
    """The evidence and objective a refinement of this issue starts from."""
    from ge_api.services.task_qa_issues import issue_start

    return await issue_start(db, principal, benchmark_id, issue_id)


router.include_router(sessions_router)


@router.get(
    "/runtime/{session_id}/{generation}/events", response_class=StreamingResponse
)
async def runtime_commands(
    session_id: UUID,
    generation: int,
    request: Request,
    x_qa_capability: Annotated[str, Header()],
) -> Response:
    """Stream runtime commands separately from transcript events."""
    from ge_api.services.task_qa_commands import (
        command_frames,
        command_listener_available,
        command_snapshot,
    )

    if not command_listener_available(request):
        return PlainTextResponse("Command listener reconnecting", status_code=503)
    factory = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    async with factory() as db:
        await command_snapshot(db, session_id, generation, x_qa_capability)
    return StreamingResponse(
        command_frames(request, factory, session_id, generation, x_qa_capability),
        media_type="text/event-stream",
        headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"},
    )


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


async def _disconnected(request: Request) -> None:
    """Wait for the caller to go away; each message is the server's own event."""
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def _until_caller_leaves(request: Request, work: Coroutine[Any, Any, Any]) -> Any:
    """Await *work*; a caller that leaves cancels it, and with it any running query."""
    # Review: a cancel cannot half-apply a tool. `get_session` commits only after the
    # route returns, so the 499 below rolls the call's one transaction back.
    task = asyncio.ensure_future(work)
    gone = asyncio.ensure_future(_disconnected(request))
    try:
        await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        gone.cancel()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    if task.cancelled():
        raise HTTPException(499, "The caller left before the tool call finished")
    return task.result()


@router.post(
    "/runtime/{session_id}/{generation}/tools",
    name="runtime_tool",
    responses={402: PAYMENT_REQUIRED},
)
async def runtime_tool_while_listening(
    request: Request,
    session_id: UUID,
    generation: int,
    body: QaToolCall,
    db: DbSession,
    services: CoreServices,
    config: ApiConfig,
    github: OptionalGithub,
    x_qa_capability: Annotated[str, Header()],
) -> Any:
    """One tool call for as long as the broker that sent it is listening."""
    return await _until_caller_leaves(
        request,
        runtime_tool(
            session_id, generation, body, db, services, config, github, x_qa_capability
        ),
    )


async def runtime_tool(
    session_id: UUID,
    generation: int,
    body: QaToolCall,
    db: DbSession,
    services: CoreServices,
    config: ApiConfig,
    github: OptionalGithub,
    x_qa_capability: str,
) -> Any:
    """A container capability grants only this active turn's registered tool set."""
    row = await broker_session(db, session_id, generation, x_qa_capability, lock=False)
    operation = session_operation(row, body.name)
    writes_proposal = operation.writes
    prompt_call = operation.handler == "prompt"
    principal = await DatabasePrincipalRepository.read_principal(db, row.owner_id)
    if principal is None:
        raise HTTPException(403, "Conversation owner is inactive")
    await runtime_allowed(db, row, principal)
    await session_for(db, principal, session_id)
    if operation.role is not None:
        require_roles(operation.role)(principal)
    turn = await db.get(TaskQaTurn, body.turn_id)
    _active_tool_turn(turn, session_id)
    assert turn is not None
    problem = argument_problem(operation, body.arguments)
    if problem is not None:
        raise HTTPException(422, problem)
    inputs = None
    held = None
    state = None
    parsed = None
    if writes_proposal and not prompt_call:
        # A builder write appends events, which need the session row lock; Stop may
        # have landed while this waited for it. Page and event reads take no lock, so
        # only a message or Stop queues behind the chunk, for one chunk at most.
        # Review (PR 1331): access is not rechecked after this wait. It lasts one chunk,
        # the next call runs the full check, and the owner can delete the private forks.
        held = await lock_built_benchmark(
            db, principal, services.storage, row, body.name, body.arguments
        )
        row = await broker_session(db, session_id, generation, x_qa_capability)
        turn = await db.get(TaskQaTurn, body.turn_id, populate_existing=True)
        _active_tool_turn(turn, session_id)
        assert turn is not None
    if prompt_call:
        from ge_api.services import prompt_workspaces as workspace
        from ge_api.services.task_qa_prompt_reads import prepare_prompt_inputs

        state = _runtime_prompt_state(row, turn)
        await authorize_context(db, principal, row.benchmark_id, turn.context)
        parsed = parse_prompt_call(body.name, body.arguments)
        paths = await _runtime_prompt_paths(db, body.turn_id, parsed)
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
            paths.intersection(turn.context.get("editable_paths", [])),
            source_identity=source_identity,
        )
        db.expire_all()
        row = await broker_session(
            db, session_id, generation, x_qa_capability, lock=writes_proposal
        )
        principal = await DatabasePrincipalRepository.read_principal(db, row.owner_id)
        if principal is None:
            raise HTTPException(403, "Conversation owner is inactive")
        await runtime_allowed(db, row, principal)
        await session_for(db, principal, session_id)
        turn = await db.get(TaskQaTurn, body.turn_id, populate_existing=True)
        _active_tool_turn(turn, session_id)
        assert turn is not None
        if _runtime_prompt_state(row, turn) != state:
            raise HTTPException(409, "Conversation changed; retry the prompt tool")
    if not writes_proposal:
        db.expunge(turn)
    try:
        if prompt_call:
            from ge_api.services.task_qa_proposals import prompt_tool

            assert inputs is not None and parsed is not None
            result = await prompt_tool(
                db,
                services.storage,
                principal,
                github,
                row,
                turn,
                parsed,
                inputs,
            )
        elif operation.handler == "builder":
            # A plugin over existing operations costs no edit here (plan R20); a new
            # handler is a new tool class, so one more branch is not the cost that
            # rule names, and a registry of constructors would add nothing to it.
            builder = BuilderTools(db, services.storage, principal, row, turn, held)
            result = await builder.call(body.name, body.arguments)
        else:
            tools = QaTools(db, principal, row, turn, run_reads(services, config))
            result = await tools.call(body.name, body.arguments)
    except WORKSPACE_FAILURES:
        raise
    except ForkSetChanged as exc:
        # The list changed between its lock and its fork; the message says to retry.
        raise HTTPException(422, str(exc)) from exc
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(422, "Invalid tool arguments") from exc
    if not writes_proposal:
        # Discard speculative writes before switching from source to session locks.
        if prompt_call:
            await db.rollback()
            db.expire_all()
        # The broker's default session row lock lasts through request commit;
        # concurrent evidence merges serialize here despite detached reads.
        row = await broker_session(db, session_id, generation, x_qa_capability)
        if prompt_call:
            principal = await DatabasePrincipalRepository.read_principal(
                db, row.owner_id
            )
            if principal is None:
                raise HTTPException(403, "Conversation owner is inactive")
            await session_for(db, principal, session_id)
        await runtime_allowed(db, row, principal)
        current = await db.get(TaskQaTurn, body.turn_id, populate_existing=True)
        _active_tool_turn(current, session_id)
        assert current is not None
        if prompt_call and _runtime_prompt_state(row, current) != state:
            raise HTTPException(409, "Conversation changed; retry the prompt tool")
        if prompt_call and inputs is not None:
            await _revalidate_runtime_prompt_source(db, principal, row, github, inputs)
        current.evidence = current.evidence + [
            source for source in turn.evidence if source not in current.evidence
        ]
    return result


async def _runtime_prompt_paths(
    db: AsyncSession, turn_id: UUID, call: PromptCall
) -> set[str]:
    """Skip known request bases; prompt_tool rechecks payload and access."""
    if call.proposal is not None:
        existing = await db.scalar(
            sa.select(TaskQaProposal.proposal_id).where(
                TaskQaProposal.turn_id == turn_id,
                TaskQaProposal.request_id == call.proposal.request_id,
            )
        )
        if existing is not None:
            return set()
    return call.paths


async def _revalidate_runtime_prompt_source(
    db: AsyncSession,
    principal: Principal,
    row: TaskQaSession,
    github: GithubApp | None,
    inputs: PromptInputs,
) -> None:
    """Bind a detached prompt result to the current locked repository source."""
    from ge_api.services import prompt_workspaces as workspace

    if inputs.prepared is None:
        return
    assert row.benchmark_id is not None and github is not None
    await workspace.lock_source(db, row.benchmark_id)
    await workspace.lock_source_import(db, row.benchmark_id)
    base = await workspace.load_base(db, principal, row.benchmark_id, refresh=True)
    await workspace.open_repo(db, base, github, principal, prepared=inputs.prepared)
    if (
        await workspace.read_prompt_source_identity(db, row.benchmark_id)
        != inputs.discovery.source
    ):
        raise HTTPException(
            409, "Repository prompt source changed; retry the prompt tool"
        )


def _runtime_prompt_state(row: TaskQaSession, turn: TaskQaTurn) -> str:
    """Bind detached prompt fetches to their original conversation and turn scope."""
    return json.dumps(
        [
            row.owner_id,
            row.benchmark_id,
            row.context_revision,
            row.context,
            turn.context,
        ],
        sort_keys=True,
        default=str,
    )


def _active_tool_turn(turn: TaskQaTurn | None, session_id: UUID) -> None:
    """Reject a tool result after Stop, completion or a foreign turn selection."""
    if (
        turn is None
        or turn.session_id != session_id
        or turn.status != "running"
        or turn.interrupt_requested
    ):
        raise HTTPException(409, "Turn is no longer active")


router.include_router(proposals_router)


@router.get("/sessions/{session_id}/task-runs")
async def task_runs(
    session_id: UUID,
    principal: CurrentUser,
    db: DbSession,
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """Page through completed runs of the explicitly selected My Tasks."""
    from ge_api.db.tables import JobSubmission
    from ge_api.services.task_qa import TERMINAL_JOBS
    from ge_api.services.visibility import job_owned

    row = await session_for(db, principal, session_id)
    ids = [UUID(value) for value in row.context.get("task_ids", [])]
    jobs = list(
        await db.scalars(
            sa.select(JobSubmission)
            .where(
                JobSubmission.task_id.in_(ids),
                JobSubmission.status.in_(TERMINAL_JOBS),
                # The runs `authorize_context` accepts, so no choice fails on save.
                job_owned(principal),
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


@router.get(
    "/sessions/{session_id}/artifacts/{index}", responses={402: PAYMENT_REQUIRED}
)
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
    transfer = await paid_download(
        db, principal.user_id, LocalTransfer.CONVERSATION_DOWNLOAD, session_id
    )
    await db.close()
    return artifact_download(storage, session_id, index, item, transfer=transfer)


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
    checked: set[str] = set()
    for refinement_id in ids:
        try:
            row = await authorized_refinement(
                db, principal, refinement_id, checked=checked
            )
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


@router.post("/sessions/{session_id}/refinements")
async def prepare_refinement(
    session_id: UUID,
    body: RefinementCreate,
    principal: ChatUser,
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
    principal: ChatUser,
    db: DbSession,
    services: CoreServices,
    config: ApiConfig,
    catalogs: ModelCatalogs,
) -> dict[str, Any]:
    """Authorize the prepared induction job through the ordinary plugin launcher."""
    from ge_api.analysis_targets import AnalysisTarget
    from ge_api.services.analyses import AnalysisTargetSpec
    from ge_api.services.plugin_runs import (
        BALANCE_EXHAUSTED,
        PluginRunRefused,
        launch_plugin_run,
    )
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
        raise HTTPException(
            402 if exc.code == BALANCE_EXHAUSTED else 409, str(exc)
        ) from exc
    row.analysis_id, row.status = analysis.analysis_id, "queued"
    return refinement_record(row, analysis)


@router.post("/sessions/{session_id}/refinements/{refinement_id}/experiment")
async def refinement_experiment(
    session_id: UUID,
    refinement_id: UUID,
    body: RefinementExperiment,
    principal: ChatUser,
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


@router.post(
    "/sessions/{session_id}/refinements/{refinement_id}/decision",
)
async def refinement_decision(
    session_id: UUID,
    refinement_id: UUID,
    body: RefinementDecision,
    principal: ChatUser,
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
