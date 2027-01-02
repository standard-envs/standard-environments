"""What the refinement service knows of the caller's workflows and the buttons their
owner presses (ADR-0086), each at an address and with headers its route builds itself,
and what the app keeps for it: credentials, databases (ADR-0092), staged settings."""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from typing import Annotated, Any, Literal, Protocol
from uuid import UUID

import sqlalchemy as sa
from anyio import CancelScope
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    status,
)
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    StringConstraints,
    field_validator,
    model_validator,
)
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from ge_api.db.tables import RefinementRound, TraceFolder
from ge_api.deps import (
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    OptionalGithub,
    Refinement,
    SessionUser,
    presented_api_key,
    require_refinement,
)
from ge_api.routers.refinement_edd import BoardId, PortBase
from ge_api.services.api_keys import key_opens_workflow
from ge_api.services.data_removals import (
    LANE_DELETING,
    has_blocking_lane_removal,
    open_lane_removals,
    open_lane_removals_by_workflow,
)
from ge_api.services.live_changes import notify_refinement
from ge_api.services.refinement_claim import OwnedWorkflows, for_claims
from ge_api.services.refinement_credentials import (
    CredentialChoiceWrite,
    Lane,
    SettingsRole,
    WorkflowCredentialsRead,
    check_eval_choices,
    read_choices,
    reserve_eval_choices,
    save_choice,
    save_eval_choices,
)
from ge_api.services.refinement_jobs import (
    EvalRunInput,
    NamedRun,
    RunEvalInputsWrite,
    bind_run_eval_inputs,
    check_bindable_run,
    linked_repository,
    named_run,
    parse_state_pack_eval_binding,
    run_names,
)
from ge_api.services.refinement_pull_request import PullState, pull_request_state
from ge_api.services.refinement_roles import RefinementRefused, RoleName, Text
from ge_api.services.refinement_service import (
    ARTIFACT_CONFLICTS,
    BAD_LOG_SELECTOR,
    NO_SUCH_ARTIFACT,
    NO_SUCH_LOGS,
    UNAVAILABLE,
    OpenArchive,
)
from ge_api.services.trace_ingest import Lane as TraceLane
from ge_api.services.traces import (
    TraceNotFound,
    readable_workflow_owners,
    require_owned_folder,
)
from ge_api.services.workflow_databases import (
    DatabaseRefused,
    OwnedWorkflowDatabaseRead,
    SavedLane,
    WorkflowDatabaseCopy,
    WorkflowDatabaseRead,
    WorkflowDatabasesRead,
    WorkflowDatabaseWrite,
    list_owned_workflow_databases,
    read_workflow_databases,
    remove_workflow_database,
    save_workflow_database,
)
from ge_api.services.workflow_events import (
    EventOutcome,
    EventSearch,
    EventTime,
    RunText,
    WorkflowEventsRead,
    read_events,
)
from ge_api.services.workflow_repositories import GithubRepositoryId
from ge_api.services.workflow_staged_settings import (
    Handoff,
    Heard,
    StagedHandoffRead,
    StagedSettingsRead,
    StagedSettingWrite,
    forget_replaced,
    hand_over,
    read_staged_left,
    read_staged_settings,
    release_replaced,
    save_staged_setting,
)
from ge_core.models.credential import CredentialShapeRejected
from ge_core.ports.identity import Role, principal_has_any_role

router = APIRouter(
    prefix="/refinement",
    tags=["refinement"],
    dependencies=[Depends(require_refinement)],
    responses={
        404: {"description": "Workflow not found, or refinement is not set up"},
        503: {"description": "Refinement is unavailable"},
    },
)
#: What the app itself keeps, so it is there before the service is (ADR-0110).
app_owned_router = APIRouter(prefix="/refinement", tags=["refinement"])
_WORKFLOW_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"description": "Workflow not found"},
}


class RefinementStatus(BaseModel):
    """Whether the app has a refinement service address."""

    configured: bool


@app_owned_router.get("/status", summary="Whether the refinement service is configured")
async def refinement_status(
    _principal: CurrentUser, config: ApiConfig
) -> RefinementStatus:
    """Report whether the app has a refinement service address."""
    return RefinementStatus(configured=bool(config.refinement_service_url))


async def _one_workflow(
    workflow_id: UUID, principal: CurrentUser, session: DbSession
) -> OwnedWorkflows:
    """The one workflow a claim will name, once the caller is known to read it."""
    found = for_claims(await readable_workflow_owners(session, principal, workflow_id))
    # A slow service must not hold one of the app's few database connections.
    await session.commit()
    if not found:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found")
    return found[0]


OneWorkflow = Annotated[OwnedWorkflows, Depends(_one_workflow)]


def _round_hides_lane(round_doc: dict[str, Any], deleting: set[str]) -> bool:
    """Whether *round_doc* targets or draws from any lane in *deleting*."""
    if round_doc.get("lane") in deleting:
        return True
    return any(
        isinstance(src, dict) and src.get("lane") in deleting
        for src in round_doc.get("sources") or []
    )


def _filter_workflow_document(
    document: dict[str, Any], deleting_by_workflow: dict[str, set[str]]
) -> dict[str, Any]:
    """Strip open-removal lanes, their runs, rounds, tracker rows and counts."""
    if not deleting_by_workflow:
        return document
    removed_lanes: dict[str, list[dict[str, Any]]] = {}
    if isinstance(document.get("lanes"), list):
        kept_lanes: list[dict[str, Any]] = []
        for lane in document["lanes"]:
            wf_id = lane.get("workflow")
            if isinstance(wf_id, str) and lane.get("name") in deleting_by_workflow.get(
                wf_id, ()
            ):
                removed_lanes.setdefault(wf_id, []).append(lane)
            else:
                kept_lanes.append(lane)
        document["lanes"] = kept_lanes
    dropped_runs_by_workflow: dict[str, dict[str, int]] = {}
    if isinstance(document.get("runs"), list):
        kept_runs: list[dict[str, Any]] = []
        for run in document["runs"]:
            wf_id = run.get("workflow")
            lane_name = run.get("lane")
            if isinstance(wf_id, str) and lane_name in deleting_by_workflow.get(
                wf_id, ()
            ):
                if isinstance(lane_name, str):
                    by_lane = dropped_runs_by_workflow.setdefault(wf_id, {})
                    by_lane[lane_name] = by_lane.get(lane_name, 0) + 1
            else:
                kept_runs.append(run)
        document["runs"] = kept_runs
    dropped_rounds: set[str] = set()
    if isinstance(document.get("rounds"), list):
        kept_rounds: list[dict[str, Any]] = []
        for one in document["rounds"]:
            wf_id = one.get("workflow")
            deleting = (
                deleting_by_workflow.get(wf_id) if isinstance(wf_id, str) else None
            )
            if deleting and _round_hides_lane(one, deleting):
                if isinstance(one.get("id"), str):
                    dropped_rounds.add(one["id"])
            else:
                kept_rounds.append(one)
        document["rounds"] = kept_rounds
    if dropped_rounds and isinstance(document.get("tracker"), list):
        document["tracker"] = [
            row for row in document["tracker"] if row.get("round") not in dropped_rounds
        ]
    if isinstance(document.get("workflows"), list):
        for wf in document["workflows"]:
            wf_id = wf.get("id")
            deleting = (
                deleting_by_workflow.get(wf_id) if isinstance(wf_id, str) else None
            )
            if not deleting:
                continue
            gone = removed_lanes.get(wf_id, [])
            gone_names = {
                item["name"] for item in gone if isinstance(item.get("name"), str)
            }
            extra_dropped_runs = sum(
                count
                for lane_name, count in dropped_runs_by_workflow.get(wf_id, {}).items()
                if lane_name not in gone_names
            )
            if gone or extra_dropped_runs:
                if gone:
                    if isinstance(wf.get("lanes"), int):
                        wf["lanes"] = max(0, wf["lanes"] - len(gone))
                    if isinstance(wf.get("lanes_on"), int):
                        wf["lanes_on"] = max(
                            0,
                            wf["lanes_on"] - sum(1 for item in gone if item.get("on")),
                        )
                    if isinstance(wf.get("open"), int):
                        wf["open"] = max(
                            0,
                            wf["open"]
                            - sum(
                                item["open"]
                                for item in gone
                                if item.get("on") and isinstance(item.get("open"), int)
                            ),
                        )
                if isinstance(wf.get("runs"), int):
                    lane_runs = sum(
                        item["runs"]
                        for item in gone
                        if isinstance(item.get("runs"), int)
                    )
                    wf["runs"] = max(0, wf["runs"] - lane_runs - extra_dropped_runs)
            for key in ("active", "review"):
                if isinstance(wf.get(key), list):
                    wf[key] = [
                        item for item in wf[key] if item.get("lane") not in deleting
                    ]
            group = wf.get("group")
            if isinstance(group, dict):
                for key in ("done", "review", "waiting", "failed"):
                    if isinstance(group.get(key), list):
                        group[key] = [
                            item
                            for item in group[key]
                            if item.get("lane") not in deleting
                        ]
                if isinstance(group.get("missing"), list):
                    group["missing"] = [
                        name for name in group["missing"] if name not in deleting
                    ]
    return document


def _filter_cards_document(
    document: dict[str, Any], deleting_by_workflow: dict[str, set[str]]
) -> dict[str, Any]:
    """Strip rounds, cards, texts and custom requests belonging to deleting lanes."""
    if not deleting_by_workflow:
        return document
    dropped_rounds: set[str] = set()
    if isinstance(document.get("rounds"), list):
        kept_rounds: list[dict[str, Any]] = []
        for one in document["rounds"]:
            wf_id = one.get("workflow")
            deleting = (
                deleting_by_workflow.get(wf_id) if isinstance(wf_id, str) else None
            )
            if deleting and _round_hides_lane(one, deleting):
                if isinstance(one.get("id"), str):
                    dropped_rounds.add(one["id"])
            else:
                kept_rounds.append(one)
        document["rounds"] = kept_rounds
    if dropped_rounds and isinstance(document.get("cards"), list):
        kept_cards: list[dict[str, Any]] = []
        for card in document["cards"]:
            remaining = [
                rid for rid in card.get("rounds") or [] if rid not in dropped_rounds
            ]
            if not remaining:
                continue
            if remaining != card.get("rounds"):
                card["rounds"] = remaining
                if card.get("latest") not in remaining:
                    card["latest"] = remaining[0]
            kept_cards.append(card)
        document["cards"] = kept_cards
    if dropped_rounds and isinstance(document.get("card_texts"), list):
        document["card_texts"] = [
            row
            for row in document["card_texts"]
            if row.get("round") not in dropped_rounds
        ]
    dropped_refs: set[str] = set()
    if isinstance(document.get("refinements"), list):
        kept_refs: list[dict[str, Any]] = []
        for row in document["refinements"]:
            wf_id = row.get("workflow")
            deleting = (
                deleting_by_workflow.get(wf_id) if isinstance(wf_id, str) else None
            )
            if deleting and row.get("lane") in deleting:
                if isinstance(row.get("id"), str):
                    dropped_refs.add(row["id"])
            else:
                kept_refs.append(row)
        document["refinements"] = kept_refs
    if dropped_refs and isinstance(document.get("refinement_texts"), list):
        document["refinement_texts"] = [
            row
            for row in document["refinement_texts"]
            if row.get("id") not in dropped_refs
        ]
    return document


def _filter_custom_refinements(
    document: dict[str, Any], deleting: set[str]
) -> dict[str, Any]:
    """Strip custom refinement requests targeting lanes currently being deleted."""
    if not deleting or not isinstance(document.get("refinements"), list):
        return document
    dropped: set[str] = set()
    kept: list[dict[str, Any]] = []
    for row in document["refinements"]:
        if row.get("lane") in deleting:
            if isinstance(row.get("id"), str):
                dropped.add(row["id"])
        else:
            kept.append(row)
    document["refinements"] = kept
    if dropped and isinstance(document.get("refinement_texts"), list):
        document["refinement_texts"] = [
            row for row in document["refinement_texts"] if row.get("id") not in dropped
        ]
    return document


def _has_filterable_records(document: dict[str, Any], keys: tuple[str, ...]) -> bool:
    """Whether *document* carries any non-empty collection named in *keys*."""
    return any(isinstance(document.get(key), list) and document[key] for key in keys)


async def _read_workflow_batches(
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
    path: Literal["/v1/workflows", "/v1/refinements"],
) -> list[dict[str, Any]]:
    """Return one document per signed batch, or fail the entire read."""
    found = for_claims(await readable_workflow_owners(session, principal))
    await session.commit()
    documents = await refinement.read_each(principal.user_id, found, path)
    keys = (
        ("workflows", "lanes", "runs", "rounds")
        if path == "/v1/workflows"
        else ("cards", "rounds", "refinements")
    )
    if any(_has_filterable_records(doc, keys) for doc in documents):
        workflow_ids = [wf_id for batch in found for wf_id in batch.workflow_ids]
        by_workflow = {
            str(wf_id): lanes
            for wf_id, lanes in (
                await open_lane_removals_by_workflow(session, workflow_ids)
            ).items()
        }
        if by_workflow:
            filt = (
                _filter_workflow_document
                if path == "/v1/workflows"
                else _filter_cards_document
            )
            documents = [filt(doc, by_workflow) for doc in documents]
    return documents


@router.get(
    "/workflows",
    response_model=list[dict[str, Any]],
    summary="Refinement records of every workflow the caller can read",
)
async def list_refinement(
    principal: CurrentUser, session: DbSession, refinement: Refinement
) -> list[dict[str, Any]]:
    """The service's documents, one for each owner and each 200 of their workflows. One
    that fails fails them all: a missing one would show its workflows as not refined."""
    return await _read_workflow_batches(principal, session, refinement, "/v1/workflows")


@router.get(
    "/refinements",
    response_model=list[dict[str, Any]],
    summary="Refinement cards across workflows the caller can read",
)
async def list_refinement_cards(
    principal: CurrentUser, session: DbSession, refinement: Refinement
) -> list[dict[str, Any]]:
    """Read the hosted refinement cards and their records for each signed batch."""
    return await _read_workflow_batches(
        principal, session, refinement, "/v1/refinements"
    )


@router.get(
    "/workflows/{workflow_id}",
    response_model=dict[str, Any],
    summary="One workflow's refinement records",
)
async def get_refinement(
    workflow_id: UUID,
    workflow: OneWorkflow,
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The service's document for one workflow, with empty lists when it has none."""
    document = await refinement.read(
        principal.user_id, workflow, f"/v1/workflows/{workflow_id}"
    )
    if _has_filterable_records(document, ("workflows", "lanes", "runs", "rounds")):
        deleting = await open_lane_removals(session, workflow_id)
        if deleting:
            document = _filter_workflow_document(document, {str(workflow_id): deleting})
    return await _with_run_names(session, workflow_id, document)


NO_SUCH_PLAN = "Plan not found"
NO_SUCH_SETTING = "The service has no such setting."
#: A round's id as the service shapes one, so nothing that could name another address.
ROUND_ID = r"[a-z0-9][a-z0-9_.-]*"


async def _with_run_names(
    session: DbSession, workflow_id: UUID, document: dict[str, Any]
) -> dict[str, Any]:
    """*document* with the app's name for each round's run, where it has one: the
    service knows a run by its folder alone (ADR-0093), a date and part of an id."""
    # A master has no run of its own; the rounds it drew from, its sources, have theirs.
    kept = [
        at
        for one in document.get("rounds") or []
        for at in (one, *(one.get("sources") or []))
        if at.get("lane") and at.get("run")
    ]
    if kept:
        folders = list(dict.fromkeys(at["run"] for at in kept))
        names = await run_names(session, workflow_id, folders)
        for at in kept:
            if name := names.get((at["lane"], at["run"])):
                at["run_name"] = name
    return document


def _round_id(round_id: str) -> str:
    """A round's id from a page's address, shaped as `ROUND_ID`."""
    # Review note: 404, not the retry press's 422, on purpose. This id comes from a page
    # address a person can type, so a bad one reads as no such plan.
    if not re.fullmatch(ROUND_ID, round_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_PLAN)
    return round_id


class RoundRepository(BaseModel):
    """The repository, folder and commit saved when this round began."""

    full_name: str
    folder: str
    commit: str


class RoundDocument(BaseModel):
    """Hosted round records with the app's historical repository when available."""

    model_config = ConfigDict(extra="allow")

    round_repository: RoundRepository | None = None


async def _round_repository(
    session: DbSession,
    workflow_id: UUID,
    owner_id: str,
    round_id: str,
    document: dict[str, Any],
) -> RoundRepository | None:
    """Read the repository pin matching the selected round of the signed response."""
    # Review note: the hosted round GET emits one detail for the requested round.
    # The shared records schema also covers workflow archives with multiple details.
    match document:
        case {
            "rounds": [
                {"id": selected, "workflow": workflow, "kind": kind, "lane": lane}
            ],
            "details": [{"round": detailed, "app_round_id": str(app_round_id)}],
        } if selected == detailed == round_id and workflow == str(workflow_id):
            pass
        case _:
            return None

    match (kind, lane):
        case ("master", None):
            lane = ""
        case ("lane" | "custom", str(lane)) if lane:
            pass
        case _:
            return None
    try:
        stored_id = UUID(app_round_id)
    except ValueError:
        return None

    row = RefinementRound
    result = await session.execute(
        sa.select(row.full_name, row.folder, row.commit_sha).where(
            row.round_id == stored_id,
            row.workflow_id == workflow_id,
            row.user_id == owner_id,
            row.lane == lane,
        )
    )
    if location := result.one_or_none():
        name, folder, commit = location
        return RoundRepository(full_name=name, folder=folder, commit=commit)
    return None


def _round_document_hides_lane(
    document: dict[str, Any], workflow_id: UUID, deleting: set[str]
) -> bool:
    """Whether any round in *document* for *workflow_id* hides a deleting lane."""
    return any(
        one.get("workflow") == str(workflow_id) and _round_hides_lane(one, deleting)
        for one in document.get("rounds") or []
    )


async def _check_round_not_deleting(
    refinement: Refinement,
    viewer_id: str,
    workflow: OwnedWorkflows,
    workflow_id: UUID,
    round_id: str,
    deleting: set[str],
    *,
    status_code: int,
    detail: str,
    missing: str = NO_SUCH_PLAN,
) -> None:
    """Refuse *round_id* when its lane or master source is in *deleting*."""
    if not deleting:
        return
    document = await refinement.read(
        viewer_id, workflow, f"/v1/rounds/{round_id}", missing=missing
    )
    if _round_document_hides_lane(document, workflow_id, deleting):
        raise HTTPException(status_code, detail)


@router.get(
    "/workflows/{workflow_id}/rounds/{round_id}",
    response_model=RoundDocument,
    response_model_exclude_unset=True,
    summary="One refinement round with its plan and comments",
)
async def get_refinement_round(
    workflow_id: UUID,
    workflow: OneWorkflow,
    round_id: Annotated[str, Depends(_round_id)],
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The service's document for a round of this workflow: the claim names no other.
    Someone who may not act is sent no buttons and no drafts."""
    document = await refinement.read(
        principal.user_id, workflow, f"/v1/rounds/{round_id}", missing=NO_SUCH_PLAN
    )
    if isinstance(document.get("rounds"), list) and document["rounds"]:
        deleting = await open_lane_removals(session, workflow_id)
        if deleting and _round_document_hides_lane(document, workflow_id, deleting):
            raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_PLAN)
    document.pop("round_repository", None)
    if repository := await _round_repository(
        session, workflow_id, workflow.owner_id, round_id, document
    ):
        document["round_repository"] = repository
    return await _with_run_names(session, workflow_id, document)


@router.get(
    "/workflows/{workflow_id}/settings",
    response_model=dict[str, Any],
    summary="The refinement settings of one workflow and one of its lanes",
)
async def get_refinement_settings(
    workflow_id: UUID,
    workflow: OneWorkflow,
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
    lane: Annotated[Lane, Query()] = "",
) -> dict[str, Any]:
    """The service's settings records, *lane*'s after the workflow's. Only the owner is
    sent the models to choose from, and `staged_left`: what it has not taken yet."""
    if lane:
        deleting = await has_blocking_lane_removal(session, workflow_id, (lane,))
        await session.commit()
        if deleting:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Lane not found")
    document = await refinement.read(
        principal.user_id,
        workflow,
        f"/v1/workflows/{workflow_id}/settings",
        {"lane": lane} if lane else None,
    )
    if principal.user_id != workflow.owner_id:
        for setting in document.get("settings", []):
            for choice in setting.get("choices") or []:
                choice.pop("models", None)
    # A read hands nothing over: another site can make a browser send one (ADR-0110).
    elif left := await read_staged_left(session, workflow_id):
        document["staged_left"] = [one.model_dump() for one in left]
    return document


@router.get(
    "/workflows/{workflow_id}/events",
    summary="One workflow's run-ended events and what came of each, newest first",
)
async def list_refinement_events(
    workflow: OneWorkflow,
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
    before: UUID | None = None,
    run: RunText = "",
    outcome: EventOutcome | None = None,
    since: Annotated[EventTime | None, Query(alias="from")] = None,
    until: Annotated[EventTime | None, Query(alias="to")] = None,
) -> WorkflowEventsRead:
    """Up to 50 events older than the event *before*: those of runs with *run* in their
    lane or name, with that *outcome*, `from` one time on and before another."""
    search = EventSearch(before, run, outcome, since, until)
    return await read_events(session, refinement, principal.user_id, workflow, search)


class PullStanding(BaseModel):
    """How a round's pull request stands."""

    state: PullState


@router.get(
    "/workflows/{workflow_id}/rounds/{round_id}/pull-request",
    summary="Whether a round's pull request is open, merged or closed",
)
async def get_refinement_pull_request(
    workflow_id: UUID,
    workflow: OneWorkflow,
    round_id: Annotated[str, Depends(_round_id)],
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
    github: OptionalGithub,
) -> PullStanding:
    """What GitHub says now of the pull request the round's record names."""
    document = await refinement.read(
        principal.user_id, workflow, f"/v1/rounds/{round_id}", missing=NO_SUCH_PLAN
    )
    if isinstance(document.get("rounds"), list) and document["rounds"]:
        deleting = await open_lane_removals(session, workflow_id)
        if deleting and _round_document_hides_lane(document, workflow_id, deleting):
            raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_PLAN)
    state = await pull_request_state(session, github, workflow_id, document, round_id)
    return PullStanding(state=state)


def _gateway_available(services: CoreServices) -> bool:
    """Whether refinement can offer another provider's API key."""
    return (
        services.settings.cheaperinference_byok_enabled
        and services.gateway_route_lifecycle is not None
    )


GatewayAvailable = Annotated[bool, Depends(_gateway_available)]


@app_owned_router.get(
    "/workflows/{workflow_id}/credentials",
    responses=_WORKFLOW_NOT_FOUND,
    summary="Which sign-in or key the agents of the caller's workflow use",
)
async def get_workflow_credentials(
    workflow_id: UUID,
    principal: CurrentUser,
    gateway: GatewayAvailable,
    session: DbSession,
    lane: Annotated[Lane, Query()] = "",
) -> WorkflowCredentialsRead:
    """The workflow's choices and *lane*'s, for its owner alone; a chosen one that was
    removed since is still there, with the reason."""
    try:
        return await read_choices(
            session, principal, workflow_id, lane, gateway=gateway
        )
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc


@app_owned_router.put(
    "/workflows/{workflow_id}/credentials/{role}",
    responses={
        **_WORKFLOW_NOT_FOUND,
        409: {"description": "Not a saved credential that can run this CLI"},
    },
    summary="Choose or clear the sign-in or key one agent role uses",
)
async def put_workflow_credential(
    workflow_id: UUID,
    role: SettingsRole,
    body: CredentialChoiceWrite,
    principal: CurrentUser,
    gateway: GatewayAvailable,
    session: DbSession,
) -> WorkflowCredentialsRead:
    """For the workflow or one of its lanes; the next job uses it, a running one keeps
    what it was admitted with."""
    try:
        await save_choice(session, principal, workflow_id, role, body, gateway=gateway)
        # The owner's other tabs read the choice again; the notice goes out on commit.
        await notify_refinement(session, workflow_id)
        await session.commit()
        return await read_choices(
            session, principal, workflow_id, body.lane, gateway=gateway
        )
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc
    except RefinementRefused as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, {"code": exc.code, "message": str(exc)}
        ) from exc


class LaneSwitch(BaseModel):
    """Which lane to turn on or off."""

    model_config = ConfigDict(extra="forbid")

    lane: TraceLane
    on: bool


class SettingValue(BaseModel):
    """A setting's new value, of the workflow or of *lane*; empty text clears it."""

    model_config = ConfigDict(extra="forbid")

    # Review (PR 4506, bound these values) does not hold: no size limit without a
    # measured incident and its date; the bridge's body cap is every signed-in route's.
    value: StrictInt | StrictStr | dict[str, str] | None
    lane: TraceLane | None = None


class RunPressed(BaseModel):
    """A run as a button names it: the lane and folder the service knows it by."""

    model_config = ConfigDict(extra="forbid")

    lane: Text
    run: Text


#: A typed text, which may be empty; the service says which of them it needs.
Typed = Annotated[str, Field(pattern=r"^[^\x00]*$")]


class ModelChange(BaseModel):
    """A CLI model and its efforts to add to or remove from the owner's list."""

    model_config = ConfigDict(extra="forbid", strict=True)

    cli: Typed
    model: Typed
    efforts: list[Typed] = []
    remove: bool = False


class RefineAgent(BaseModel):
    """CLI, model and effort for one round; the service validates and owns defaults."""

    model_config = ConfigDict(extra="forbid", strict=True)

    cli: Typed
    model: Typed
    effort: Typed


class Refine(RunPressed):
    """`seen` is the newest round shown, or null; `agent` overrides one round."""

    seen: StrictStr | None
    agent: RefineAgent | None = None


class Mark(RunPressed):
    """Whether the run counts as refined."""

    refined: StrictBool


class Press(Protocol):
    """One press, for the records the service answers it with."""

    def __call__(
        self,
        action: str,
        body: dict[str, Any] | None = None,
        *,
        lane: str | None = None,
        round_id: str | None = None,
        workflow_wide: bool = False,
        of: str | None = None,
        read: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        missing: str | None = None,
    ) -> Awaitable[dict[str, Any]]:
        """Send *action*. *lane*/*round_id*/*workflow_wide*: checked against open lane
        removals. *of*: target if not the workflow. *read*: app facts added. *missing*:
        404 sentence."""
        ...


# Review note: the service's answers name no press that starts work, so they are listed
# here, in the one place that decides. A press added later is judged here.
def _starts_work(action: str, body: dict[str, Any] | None) -> bool:
    """Whether a press can start a machine. The service answers such a one once it has
    asked for the machine, so giving up on it would call a press that worked failed."""
    if action == "switch":
        return bool(body and body["on"])
    if action == "decision":
        return bool(body and body["action"] != "drop")
    return action in (
        "refine",
        "refinements",
        "build/retry",
        "pull-request/retry",
        "settings/group",
        "settings/master_start",
        "master",
        "replan",
        "revise",
        "approve",
        "send",  # the service starts the master it made due before it answers
        "evals",
        "resume",
    )


async def _hand_over_staged(
    session: DbSession,
    refinement: Refinement,
    principal: SessionUser,
    workflow_id: UUID,
    replacing: tuple[str, str] | None = None,
) -> Handoff:
    """Give the service what its owner staged before it was there, as `hand_over`."""
    owner_id = principal.user_id
    claim = OwnedWorkflows(owner_id, (workflow_id,))

    async def send(name: str, body: dict[str, Any], heard: Heard) -> object:
        """Save one setting, as its own button would."""
        action = f"settings/{name}"
        return await refinement.write(
            owner_id,
            claim,
            f"/v1/workflows/{workflow_id}/{action}",
            body,
            heard,
            unhurried=_starts_work(action, body),
            missing=NO_SUCH_SETTING,
        )

    try:
        return await hand_over(
            session, principal, workflow_id, send, replacing=replacing
        )
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc
    except RefinementRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


async def _owner_press(
    workflow_id: UUID,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> Press:
    """The one way to press a button. It takes a signed-in browser, so every API key is
    refused, a workflow's own included, and it takes the workflow's owner."""

    async def press(
        action: str,
        body: dict[str, Any] | None = None,
        *,
        lane: str | None = None,
        round_id: str | None = None,
        workflow_wide: bool = False,
        of: str | None = None,
        read: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        missing: str | None = None,
    ) -> dict[str, Any]:
        """Send one press for a workflow the caller owns, and tell its open pages."""
        try:
            await require_owned_folder(session, principal, workflow_id)
        except TraceNotFound:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "Workflow not found"
            ) from None
        if await has_blocking_lane_removal(
            session,
            workflow_id,
            (lane,) if lane else (),
            workflow_wide=workflow_wide,
        ):
            raise HTTPException(status.HTTP_409_CONFLICT, LANE_DELETING)
        deleting = (
            await open_lane_removals(session, workflow_id)
            if round_id is not None
            else set()
        )
        if read is not None:
            body = {**(body or {}), **await read()}

        #: The claim on the refused setting that this save replaces.
        replaced: UUID | None = None

        async def tell(rounds: list[str]) -> None:
            """Commit the workflow and, for model edits, its owner's catalog notice."""
            if replaced is not None:
                await forget_replaced(session, replaced)
            await notify_refinement(
                session,
                workflow_id,
                rounds=rounds,
                models_of=principal.user_id if action == "models" else None,
            )
            await session.commit()

        # No lock is held over the call: a switch, setting or mark sets one value, and
        # the service's reservation keeps Refine and Retry to one job.
        # Review, shown invalid: signed claims expire in 5m vs LAST_TOKEN's 1h wait
        # before /removals/remove, and admit_job holds FOR SHARE + lane_deleting.
        await session.commit()
        claim = OwnedWorkflows(principal.user_id, (workflow_id,))
        if round_id is not None and deleting:
            await _check_round_not_deleting(
                refinement,
                principal.user_id,
                claim,
                workflow_id,
                round_id,
                deleting,
                status_code=status.HTTP_409_CONFLICT,
                detail=LANE_DELETING,
                missing=missing or NO_SUCH_PLAN,
            )
        kind, _, setting = action.partition("/")
        saves = kind == "settings"
        # Any other press, such as turning a lane off, waits for no staged setting.
        if saves or _starts_work(action, body):
            this = (lane or "", setting) if saves else None
            handoff = await _hand_over_staged(
                session, refinement, principal, workflow_id, this
            )
            refused = next((one.reason for one in handoff.left if one.reason), None)
            if any((one.lane, one.name) == this for one in handoff.left):
                replaced = handoff.claim_id
        else:
            refused = None
        # A round must not run on settings its owner did not choose (ADR-0110). Review
        # note: another lane's refused row counts too, as a press on a round names no
        # lane, and a save goes through, as it may be what puts the setting right.
        if refused and not saves:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, refused)
        try:
            return await refinement.write(
                principal.user_id,
                claim,
                f"{of or f'/v1/workflows/{workflow_id}'}/{action}",
                body,
                tell,
                unhurried=_starts_work(action, body),
                missing=missing,
            )
        finally:
            # Claimed till here, so that no other tab sends the old value after this
            # one. `tell` has deleted it, unless this was refused or never sent.
            if replaced is not None:
                await release_replaced(session, replaced)
                await session.commit()

    return press


OwnerPress = Annotated[Press, Depends(_owner_press)]


#: A press the service refuses answers with its own sentence.
_REFUSED: dict[int | str, dict[str, Any]] = {
    409: {"description": "The service refuses this as things stand"},
    422: {
        "description": (
            "The request is not one this route takes (`detail` lists what is wrong), "
            "or the service refuses the value (`detail` is its sentence)"
        )
    },
}


@router.post(
    "/workflows/{workflow_id}/switch",
    response_model=dict[str, Any],
    summary="Turn a lane's refinement on or off",
    responses=_REFUSED,
)
async def switch_refinement_lane(sent: LaneSwitch, press: OwnerPress) -> dict[str, Any]:
    """The workflow's records once the lane is switched."""
    return await press("switch", sent.model_dump(), lane=sent.lane)


@router.post(
    "/workflows/{workflow_id}/settings/{name}",
    response_model=dict[str, Any],
    summary="Save one refinement setting of a workflow or lane",
    responses=_REFUSED,
)
async def save_refinement_setting(
    # The service's records-v1 code pattern. Its registry decides which settings exist.
    name: Annotated[str, Path(pattern=r"^[a-z0-9_]+$")],
    sent: SettingValue,
    press: OwnerPress,
) -> dict[str, Any]:
    """The workflow's settings once saved."""
    return await press(
        f"settings/{name}", sent.model_dump(exclude_unset=True), lane=sent.lane
    )


@router.post(
    "/workflows/{workflow_id}/models",
    response_model=dict[str, Any],
    summary="Add or remove a model in the workflow owner's list",
    responses=_REFUSED,
)
async def change_refinement_models(
    sent: ModelChange, press: OwnerPress
) -> dict[str, Any]:
    """The workflow's settings after the owner changes their model list."""
    return await press("models", sent.model_dump())


async def _run_facts(
    session: DbSession, workflow_id: UUID, sent: RunPressed
) -> dict[str, Any]:
    """What the app's own row says of the run that *sent* names."""
    named = NamedRun(lane=sent.lane, folder=sent.run)
    run = await named_run(session, workflow_id, named)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
    # Review note: `ended_at` is null for a run still going. The service takes only
    # a time there, so it answers 422 and starts nothing; no check is added here.
    return {
        "run_id": str(run.run_id),
        "started_at": run.started_at.isoformat(),
        "ended_at": run.ended_at and run.ended_at.isoformat(),
    }


@router.post(
    "/workflows/{workflow_id}/refine",
    response_model=dict[str, Any],
    summary="Start a refinement round from a run",
    responses=_REFUSED,
)
async def refine_run(
    workflow_id: UUID, sent: Refine, press: OwnerPress, session: DbSession
) -> dict[str, Any]:
    """The workflow's records once the round is asked for. The run's id and times are
    the app's own, so a run whose end the service has not heard of can be refined."""
    return await press(
        "refine",
        sent.model_dump(exclude_unset=True),
        lane=sent.lane,
        read=lambda: _run_facts(session, workflow_id, sent),
    )


class CustomRefinement(RunPressed):
    """A run and what the person typed; `id` is one for each opening of the form."""

    lane: TraceLane
    id: UUID
    goal: Typed
    wrong: Typed
    notes: Typed


# Review note: whoever may read the workflow may read what was typed, as the guide says.
@router.get(
    "/workflows/{workflow_id}/refinements",
    response_model=dict[str, Any],
    summary="The refinements a person asked for in a workflow",
)
async def list_custom_refinements(
    workflow_id: UUID,
    workflow: OneWorkflow,
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
    before: UUID | None = None,
) -> dict[str, Any]:
    """Those on show, or the ones older than *before*, each with its run's name."""
    document = await refinement.read(
        principal.user_id,
        workflow,
        f"/v1/workflows/{workflow_id}/refinements",
        {"before": str(before)} if before else None,
    )
    if isinstance(document.get("refinements"), list) and document["refinements"]:
        deleting = await open_lane_removals(session, workflow_id)
        if deleting:
            document = _filter_custom_refinements(document, deleting)
    rows = document.get("refinements") or []
    names = await run_names(session, workflow_id, [row["run"] for row in rows])
    for row in rows:
        if name := names.get((row["lane"], row["run"])):
            row["run_name"] = name
    return document


@router.post(
    "/workflows/{workflow_id}/refinements",
    response_model=dict[str, Any],
    summary="Start a refinement from a run, by what a person typed",
    responses=_REFUSED,
)
async def start_custom_refinement(
    workflow_id: UUID, sent: CustomRefinement, press: OwnerPress, session: DbSession
) -> dict[str, Any]:
    """The records once it is asked for. The run and repository are the app's."""

    async def facts() -> dict[str, Any]:
        """The run's row, and the linked repository and folder to work in."""
        # Review note: the repository is looked up first on purpose. With neither it
        # nor the run there, either refusal is true, and Start is off without one.
        try:
            source, folder = await linked_repository(session, workflow_id, sent.lane)
        except RefinementRefused:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Link a repository to the workflow or this lane first.",
            ) from None
        return {
            **await _run_facts(session, workflow_id, sent),
            "repository_id": source.github_repo_id,
            "folder": folder,
        }

    return await press(
        "refinements", sent.model_dump(mode="json"), lane=sent.lane, read=facts
    )


@router.post(
    "/workflows/{workflow_id}/mark",
    response_model=dict[str, Any],
    summary="Mark a run refined, or put it back in line",
    responses=_REFUSED,
)
async def mark_run(sent: Mark, press: OwnerPress) -> dict[str, Any]:
    """The workflow's records once the run is marked."""
    return await press("mark", sent.model_dump(), lane=sent.lane)


@router.post(
    "/workflows/{workflow_id}/rounds/{round_id}/build/retry",
    response_model=dict[str, Any],
    summary="Start a round's approved build again, or for the first time",
    responses=_REFUSED,
)
async def retry_refinement_build(
    # The shape of the service's ids, so nothing that could name another address.
    round_id: Annotated[str, Path(pattern=f"^{ROUND_ID}$")],
    press: OwnerPress,
) -> dict[str, Any]:
    """The round's records once the build is asked for. The claim names this workflow
    alone, so the service finds no round of another."""
    return await press("build/retry", round_id=round_id, of=f"/v1/rounds/{round_id}")


@router.post(
    "/workflows/{workflow_id}/rounds/{round_id}/pull-request/retry",
    response_model=dict[str, Any],
    summary="Open the pull request of a round's finished build again",
    responses=_REFUSED,
)
async def retry_refinement_pull_request(
    round_id: Annotated[str, Path(pattern=f"^{ROUND_ID}$")],
    press: OwnerPress,
) -> dict[str, Any]:
    """The round's records once its pull request is asked for again; no build runs."""
    return await press(
        "pull-request/retry", round_id=round_id, of=f"/v1/rounds/{round_id}"
    )


@router.get(
    "/workflows/{workflow_id}/refinement-logs",
    summary="Launch progress and redacted activity for one refinement the caller owns",
    responses={
        200: {
            "description": "The format and refinement_logs document",
            "headers": {
                "Cache-Control": {"schema": {"type": "string", "const": "no-store"}}
            },
        },
        403: {"description": "A signed-in owner is required"},
        404: {"description": "Workflow or logs not found, or refinement is not set up"},
        422: {
            "description": (
                "Invalid selector. The detail is a field error list or a fixed message."
            )
        },
    },
)
async def get_refinement_logs(
    workflow_id: UUID,
    response: Response,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
    round_id: Annotated[str | None, Query(pattern=f"^{ROUND_ID}$")] = None,
    request_id: UUID | None = None,
    lane: TraceLane | None = None,
    run: TraceLane | None = None,
) -> dict[str, Any]:
    """Send exactly one of `round_id`, `request_id`, or both `lane` and `run`."""
    try:
        await require_owned_folder(session, principal, workflow_id)
    except TraceNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from None
    if (lane is None) != (run is None) or sum(
        value is not None for value in (round_id, request_id, run)
    ) != 1:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, BAD_LOG_SELECTOR)
    deleting = await open_lane_removals(session, workflow_id)
    await session.commit()
    if lane in deleting:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_LOGS)
    if round_id is not None:
        await _check_round_not_deleting(
            refinement,
            principal.user_id,
            OwnedWorkflows(principal.user_id, (workflow_id,)),
            workflow_id,
            round_id,
            deleting,
            status_code=status.HTTP_404_NOT_FOUND,
            detail=NO_SUCH_LOGS,
            missing=NO_SUCH_LOGS,
        )
    params = {
        key: str(value)
        for key, value in (
            ("round_id", round_id),
            ("request_id", request_id),
            ("lane", lane),
            ("run", run),
        )
        if value is not None
    }
    response.headers["Cache-Control"] = "no-store"
    return await refinement.read_logs(principal.user_id, workflow_id, params)


@router.get(
    "/workflows/{workflow_id}/rounds/{round_id}/patch",
    response_class=Response,
    summary="What a round's build changed, as a patch file",
    responses={200: {"content": {"text/plain": {}}}},
)
async def get_refinement_patch(
    workflow_id: UUID,
    round_id: Annotated[str, Depends(_round_id)],
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> Response:
    """For the owner, who alone could push it: a file no browser takes for a page."""
    try:
        await require_owned_folder(session, principal, workflow_id)
    except TraceNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from None
    deleting = await open_lane_removals(session, workflow_id)
    # A slow service must not hold one of the app's few database connections.
    await session.commit()
    claim = OwnedWorkflows(principal.user_id, (workflow_id,))
    if deleting:
        await _check_round_not_deleting(
            refinement,
            principal.user_id,
            claim,
            workflow_id,
            round_id,
            deleting,
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Patch not found",
            missing="Patch not found",
        )
    patch = await refinement.file(
        principal.user_id,
        claim,
        f"/v1/rounds/{round_id}/patch",
        missing="Patch not found",
    )
    return Response(
        patch,
        media_type="text/plain",
        headers={
            "Content-Disposition": f'attachment; filename="{round_id}.patch"',
            "X-Content-Type-Options": "nosniff",
        },
    )


class GroupPress(BaseModel):
    """`n` is the group's number on the page, so a page left open starts no other."""

    model_config = ConfigDict(extra="forbid")

    n: StrictInt


class MasterAgain(GroupPress):
    """The group's number and the ticked rounds, whose plans the master reads."""

    rounds: list[Annotated[str, StringConstraints(pattern=f"^{ROUND_ID}$")]]


@router.post(
    "/workflows/{workflow_id}/master",
    response_model=dict[str, Any],
    summary="Plan a group's master from what is in it now",
    responses=_REFUSED,
)
async def plan_refinement_master(sent: GroupPress, press: OwnerPress) -> dict[str, Any]:
    """The workflow's records once the master is asked for."""
    return await press("master", sent.model_dump(), workflow_wide=True)


@router.post(
    "/workflows/{workflow_id}/replan",
    response_model=dict[str, Any],
    summary="Plan a master again from the ticked rounds",
    responses=_REFUSED,
)
async def replan_refinement_master(
    sent: MasterAgain, press: OwnerPress
) -> dict[str, Any]:
    """The workflow's records once a master from those plans is asked for."""
    return await press("replan", sent.model_dump(), workflow_wide=True)


class PlanEdit(BaseModel):
    """A plan's text as a page edited it; `version` is the one it was made from."""

    model_config = ConfigDict(extra="forbid")

    plan: StrictStr
    version: StrictInt


class PlanApproval(BaseModel):
    """The version the page showed, and `plan` when its text was edited there."""

    model_config = ConfigDict(extra="forbid")

    version: StrictInt
    plan: StrictStr | None = None


# Review note: the service answers 422 where only one of the two is sent and
# saves nothing, so the app doesn't check the pair a second time.
class PlanSend(BaseModel):
    """An edited text with its version, or neither for the plan as it is saved."""

    model_config = ConfigDict(extra="forbid")

    plan: StrictStr | None = None
    version: StrictInt | None = None


RoundId = Annotated[str, Depends(_round_id)]


async def _round_press(
    press: Press,
    session: DbSession,
    workflow_id: UUID,
    round_id: str,
    action: str,
    sent: BaseModel | None = None,
) -> dict[str, Any]:
    """One press on a round, answered as its read is, with its run named."""
    body = None if sent is None else sent.model_dump(exclude_unset=True)
    of = f"/v1/rounds/{round_id}"
    document = await press(action, body, round_id=round_id, of=of, missing=NO_SUCH_PLAN)
    return await _with_run_names(session, workflow_id, document)


@router.post(
    "/workflows/{workflow_id}/rounds/{round_id}/revise",
    response_model=dict[str, Any],
    summary="Send the saved comments on a plan to a planner, which revises it",
    responses=_REFUSED,
)
async def revise_refinement_plan(
    workflow_id: UUID, round_id: RoundId, session: DbSession, press: OwnerPress
) -> dict[str, Any]:
    """The round's records once the revision is asked for."""
    return await _round_press(press, session, workflow_id, round_id, "revise")


@router.post(
    "/workflows/{workflow_id}/rounds/{round_id}/plan",
    response_model=dict[str, Any],
    summary="Save an edited plan as its newest version",
    responses=_REFUSED,
)
async def save_refinement_plan(
    workflow_id: UUID,
    round_id: RoundId,
    sent: PlanEdit,
    session: DbSession,
    press: OwnerPress,
) -> dict[str, Any]:
    """The round's records once the text is saved."""
    return await _round_press(press, session, workflow_id, round_id, "plan", sent)


@router.post(
    "/workflows/{workflow_id}/rounds/{round_id}/approve",
    response_model=dict[str, Any],
    summary="Approve a plan and build it",
    responses=_REFUSED,
)
async def approve_refinement_plan(
    workflow_id: UUID,
    round_id: RoundId,
    sent: PlanApproval,
    session: DbSession,
    press: OwnerPress,
) -> dict[str, Any]:
    """The round's records once approved. An edit is saved with it, or neither."""
    return await _round_press(press, session, workflow_id, round_id, "approve", sent)


@router.post(
    "/workflows/{workflow_id}/rounds/{round_id}/send",
    response_model=dict[str, Any],
    summary="Send a lane's reviewed plan to its group's master",
    responses=_REFUSED,
)
async def send_refinement_plan(
    workflow_id: UUID,
    round_id: RoundId,
    sent: PlanSend,
    session: DbSession,
    press: OwnerPress,
) -> dict[str, Any]:
    """The round's records once sent. A saved edit stays if the send is refused."""
    return await _round_press(press, session, workflow_id, round_id, "send", sent)


class PointComment(BaseModel):
    """What the reader typed on one point of a plan. An empty text removes the draft."""

    model_config = ConfigDict(extra="forbid")

    item: StrictStr
    text: StrictStr


@router.post(
    "/workflows/{workflow_id}/rounds/{round_id}/comments",
    response_model=dict[str, Any],
    summary="Save or remove the caller's draft comment on one point of a plan",
    responses=_REFUSED,
)
async def save_plan_comment(
    workflow_id: UUID,
    round_id: Annotated[str, Depends(_round_id)],
    sent: PointComment,
    session: DbSession,
    press: OwnerPress,
) -> dict[str, Any]:
    """The round's records once the draft is kept. The claim names this workflow alone,
    so the service finds no round of another."""
    document = await press(
        "comments",
        sent.model_dump(),
        round_id=round_id,
        of=f"/v1/rounds/{round_id}",
        missing=NO_SUCH_PLAN,
    )
    return await _with_run_names(session, workflow_id, document)


NO_SUCH_EVAL = "Eval not found"
#: An eval route's 404, in place of the router's, which speaks of a workflow.
_NO_EVAL: dict[int | str, dict[str, Any]] = {
    404: {"description": "Eval not found, or refinement is not set up"}
}


def _eval_id(eval_id: str) -> str:
    """An eval's id from a page's address, which the service shapes as a round's."""
    if not re.fullmatch(ROUND_ID, eval_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)
    return eval_id


EvalId = Annotated[str, Depends(_eval_id)]


def _own(user_id: str) -> OwnedWorkflows:
    """The claim for *user_id*'s own evals: it names them as owner, and no workflow."""
    return OwnedWorkflows(user_id, ())


@router.get(
    "/evals",
    response_model=dict[str, Any],
    summary="The caller's evals, newest first",
    responses=_NO_EVAL,
)
async def list_refinement_evals(
    principal: CurrentUser, refinement: Refinement, before: str = ""
) -> dict[str, Any]:
    """The service's page of the caller's evals: those made before the eval *before*."""
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        "/v1/evals",
        {"before": before} if before else None,
        missing=NO_SUCH_EVAL,
    )


@router.get(
    "/evals/{eval_id}",
    response_model=dict[str, Any],
    summary="One of the caller's evals with its tasks and gate rounds",
    responses=_NO_EVAL,
)
async def get_refinement_eval(
    eval_id: EvalId, principal: CurrentUser, refinement: Refinement
) -> dict[str, Any]:
    """The service's document for one eval. Another's reads as one that isn't there."""
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        f"/v1/evals/{eval_id}",
        missing=NO_SUCH_EVAL,
    )


#: The refinement service's list bounds for its Eval library (STA-1860).
_LIBRARY_PAGE_MAX = 500
_LIBRARY_UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_LIBRARY_STATUS = Literal["gated", "held", "not_gated", "no_gate", "setup_draft"]
_LIBRARY_PUBLISHED = Literal["published", "with_pr", "unpublished"]
_LIBRARY_FILES = Literal["available", "still_running", "files_lost"]


def _library_task_id(task_id: str) -> str:
    """A library task's deterministic UUID from a page's address."""
    if not re.fullmatch(_LIBRARY_UUID, task_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)
    return task_id


LibraryTaskId = Annotated[str, Depends(_library_task_id)]


@router.get(
    "/eval-library",
    response_model=dict[str, Any],
    summary="The caller's Eval library, newest first",
    responses=_NO_EVAL,
)
async def list_refinement_eval_library(
    principal: CurrentUser,
    refinement: Refinement,
    before: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=_LIBRARY_PAGE_MAX)] = None,
    q: Text | None = None,
    project: Text | None = None,
    workflow: Text | None = None,
    task_status: Annotated[_LIBRARY_STATUS | None, Query(alias="status")] = None,
    published: _LIBRARY_PUBLISHED | None = None,
    files: _LIBRARY_FILES | None = None,
) -> dict[str, Any]:
    """The service's page of the caller's Eval library tasks and project summaries."""
    if before is not None and not re.fullmatch(_LIBRARY_UUID, before):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)
    params: dict[str, str | int | list[str]] = {}
    if before is not None:
        params["before"] = before
    if limit is not None:
        params["limit"] = limit
    if q is not None:
        params["q"] = q
    if project is not None:
        params["project"] = project
    if workflow is not None:
        params["workflow"] = workflow
    if task_status is not None:
        params["status"] = task_status
    if published is not None:
        params["published"] = published
    if files is not None:
        params["files"] = files
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        "/v1/eval-library",
        params or None,
        missing=NO_SUCH_EVAL,
    )


@router.get(
    "/eval-library/{task_id}",
    response_model=dict[str, Any],
    summary="One task of the caller's Eval library by UUID",
    responses=_NO_EVAL,
)
async def get_refinement_eval_library_task(
    task_id: LibraryTaskId, principal: CurrentUser, refinement: Refinement
) -> dict[str, Any]:
    """The service's detail for one owner library task. Another's reads as missing."""
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        f"/v1/eval-library/{task_id}",
        missing=NO_SUCH_EVAL,
    )


@router.get(
    "/eval-library/{source}/variation",
    response_model=dict[str, Any],
    summary="Editable settings for a variation of the caller's eval or library task",
    responses=_NO_EVAL,
)
async def get_refinement_eval_variation(
    source: str, principal: CurrentUser, refinement: Refinement
) -> dict[str, Any]:
    """Read the saved settings by library task UUID or eval ID for the owner alone."""
    if not re.fullmatch(_LIBRARY_UUID, source) and not re.fullmatch(
        r"eval-[0-9a-f]{16}", source
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        f"/v1/eval-library/{source}/variation",
        missing=NO_SUCH_EVAL,
    )


ArtifactSection = Literal[
    "eval-plans", "edd", "state-packs", "eval-builds", "state-items"
]
ArtifactId = Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9._-]*$")]
_REVISION_PATTERN = r"^[0-9a-f]{64}$"
ArtifactRevision = Annotated[str, Query(pattern=_REVISION_PATTERN)]
ArtifactText = Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")]
_ARTIFACT_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"description": "Sign-in required"},
    404: {"description": "Eval artifact not found, or refinement is not set up"},
    409: {"description": "Revision changed or artifact unavailable"},
    422: _REFUSED[422],
}


def _artifact_owner(principal: CurrentUser, response: Response) -> OwnedWorkflows:
    """Scope saved artifacts to the caller and keep responses out of caches."""
    response.headers["Cache-Control"] = "no-store"
    return _own(principal.user_id)


ArtifactOwner = Annotated[OwnedWorkflows, Depends(_artifact_owner)]


@router.get("/eval-artifacts", responses=_ARTIFACT_RESPONSES)
async def list_eval_artifacts(
    owner: ArtifactOwner,
    refinement: Refinement,
    section: ArtifactSection | None = None,
    q: ArtifactText | None = None,
    before: str | None = None,
    limit: Annotated[int | None, Query(ge=1)] = None,
    include_sections: Annotated[list[str] | None, Query()] = None,
) -> dict[str, Any]:
    """List the caller's saved artifacts, with counts and the next page cursor."""
    params: dict[str, str | int | list[str]] = {}
    if section is not None:
        params["section"] = section
    if q is not None:
        params["q"] = q
    if before is not None:
        params["before"] = before
    if limit is not None:
        params["limit"] = limit
    if include_sections is not None:
        params["include_sections"] = include_sections
    return await refinement.read_artifact(owner, "/v1/eval-artifacts", params)


@router.get("/eval-artifacts/{section}/{id}", responses=_ARTIFACT_RESPONSES)
async def get_eval_artifact(
    owner: ArtifactOwner,
    refinement: Refinement,
    section: ArtifactSection,
    id: ArtifactId,
) -> dict[str, Any]:
    """Read the current manifest for one saved artifact."""
    return await refinement.read_artifact(owner, f"/v1/eval-artifacts/{section}/{id}")


@router.get("/eval-artifacts/{section}/{id}/file", responses=_ARTIFACT_RESPONSES)
async def get_eval_artifact_file(
    owner: ArtifactOwner,
    refinement: Refinement,
    section: ArtifactSection,
    id: ArtifactId,
    revision: ArtifactRevision,
    path: ArtifactText,
) -> dict[str, Any]:
    """Preview a file listed in the selected revision."""
    return await refinement.read_artifact(
        owner,
        f"/v1/eval-artifacts/{section}/{id}/file",
        {"revision": revision, "path": path},
    )


async def _artifact_archive(
    owner: ArtifactOwner,
    refinement: Refinement,
    section: ArtifactSection,
    id: ArtifactId,
    revision: ArtifactRevision,
) -> AsyncIterator[OpenArchive]:
    """Close the service stream when the response ends, including on disconnect."""
    archive = await refinement.artifact_archive(
        owner, f"/v1/eval-artifacts/{section}/{id}/archive", revision
    )
    try:
        yield archive
    finally:
        with CancelScope(shield=True):
            await archive.aclose()


@router.get(
    "/eval-artifacts/{section}/{id}/archive",
    response_class=StreamingResponse,
    responses={
        **_ARTIFACT_RESPONSES,
        200: {
            "content": {
                "application/gzip": {"schema": {"type": "string", "format": "binary"}}
            }
        },
    },
)
async def download_eval_artifact(
    archive: Annotated[OpenArchive, Depends(_artifact_archive)],
) -> StreamingResponse:
    """Download a saved artifact as a gzip-compressed tar at its current revision."""
    return StreamingResponse(
        archive.pieces,
        media_type="application/gzip",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": 'attachment; filename="artifact.tar.gz"',
            "X-Content-Type-Options": "nosniff",
        },
    )


_ARTIFACT_WRITE_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_ARTIFACT_RESPONSES,
    403: {"description": "A signed-in browser session is required"},
    409: {
        "description": "A newer draft, a refusal sentence or "
        + ", ".join(ARTIFACT_CONFLICTS),
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "required": ["detail"],
                    "properties": {
                        "detail": {
                            "oneOf": [
                                {"type": "string"},
                                {
                                    "type": "object",
                                    "required": ["error", "summary", "version"],
                                    "properties": {
                                        "error": {"const": "newer_version"},
                                        "summary": {"type": "string"},
                                        "version": {"type": "integer"},
                                    },
                                },
                            ]
                        }
                    },
                }
            }
        },
    },
}


class ArtifactWrite(BaseModel):
    """Identify one owner request across retries."""

    model_config = ConfigDict(extra="forbid", strict=True)

    request_id: Annotated[UUID, Field(strict=False)]


class SaveEvalPlan(ArtifactWrite):
    """Select a draft version and the contents of its saved copy."""

    expected_version: Annotated[int, Field(ge=0)]
    artifact_id: str | None = None
    include_scaffold: bool = True
    state_pack_id: str | None = Field(
        default=None, validation_alias=AliasChoices("state_pack_id", "state_pack")
    )
    gym_id: str | None = None
    world: Literal["captured", "invented"] | None = None


class SaveEddArtifact(ArtifactWrite):
    """Select a saved copy of an EDD board and its optional scaffold."""

    artifact_id: str | None = None
    include_scaffold: bool = True
    port_base: PortBase | None = None


class DeleteEvalArtifact(ArtifactWrite):
    """Confirm removal of one exact revision."""

    confirm: Literal[True]
    expected_version: str = Field(
        pattern=_REVISION_PATTERN,
        validation_alias=AliasChoices("expected_version", "revision"),
    )

    @field_validator("confirm", mode="before")
    @classmethod
    def confirmed(cls, value: object) -> Literal[True]:
        """Require JSON true because numeric ones also compare equal to True."""
        if value is not True:
            raise ValueError("Confirm removal with true")
        return True


async def _artifact_press(
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
    path: str,
    sent: ArtifactWrite,
) -> dict[str, Any]:
    """Keep an omitted pack distinct from an explicit null in the owner's request."""
    return await _eval_press(
        principal.user_id,
        session,
        refinement,
        f"/v1/eval-artifacts/{path}",
        "artifact",
        sent.model_dump(mode="json", exclude_unset=True),
        missing=NO_SUCH_ARTIFACT,
    )


# STA-2092 (2027-01-01): the service rejected a 16,783,290-byte gzip
# with 413 in a local test. Reject it before forwarding the excess.
_STATE_ARCHIVE_BYTES = 16 * 1024**2
_PACK_TOO_LARGE = "Compressed State Packs cannot exceed 16 MiB"
_ITEMS_TOO_LARGE = "Compressed State Items archives cannot exceed 16 MiB"
_STATE_ARCHIVE_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "application/gzip": {"schema": {"type": "string", "format": "binary"}}
        },
    }
}


async def _pack_uploader(
    request: Request, principal: CurrentUser, session: DbSession, services: CoreServices
) -> str:
    """Authorize the session or personal key before validating upload parameters."""
    key = presented_api_key(request)
    if key is not None:
        prefix = services.settings.identity.api_key_prefix
        if not principal_has_any_role(
            principal, (Role.CONTRIBUTOR,)
        ) or not await key_opens_workflow(session, key, prefix, None):
            raise HTTPException(403, "Use a personal API key with push access")
        await session.commit()
    return principal.user_id


_PackUploader = Annotated[str, Depends(_pack_uploader)]
_PACK_UPLOADS = "/eval-artifacts/state-packs/{pack_id}/uploads"
_PACK_UPLOAD_UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_PackUploadId = Annotated[str, Path(pattern=_PACK_UPLOAD_UUID)]
_PackUploadRequestId = Annotated[str, Query(pattern=_PACK_UPLOAD_UUID)]
# STA-2133 (2027-01-02): match the companion's 413 metadata boundary.
_PACK_UPLOAD_BYTES = 1024**2
_PACK_UPLOAD_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"description": "Sign-in required"},
    403: {"description": "Requires a session or personal key with push access"},
    404: {"description": "State Pack upload not found, or refinement is not set up"},
    409: {
        "description": "Upload conflict, expiry or missing blobs",
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "required": ["detail"],
                    "properties": {
                        "detail": {
                            "oneOf": [
                                {"type": "string"},
                                {
                                    "type": "object",
                                    "required": ["error", "needed"],
                                    "properties": {
                                        "error": {"const": "upload_incomplete"},
                                        "needed": {
                                            "type": "array",
                                            "items": {
                                                "type": "object",
                                                "required": ["sha256", "bytes"],
                                                "properties": {
                                                    "sha256": {
                                                        "type": "string",
                                                        "pattern": _REVISION_PATTERN,
                                                    },
                                                    "bytes": {
                                                        "type": "integer",
                                                        "minimum": 0,
                                                    },
                                                },
                                            },
                                        },
                                    },
                                },
                            ]
                        }
                    },
                }
            }
        },
    },
    413: {"description": "Upload JSON exceeds 1 MiB"},
    422: {"description": "Invalid upload request"},
    503: {"description": "Refinement or storage unavailable"},
}


def _pack_upload_json(field: str | None = None) -> dict[str, Any]:
    """Document control JSON without decoding it in the app."""
    schema: dict[str, Any] = {"type": "object"}
    if field:
        pattern = _REVISION_PATTERN if field == "sha256" else _PACK_UPLOAD_UUID
        schema.update(
            properties={field: {"type": "string", "pattern": pattern}},
            required=[field],
            additionalProperties=False,
        )
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": schema}},
        }
    }


async def _pack_upload_body(request: Request, response: Response) -> bytes:
    """Read bounded control JSON without collapsing duplicate keys."""
    response.headers["Cache-Control"] = "no-store"
    media = request.headers.get("content-type", "").partition(";")[0].strip()
    if media.lower() != "application/json":
        raise HTTPException(422, "bad_request")
    for value in request.headers.getlist("content-length"):
        if not value.isascii() or not value.isdecimal():
            raise HTTPException(422, "bad_request")
        digits = value.lstrip("0")
        if (
            len(digits) > len(str(_PACK_UPLOAD_BYTES))
            or int(digits or "0") > _PACK_UPLOAD_BYTES
        ):
            raise HTTPException(413, "archive_too_large")
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > _PACK_UPLOAD_BYTES:
                raise HTTPException(413, "archive_too_large")
            body.extend(chunk)
    except ClientDisconnect:
        raise HTTPException(422, "bad_request") from None
    return bytes(body)


@router.post(
    _PACK_UPLOADS, responses=_PACK_UPLOAD_RESPONSES, openapi_extra=_pack_upload_json()
)
async def open_state_pack_upload(
    request: Request,
    response: Response,
    user_id: _PackUploader,
    refinement: Refinement,
    pack_id: ArtifactId,
    request_id: _PackUploadRequestId,
) -> dict[str, Any]:
    """Open or recover an upload using the original State Pack manifest."""
    return await refinement.write_pack_upload(
        _own(user_id),
        f"/v1/eval-artifacts/state-packs/{pack_id}/uploads?request_id={request_id}",
        await _pack_upload_body(request, response),
    )


@router.post(
    _PACK_UPLOADS + "/{upload_id}/target",
    responses=_PACK_UPLOAD_RESPONSES,
    openapi_extra=_pack_upload_json("sha256"),
)
async def state_pack_upload_target(
    request: Request,
    response: Response,
    user_id: _PackUploader,
    refinement: Refinement,
    pack_id: ArtifactId,
    upload_id: _PackUploadId,
    request_id: _PackUploadRequestId,
) -> dict[str, Any]:
    """Request a short-lived PUT for a missing digest."""
    return await refinement.write_pack_upload(
        _own(user_id),
        f"/v1/eval-artifacts/state-packs/{pack_id}/uploads/{upload_id}/target?request_id={request_id}",
        await _pack_upload_body(request, response),
    )


@router.post(
    _PACK_UPLOADS + "/{upload_id}/finalize",
    responses=_PACK_UPLOAD_RESPONSES,
    openapi_extra=_pack_upload_json("request_id"),
)
async def finalize_state_pack_upload(
    request: Request,
    response: Response,
    user_id: _PackUploader,
    session: DbSession,
    refinement: Refinement,
    pack_id: ArtifactId,
    upload_id: _PackUploadId,
) -> dict[str, Any]:
    """Commit verified State Pack files or return the existing receipt."""

    async def tell() -> None:
        """Refresh the owner's eval pages after commit or an ambiguous outcome."""
        await _tell_eval_pages(session, user_id)

    return await refinement.write_pack_upload(
        _own(user_id),
        f"/v1/eval-artifacts/state-packs/{pack_id}/uploads/{upload_id}/finalize",
        await _pack_upload_body(request, response),
        changed=tell,
    )


@router.post(
    _PACK_UPLOADS + "/{upload_id}/cancel",
    responses=_PACK_UPLOAD_RESPONSES,
    openapi_extra=_pack_upload_json("request_id"),
)
async def cancel_state_pack_upload(
    request: Request,
    response: Response,
    user_id: _PackUploader,
    refinement: Refinement,
    pack_id: ArtifactId,
    upload_id: _PackUploadId,
) -> dict[str, Any]:
    """Cancel staged uploads or return the receipt if publication won."""
    return await refinement.write_pack_upload(
        _own(user_id),
        f"/v1/eval-artifacts/state-packs/{pack_id}/uploads/{upload_id}/cancel",
        await _pack_upload_body(request, response),
    )


async def _pack_chunks(
    request: Request, label: str, too_large: str
) -> AsyncIterator[bytes]:
    """Count the bytes received even when the sender omits Content-Length."""
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > _STATE_ARCHIVE_BYTES:
                raise HTTPException(413, too_large)
            yield chunk
    except ClientDisconnect:
        raise HTTPException(422, f"{label} upload interrupted") from None


@router.post(
    "/eval-artifacts/state-packs/{pack_id}/save",
    responses={
        **_ARTIFACT_WRITE_RESPONSES,
        403: {"description": "Requires a session or personal key with push access"},
        413: {"description": _PACK_TOO_LARGE},
    },
    openapi_extra=_STATE_ARCHIVE_BODY,
)
async def save_state_pack_artifact(
    request: Request,
    user_id: Annotated[str, Depends(_pack_uploader)],
    session: DbSession,
    refinement: Refinement,
    pack_id: ArtifactId,
    request_id: UUID,
) -> dict[str, Any]:
    """Stream a gzip tar to the caller's State Pack library."""
    return await _save_state_archive(
        request,
        user_id,
        session,
        refinement,
        f"state-packs/{pack_id}/save?request_id={request_id}",
        label="State Pack",
        too_large=_PACK_TOO_LARGE,
    )


@router.post(
    "/eval-artifacts/state-items/{item_id}/save",
    responses={
        **_ARTIFACT_WRITE_RESPONSES,
        413: {"description": _ITEMS_TOO_LARGE},
    },
    openapi_extra=_STATE_ARCHIVE_BODY,
)
async def save_state_items_artifact(
    request: Request,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
    item_id: ArtifactId,
    request_id: UUID,
) -> dict[str, Any]:
    """Stream a gzip tar of manual fixtures to the caller's library."""
    return await _save_state_archive(
        request,
        principal.user_id,
        session,
        refinement,
        f"state-items/{item_id}/save?request_id={request_id}",
        label="State Items archive",
        too_large=_ITEMS_TOO_LARGE,
    )


async def _save_state_archive(
    request: Request,
    user_id: str,
    session: DbSession,
    refinement: Refinement,
    path: str,
    *,
    label: str,
    too_large: str,
) -> dict[str, Any]:
    """Validate the gzip request and stream it under the owner's claim."""
    media = request.headers.get("content-type", "").partition(";")[0].strip()
    if media.lower() != "application/gzip":
        raise HTTPException(422, f"Send a {label} as application/gzip")
    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.isdecimal():
            raise HTTPException(422, "Invalid Content-Length")
        digits = declared.lstrip("0")
        if (
            len(digits) > len(str(_STATE_ARCHIVE_BYTES))
            or int(digits or "0") > _STATE_ARCHIVE_BYTES
        ):
            raise HTTPException(413, too_large)
    return await _eval_press(
        user_id,
        session,
        refinement,
        f"/v1/eval-artifacts/{path}",
        "artifact",
        missing=NO_SUCH_ARTIFACT,
        gzip_body=_pack_chunks(request, label, too_large),
    )


@router.post(
    "/eval-artifacts/eval-plans/{plan_id}/save", responses=_ARTIFACT_WRITE_RESPONSES
)
async def save_eval_plan_artifact(
    plan_id: Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9_-]*$")],
    sent: SaveEvalPlan,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Save a copy of the owner's selected draft version."""
    return await _artifact_press(
        principal, session, refinement, f"eval-plans/{plan_id}/save", sent
    )


@router.post("/eval-artifacts/edd/{board_id}/save", responses=_ARTIFACT_WRITE_RESPONSES)
async def save_edd_artifact(
    principal: SessionUser,
    board_id: BoardId,
    sent: SaveEddArtifact,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Save the owner's EDD board to the Eval library."""
    return await _artifact_press(
        principal, session, refinement, f"edd/{board_id}/save", sent
    )


@router.post(
    "/eval-artifacts/eval-builds/{task_id}/save", responses=_ARTIFACT_WRITE_RESPONSES
)
async def save_eval_build_artifact(
    task_id: UUID,
    sent: ArtifactWrite,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Save the owner's selected Eval library task."""
    return await _artifact_press(
        principal, session, refinement, f"eval-builds/{task_id}/save", sent
    )


@router.post(
    "/eval-artifacts/{section}/{id}/delete", responses=_ARTIFACT_WRITE_RESPONSES
)
async def delete_eval_artifact(
    section: ArtifactSection,
    id: ArtifactId,
    sent: DeleteEvalArtifact,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Delete the saved copy at the revision the owner confirmed."""
    return await _artifact_press(
        principal, session, refinement, f"{section}/{id}/delete", sent
    )


@router.get(
    "/evals/{eval_id}/reasons",
    response_model=dict[str, Any],
    summary="Why the rounds of one of the caller's evals ended as they did",
    responses=_NO_EVAL,
)
async def get_refinement_eval_reasons(
    eval_id: EvalId, principal: CurrentUser, refinement: Refinement
) -> dict[str, Any]:
    """Each draft's setup lines, and each round's problems and failed criteria."""
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        f"/v1/evals/{eval_id}/reasons",
        missing=NO_SUCH_EVAL,
    )


@router.get(
    "/evals/{eval_id}/map",
    response_model=dict[str, Any],
    summary="The map one of the caller's evals made of its team's workflow",
    responses=_NO_EVAL,
)
async def get_refinement_eval_map(
    eval_id: EvalId, principal: CurrentUser, refinement: Refinement
) -> dict[str, Any]:
    """Its files, members, start, gym, facts and open questions, or a null map."""
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        f"/v1/evals/{eval_id}/map",
        missing=NO_SUCH_EVAL,
    )


def _task_id(task: str) -> str:
    """A task's id from the eval's record, which can name no other address."""
    if not re.fullmatch(ROUND_ID, task):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)
    return task


TaskId = Annotated[str, Depends(_task_id)]


@router.get(
    "/evals/{eval_id}/tasks/{task}/files",
    response_model=dict[str, Any],
    summary="The files of one task of the caller's eval, or the text of one",
    responses=_NO_EVAL,
)
async def get_refinement_eval_files(
    eval_id: EvalId,
    task: TaskId,
    principal: CurrentUser,
    refinement: Refinement,
    path: str | None = None,
) -> dict[str, Any]:
    """The task's file names and sizes, or with *path* the file listed under it."""
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        f"/v1/evals/{eval_id}/tasks/{task}/files",
        None if path is None else {"path": path},
        missing=NO_SUCH_EVAL,
    )


async def _ask_as_owner[T](
    principal: CurrentUser,
    session: DbSession,
    ask: Callable[[OwnedWorkflows], Awaitable[T]],
) -> T:
    """What *ask* answers for the claim that names the eval's workflow, or 404."""
    # The service answers only a claim that names the eval's workflow, and no record
    # says which that is, so the caller's own are named, one claim's worth at a time.
    readable = await readable_workflow_owners(session, principal)
    await session.commit()
    for part in for_claims(row for row in readable if row[0] == principal.user_id):
        try:
            return await ask(part)
        except HTTPException as exc:
            if exc.status_code != status.HTTP_404_NOT_FOUND:
                raise
    raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)


@router.get(
    "/evals/{eval_id}/target",
    response_model=dict[str, Any],
    summary="The repository a task of the caller's eval would be published to",
    responses={409: {"description": "The repository can't be reached"}, **_NO_EVAL},
)
async def get_refinement_eval_target(
    eval_id: EvalId,
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The repository as the service knows it now, and whether it is public."""
    return await _ask_as_owner(
        principal,
        session,
        lambda part: refinement.read(
            principal.user_id,
            part,
            f"/v1/evals/{eval_id}/target",
            missing=NO_SUCH_EVAL,
            refusable=True,
        ),
    )


async def _tell_eval_pages(session: DbSession, user_id: str) -> None:
    """Commit the notice for the caller's eval pages, which is when it goes out."""
    await notify_refinement(session, evals_of=user_id)
    await session.commit()


async def _eval_press(
    user_id: str,
    session: DbSession,
    refinement: Refinement,
    path: str,
    action: str,
    body: dict[str, Any] | None = None,
    *,
    claim: OwnedWorkflows | None = None,
    missing: str = NO_SUCH_EVAL,
    team_problems: bool = False,
    gzip_body: AsyncIterator[bytes] | None = None,
) -> dict[str, Any]:
    """One press on the caller's own eval, and its pages told once."""
    told = False

    async def tell(_rounds: list[str]) -> None:
        """Send the notice and remember that the service asked for it."""
        nonlocal told
        told = True
        await _tell_eval_pages(session, user_id)

    document = await refinement.write(
        user_id,
        claim or _own(user_id),
        path,
        body,
        tell,
        unhurried=_starts_work(action, body),
        missing=missing,
        team_problems=team_problems,
        artifact_write=action == "artifact",
        gzip_body=gzip_body,
    )
    # An answer may name no change for an eval, which has no workflow, so the pages
    # are told here, unless the answer's own naming already told them.
    if not told:
        await tell([])
    return document


class EvalRetry(BaseModel):
    """A UUID, local credential picks and changed limits. Null resets a limit."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    roles: dict[RoleName, UUID | None] = {}
    builder_timeout_minutes: StrictInt | None = None
    plan_timeout_minutes: StrictInt | None = None
    create_timeout_minutes: StrictInt | None = None
    repair_timeout_minutes: StrictInt | None = None
    review_timeout_minutes: StrictInt | None = None
    image_timeout_minutes: StrictInt | None = None
    verifier_timeout_minutes: StrictInt | None = None
    max_tasks: StrictInt | None = None
    repair_rounds: StrictInt | None = None


async def _team_form(
    eval_id: str,
    kind: Literal["retry", "resume"],
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
) -> tuple[dict[str, Any], OwnedWorkflows]:
    """The service's form for the parent, and the claim that found it."""

    async def read(part: OwnedWorkflows) -> tuple[dict[str, Any], OwnedWorkflows]:
        """Keep the matching claim for the round read."""
        document = await refinement.read(
            principal.user_id,
            part,
            f"/v1/evals/{eval_id}/{kind}-form",
            missing=NO_SUCH_EVAL,
        )
        return document, part

    document, claim = await _ask_as_owner(principal, session, read)
    form = document.get(f"{kind}_form")
    if not isinstance(form, dict) or form.get("parent") != eval_id:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, UNAVAILABLE)
    round_id = form.get("round")
    if not isinstance(round_id, str) or not re.fullmatch(ROUND_ID, round_id):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, UNAVAILABLE)
    return document, claim


def _with_scope(
    document: dict[str, Any], scope: tuple[UUID, str, str | None] | None
) -> dict[str, Any]:
    """*document* with the workflow and lane whose sign-ins its form offers."""
    workflow_id, name, lane = scope or (None, None, None)
    return {
        **document,
        "workflow_id": workflow_id and str(workflow_id),
        "workflow_name": name,
        "lane": lane,
    }


async def _retry_form(
    eval_id: str,
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
    *,
    starting: bool,
) -> tuple[dict[str, Any], UUID]:
    """Check the parent round and return its retry form and owning workflow."""
    document, claim = await _team_form(eval_id, "retry", principal, session, refinement)
    scope = await _eval_round_scope(
        document["retry_form"]["round"],
        claim,
        principal,
        session,
        refinement,
        starting=starting,
    )
    if scope is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)
    return _with_scope(document, scope), scope[0]


async def _eval_round_scope(
    round_id: str,
    claim: OwnedWorkflows,
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
    *,
    starting: bool,
    optional: bool = False,
) -> tuple[UUID, str, str | None] | None:
    """Find the owner's round and lane, optionally tolerating an unavailable read."""
    try:
        plan = await refinement.read(
            principal.user_id, claim, f"/v1/rounds/{round_id}", missing=NO_SUCH_EVAL
        )
    except HTTPException as exc:
        if optional and exc.status_code in (404, 503):
            return None
        raise
    owned = {str(w): w for w in claim.workflow_ids}
    for record in plan.get("rounds") or []:
        if record.get("id") != round_id or record.get("workflow") not in owned:
            continue
        workflow_id = owned[record["workflow"]]
        if starting:
            try:
                folder = await require_owned_folder(session, principal, workflow_id)
            except TraceNotFound as exc:
                raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL) from exc
            name = folder.name
        else:
            found = await session.scalar(
                sa.select(TraceFolder.name).where(
                    TraceFolder.folder_id == workflow_id,
                    TraceFolder.owner_id == principal.user_id,
                )
            )
            if found is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)
            name = found
        if _round_hides_lane(record, await open_lane_removals(session, workflow_id)):
            if starting:
                raise HTTPException(status.HTTP_409_CONFLICT, LANE_DELETING)
            raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)
        return workflow_id, name, record.get("lane")
    raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)


async def _reserve_picks(
    session: DbSession,
    owner: str,
    workflow_id: UUID,
    sent: EvalRetry | EvalResume,
    form: dict[str, Any],
    *,
    gateway: bool,
) -> None:
    """Keep the picks of an offered form, each on the CLI its role is fixed to."""
    roles = form.get("roles")
    if not isinstance(roles, dict):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, UNAVAILABLE)
    if sent.roles.keys() - roles.keys():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown role")
    # Review note: the service names a CLI for every role of an offered form.
    try:
        await reserve_eval_choices(
            session,
            owner,
            workflow_id,
            sent.id,
            {role: (roles[role]["cli"], key) for role, key in sent.roles.items()},
            gateway=gateway,
        )
    except RefinementRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@router.get(
    "/evals/{eval_id}/retry-form",
    summary="The owner's fixed team build settings, credential scope and retry limits",
    responses=_NO_EVAL,
)
async def get_eval_retry_form(
    eval_id: EvalId, principal: CurrentUser, session: DbSession, refinement: Refinement
) -> dict[str, Any]:
    """Read the service's retry offer or refusal for this owner."""
    document, _ = await _retry_form(
        eval_id, principal, session, refinement, starting=False
    )
    return document


@router.post(
    "/evals/{eval_id}/retry",
    summary="Retry a team build with optional sign-ins or keys for its fixed roles",
    responses={**_REFUSED, **_NO_EVAL},
)
async def retry_refinement_eval(
    eval_id: EvalId,
    sent: EvalRetry,
    principal: SessionUser,
    gateway: GatewayAvailable,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Let the service start the retry or return the child of a previous submission."""
    document, workflow_id = await _retry_form(
        eval_id, principal, session, refinement, starting=True
    )
    form = document["retry_form"]
    if form.get("refused"):
        try:
            await check_eval_choices(
                session,
                workflow_id,
                sent.id,
                {role: (None, key) for role, key in sent.roles.items()},
            )
        except RefinementRefused as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    else:
        await _reserve_picks(
            session, principal.user_id, workflow_id, sent, form, gateway=gateway
        )
    # Review note: Release before HTTP. New jobs recheck removals under FOR SHARE.
    await session.commit()
    return await _eval_press(
        principal.user_id,
        session,
        refinement,
        f"/v1/evals/{eval_id}/retry",
        "evals",
        sent.model_dump(mode="json", exclude={"roles"}, exclude_unset=True),
        claim=OwnedWorkflows(principal.user_id, (workflow_id,)),
    )


class EvalDecision(BaseModel):
    """The action and the repository the owner saw when confirming publication."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["accept", "take", "drop", "setup"]
    repository: Text | None = None
    repository_id: GithubRepositoryId | None = None


@router.post(
    "/evals/{eval_id}/tasks/{task}/decision",
    response_model=dict[str, Any],
    summary="Accept, take, drop or open a setup PR for one task of the caller's eval",
    responses={**_REFUSED, **_NO_EVAL},
)
async def decide_refinement_eval_task(
    eval_id: EvalId,
    task: TaskId,
    sent: EvalDecision,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The eval's records with the decision made or under way, or the service's
    sentence."""
    return await _eval_press(
        principal.user_id,
        session,
        refinement,
        f"/v1/evals/{eval_id}/tasks/{task}/decision",
        "decision",
        sent.model_dump(exclude_none=True),
    )


@router.post(
    "/evals/{eval_id}/cancel",
    response_model=dict[str, Any],
    summary="Cancel one of the caller's evals",
    responses={**_REFUSED, **_NO_EVAL},
)
async def cancel_refinement_eval(
    eval_id: EvalId,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The eval's records once it is asked to stop, or the service's sentence."""
    return await _eval_press(
        principal.user_id,
        session,
        refinement,
        f"/v1/evals/{eval_id}/cancel",
        "cancel",
    )


class EvalResume(BaseModel):
    """A UUID, local credential picks and changed limits. Null clears a limit."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    roles: dict[RoleName, UUID | None] = {}
    builder_timeout_minutes: Annotated[StrictInt, Field(ge=1)] | None = None
    map_timeout_minutes: Annotated[StrictInt, Field(ge=0)] | None = None


@router.get(
    "/evals/{eval_id}/resume-form",
    response_model=dict[str, Any],
    summary="Whether one of the caller's team evals can resume from its saved draft",
    responses=_NO_EVAL,
)
async def get_refinement_eval_resume_form(
    eval_id: EvalId,
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The service's resume offer or refusal, with its round's workflow and lane."""
    document, claim = await _team_form(
        eval_id, "resume", principal, session, refinement
    )
    form = document["resume_form"]
    scope = await _eval_round_scope(
        form["round"],
        claim,
        principal,
        session,
        refinement,
        starting=False,
        optional=bool(form.get("refused")),
    )
    return _with_scope(document, scope)


@router.post(
    "/evals/{eval_id}/resume",
    response_model=dict[str, Any],
    summary="Resume one of the caller's unfinished team evals from its saved draft",
    responses={**_REFUSED, **_NO_EVAL},
)
async def resume_refinement_eval(
    eval_id: EvalId,
    sent: EvalResume,
    principal: SessionUser,
    gateway: GatewayAvailable,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The resumed eval's records, the same ones when the request is sent again."""
    document, claim = await _team_form(
        eval_id, "resume", principal, session, refinement
    )
    form = document["resume_form"]
    # Review note: a refused form starts nothing, so only a lost answer can come of it,
    # and neither the round nor a pick may stand in its way. An offered form checks both
    # for a repeat too: the page keeps the request, so it can go again once they pass.
    if not form.get("refused"):
        scope = await _eval_round_scope(
            form["round"], claim, principal, session, refinement, starting=True
        )
        if scope is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)
        claim = OwnedWorkflows(principal.user_id, (scope[0],))
        await _reserve_picks(
            session, principal.user_id, scope[0], sent, form, gateway=gateway
        )
        await session.commit()
    return await _eval_press(
        principal.user_id,
        session,
        refinement,
        f"/v1/evals/{eval_id}/resume",
        "resume",
        sent.model_dump(mode="json", exclude={"roles"}, exclude_unset=True),
        claim=claim,
    )


@app_owned_router.get(
    "/databases",
    summary="List all team database connections saved for workflows the caller owns",
)
async def list_workflow_databases(
    principal: CurrentUser, session: DbSession
) -> list[OwnedWorkflowDatabaseRead]:
    """Owner-only list across the caller's workflows and lanes, without passwords."""
    return await list_owned_workflow_databases(session, principal)


@app_owned_router.get(
    "/workflows/{workflow_id}/database",
    responses=_WORKFLOW_NOT_FOUND,
    summary="The team database saved for a workflow and its lanes",
)
async def get_workflow_database(
    workflow_id: UUID, principal: CurrentUser, session: DbSession
) -> WorkflowDatabasesRead:
    """Each connection for the owner, without its password; anyone the workflow is
    shared with learns only whether there is one."""
    try:
        return await read_workflow_databases(session, principal, workflow_id)
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc


@app_owned_router.put(
    "/workflows/{workflow_id}/database",
    responses={
        **_WORKFLOW_NOT_FOUND,
        409: {"description": "The targeted lane is currently being deleted"},
        422: {"description": "The database could not be reached this way"},
    },
    summary="Save the team database of the caller's workflow, or of one of its lanes",
)
async def put_workflow_database(
    workflow_id: UUID,
    body: WorkflowDatabaseWrite,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    lane: Annotated[SavedLane, Query()] = "",
) -> WorkflowDatabaseRead:
    """Logs in once first, so a private machine must be on; a connection that fails is
    not saved, and the answer says why."""
    return await _save_database(workflow_id, body, principal, session, services, lane)


@app_owned_router.post(
    "/workflows/{workflow_id}/database",
    responses={
        **_WORKFLOW_NOT_FOUND,
        403: {"description": "A signed-in browser session is required"},
        409: {"description": "The connection changed or a lane is being deleted"},
        422: {"description": "The selection or connection was refused"},
    },
    summary="Copy an owned database connection to another workflow or lane",
)
async def copy_workflow_database(
    workflow_id: UUID,
    body: WorkflowDatabaseCopy,
    principal: SessionUser,
    session: DbSession,
    services: CoreServices,
    lane: Annotated[SavedLane, Query()] = "",
) -> WorkflowDatabaseRead:
    """Verify the selected connection and save an independent copy of its password."""
    return await _save_database(workflow_id, body, principal, session, services, lane)


async def _save_database(
    workflow_id: UUID,
    body: WorkflowDatabaseWrite | WorkflowDatabaseCopy,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    lane: str,
) -> WorkflowDatabaseRead:
    """Commit one verified connection or return the app's refusal."""
    try:
        saved = await save_workflow_database(
            session, services.secrets, principal, workflow_id, lane, body
        )
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc
    except RefinementRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except (DatabaseRefused, CredentialShapeRejected) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    await session.commit()
    return saved


@app_owned_router.delete(
    "/workflows/{workflow_id}/database",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_WORKFLOW_NOT_FOUND,
    summary="Forget the team database of the caller's workflow, or of one of its lanes",
)
async def delete_workflow_database(
    workflow_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    lane: Annotated[SavedLane, Query()] = "",
) -> None:
    """The password goes too; a workflow with none saved answers the same."""
    try:
        await remove_workflow_database(session, principal, workflow_id, lane)
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc
    await session.commit()


@app_owned_router.get(
    "/workflows/{workflow_id}/staged-settings",
    responses=_WORKFLOW_NOT_FOUND,
    summary="The Loop settings staged for the caller's workflow and one or all lanes",
)
async def get_staged_settings(
    workflow_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    lane: Annotated[Lane, Query()] = "",
    all_lanes: Annotated[bool, Query()] = False,
) -> StagedSettingsRead:
    """What its owner saved while the refinement service is not there, and what the
    service did not take since."""
    if all_lanes and lane:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Cannot combine lane and all_lanes.",
        )
    try:
        return await read_staged_settings(
            session, principal, workflow_id, lane, all_lanes=all_lanes
        )
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc


@router.post(
    "/workflows/{workflow_id}/staged-settings/handoff",
    responses={409: {"description": "Another handoff is sending them"}},
    summary="Send the refinement service what the caller staged for one workflow",
)
async def hand_over_staged_settings(
    workflow_id: UUID,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> StagedHandoffRead:
    """What it takes is no longer staged, and what it refuses is returned with its
    reason. 503 once it gives no answer to one, which stays with those after it."""
    handoff = await _hand_over_staged(session, refinement, principal, workflow_id)
    return StagedHandoffRead(staged_left=handoff.left)


@app_owned_router.put(
    "/workflows/{workflow_id}/staged-settings/{name}",
    responses={
        **_WORKFLOW_NOT_FOUND,
        409: {
            "description": "The service is there, the lane is being deleted, or a "
            "handoff is sending this setting"
        },
    },
    summary="Stage or clear one Loop setting until the refinement service is there",
)
async def put_staged_setting(
    workflow_id: UUID,
    # As for `save_refinement_setting`: the service's registry decides which exist.
    name: Annotated[str, Path(pattern=r"^[a-z0-9_]+$")],
    body: StagedSettingWrite,
    principal: SessionUser,
    session: DbSession,
    config: ApiConfig,
) -> StagedSettingsRead:
    """Kept as typed; the service checks it when it is handed over. Once the service is
    there a value is refused, and only a leftover can be cleared."""
    try:
        await save_staged_setting(
            session,
            principal,
            workflow_id,
            name,
            body,
            service_on=bool(config.refinement_service_url),
        )
        await session.commit()
        return await read_staged_settings(
            session, principal, workflow_id, body.lane or ""
        )
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc
    except RefinementRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


async def _require_owner_eval_read(
    workflow_id: UUID,
    round_id: str,
    workflow: OneWorkflow,
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
) -> None:
    """Keep the eval form and preview to the owner and hide deleting rounds."""
    if principal.user_id != workflow.owner_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found")
    deleting = await open_lane_removals(session, workflow_id)
    await session.commit()
    if deleting:
        await _check_round_not_deleting(
            refinement,
            principal.user_id,
            workflow,
            workflow_id,
            round_id,
            deleting,
            status_code=status.HTTP_404_NOT_FOUND,
            detail=NO_SUCH_PLAN,
        )


@router.get(
    "/workflows/{workflow_id}/rounds/{round_id}/eval-form",
    response_model=dict[str, Any],
    summary="What the form that starts an eval of one plan shows",
)
async def get_eval_form(
    workflow_id: UUID,
    round_id: Annotated[str, Depends(_round_id)],
    workflow: OneWorkflow,
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Read the eval form of the plan for the workflow's owner."""
    await _require_owner_eval_read(
        workflow_id, round_id, workflow, principal, session, refinement
    )
    return await refinement.read(
        principal.user_id,
        workflow,
        f"/v1/rounds/{round_id}/eval-form",
        missing=NO_SUCH_PLAN,
    )


class EvalTeamPlugin(BaseModel):
    """A plugin alias and its linked repository-relative folder."""

    model_config = ConfigDict(extra="forbid")

    name: Typed
    source: Typed


class EvalTeamMember(BaseModel):
    """An editable group member in the refinement service's wire shape."""

    model_config = ConfigDict(extra="forbid")

    name: Typed
    cli: Typed
    seat: Typed = ""
    model: Typed = ""
    reasoning: Typed = ""
    plugins: Typed = ""
    start: Typed = "now"
    may_message: Typed = ""
    role: Typed = ""
    command: Typed = ""
    ends_run: StrictBool = False


class EvalTeamOverrides(BaseModel):
    """The team sections replaced for this eval."""

    model_config = ConfigDict(extra="forbid")

    plugins: list[EvalTeamPlugin] | None = None
    members: list[EvalTeamMember] | None = None
    timeout_sec: StrictInt | None = None
    setup_timeout_sec: StrictInt | None = None


class EvalTeamCheck(BaseModel):
    """Check a draft against the round's published revision."""

    model_config = ConfigDict(extra="forbid")

    commit: Text
    team_overrides: EvalTeamOverrides | None = None


@router.post(
    "/workflows/{workflow_id}/rounds/{round_id}/team-check",
    response_model=dict[str, Any],
    summary="Check a team eval draft and preview its member commands",
    responses={**_WORKFLOW_NOT_FOUND, **_REFUSED},
)
async def check_eval_team(
    workflow_id: UUID,
    round_id: Annotated[str, Depends(_round_id)],
    sent: EvalTeamCheck,
    workflow: OneWorkflow,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Read the service's linked plugins, draft problems and effective commands."""
    await _require_owner_eval_read(
        workflow_id, round_id, workflow, principal, session, refinement
    )
    return await refinement.read(
        principal.user_id,
        workflow,
        f"/v1/rounds/{round_id}/team-check",
        missing=NO_SUCH_PLAN,
        refusable=True,
        body=sent.model_dump(exclude_none=True, exclude_unset=True),
    )


class EvalRole(BaseModel):
    """What one role of an eval runs on. `credential_id` is the sign-in or key picked
    for this eval alone: it is kept here and never sent to the service."""

    model_config = ConfigDict(extra="forbid")

    cli: Text
    model: Text
    effort: StrictStr = ""
    credential_id: UUID | None = None


_logger = logging.getLogger(__name__)


class _NoStoreRoute(APIRoute):
    """Route class that attaches ``Cache-Control: no-store`` to every outcome."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Wrap the route handler so errors and 2xx responses stay uncached."""
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            """Apply ``Cache-Control: no-store`` across normal and error responses."""
            try:
                response = await original(request)
            except StarletteHTTPException as exc:
                headers = dict(exc.headers or {})
                headers.setdefault("Cache-Control", "no-store")
                raise HTTPException(
                    status_code=exc.status_code,
                    detail=exc.detail,
                    headers=headers,
                ) from exc
            except RequestValidationError as exc:
                return JSONResponse(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    content={
                        "detail": [
                            {
                                k: v
                                for k, v in err.items()
                                if k not in ("input", "ctx", "url")
                            }
                            for err in jsonable_encoder(exc.errors())
                        ]
                    },
                    headers={"Cache-Control": "no-store"},
                )
            except ClientDisconnect:
                raise
            except Exception:
                _logger.exception(
                    "Unhandled error in %s %s", request.method, request.url.path
                )
                return PlainTextResponse(
                    "Internal Server Error",
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    headers={"Cache-Control": "no-store"},
                )
            response.headers.setdefault("Cache-Control", "no-store")
            return response

        return handler


_eval_inputs_router = APIRouter(route_class=_NoStoreRoute)


@_eval_inputs_router.put(
    "/workflows/{workflow_id}/runs/{run_id}/eval-inputs",
    responses={
        **_WORKFLOW_NOT_FOUND,
        403: {"description": "Requires a session or personal key with push access"},
        409: {
            "description": (
                "Run is active, lane is deleting, pack is unsanitized or repo is"
                " not connected"
            )
        },
    },
    summary="Bind or clear a sanitized State Pack on an ended workflow run",
)
async def put_run_eval_inputs(
    workflow_id: UUID,
    run_id: UUID,
    body: RunEvalInputsWrite,
    user_id: Annotated[str, Depends(_pack_uploader)],
    session: DbSession,
    refinement: Refinement,
) -> EvalRunInput:
    """Verify the owner's sanitized State Pack and record its repo on the run."""
    try:
        await check_bindable_run(session, user_id, workflow_id, run_id)
    except RefinementRefused as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if exc.code in ("workflow_missing", "run_missing")
            else status.HTTP_409_CONFLICT
        )
        raise HTTPException(code, str(exc)) from exc

    binding = None
    if body.state_pack_id is not None:
        # Release the DB connection before fetching the State Pack manifest over HTTP.
        await session.commit()
        manifest = await refinement.read_artifact(
            _own(user_id), f"/v1/eval-artifacts/state-packs/{body.state_pack_id}"
        )
        try:
            binding = parse_state_pack_eval_binding(body.state_pack_id, manifest)
        except RefinementRefused as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc

    try:
        saved = await bind_run_eval_inputs(
            session,
            user_id,
            workflow_id,
            run_id,
            binding=binding,
            board_snapshot_ref=body.board_snapshot_ref,
        )
    except RefinementRefused as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if exc.code in ("workflow_missing", "run_missing")
            else status.HTTP_409_CONFLICT
        )
        raise HTTPException(code, str(exc)) from exc
    await notify_refinement(session, workflow_id, evals_of=user_id)
    await session.commit()
    return saved


router.include_router(_eval_inputs_router)


class EvalStart(BaseModel):
    """The eval form as it is sent. `id` is the page's own, the same however often this
    form is sent; `values` holds the form's other fields by name."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "anyOf": [
                {
                    "properties": {
                        "eval_plan_id": {"type": "null"},
                        "eval_plan_revision": {"type": "null"},
                    },
                },
                {
                    "required": ["eval_plan_id", "eval_plan_revision"],
                    "properties": {
                        "eval_plan_id": {"type": "string"},
                        "eval_plan_revision": {"type": "string"},
                    },
                },
            ]
        },
    )

    id: UUID
    commit: Text
    folder: Text
    roles: dict[RoleName, EvalRole]
    use_refinement_rubric: StrictBool
    variation_of: Text | None = None
    #: A team's eval: true only maps its workflow, with the builder alone; false builds
    #: from a fresh map. Left out or null, the service is sent no choice.
    map_only: StrictBool | None = None
    state_pack: Text | None = None
    base: Text | None = None
    eval_plan_id: Text | None = None
    eval_plan_revision: Text | None = None
    team_overrides: EvalTeamOverrides | None = None
    values: dict[str, StrictBool | StrictInt | StrictStr | None] = {}

    @model_validator(mode="after")
    def eval_plan_pair(self) -> EvalStart:
        """Require saved eval plan id and revision together when either is supplied."""
        if (self.eval_plan_id is None) != (self.eval_plan_revision is None):
            raise ValueError(
                "eval_plan_id and eval_plan_revision must be supplied together"
            )
        return self


@router.post(
    "/workflows/{workflow_id}/rounds/{round_id}/evals",
    response_model=dict[str, Any],
    summary="Start an eval of one plan on the sign-ins or keys picked for it",
    responses={
        **_REFUSED,
        422: {
            "description": (
                "Invalid request or refused value. A team draft refusal has "
                "`detail.summary` and indexed `detail.problems`."
            )
        },
    },
)
async def start_refinement_eval(
    workflow_id: UUID,
    round_id: Annotated[str, Depends(_round_id)],
    sent: EvalStart,
    principal: SessionUser,
    gateway: GatewayAvailable,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The eval's records once the service takes the form. The picks are stored first,
    as its job may ask at once, and stay whatever it answers: the eval may be there."""
    try:
        await require_owned_folder(session, principal, workflow_id)
        deleting = await open_lane_removals(session, workflow_id)
        if deleting:
            await session.commit()
            await _check_round_not_deleting(
                refinement,
                principal.user_id,
                OwnedWorkflows(principal.user_id, (workflow_id,)),
                workflow_id,
                round_id,
                deleting,
                status_code=status.HTTP_409_CONFLICT,
                detail=LANE_DELETING,
            )
            await require_owned_folder(session, principal, workflow_id)
        await save_eval_choices(
            session,
            principal.user_id,
            workflow_id,
            sent.id,
            {name: (role.cli, role.credential_id) for name, role in sent.roles.items()},
            gateway=gateway,
        )
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc
    except RefinementRefused as exc:
        # Credential refusals keep their sentence detail.
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await session.commit()
    # Review note: `values` is the owner's own, who may set `map_only` outright as well;
    # the service checks what it is sent.
    form = {
        **{
            key: value
            for key, value in sent.values.items()
            if key
            not in (
                "variation_of",
                "team_overrides",
                "eval_plan_id",
                "eval_plan_revision",
            )
        },
        **(
            {"variation_of": sent.variation_of} if sent.variation_of is not None else {}
        ),
        "id": str(sent.id),
        "round": round_id,
        "commit": sent.commit,
        "folder": sent.folder,
        "roles": {
            name: role.model_dump(exclude={"credential_id"})
            for name, role in sent.roles.items()
        },
        "use_refinement_rubric": sent.use_refinement_rubric,
        **({} if sent.map_only is None else {"map_only": sent.map_only}),
        **sent.model_dump(
            include={"state_pack", "base", "eval_plan_id", "eval_plan_revision"},
            exclude_none=True,
        ),
    }
    if sent.team_overrides is not None:
        form["team_overrides"] = sent.team_overrides.model_dump(
            exclude_none=True, exclude_unset=True
        )
    return await _eval_press(
        principal.user_id,
        session,
        refinement,
        "/v1/evals",
        "evals",
        form,
        claim=OwnedWorkflows(principal.user_id, (workflow_id,)),
        missing=NO_SUCH_PLAN,
        team_problems=sent.team_overrides is not None,
    )


def _round_workflow_id(
    document: dict[str, Any], round_id: str, allowed: tuple[UUID, ...]
) -> UUID | None:
    """Extract the owning workflow UUID for *round_id* from a round document."""
    for one in document.get("rounds") or ():
        if not isinstance(one, dict) or one.get("id") != round_id:
            continue
        raw = one.get("workflow")
        if not isinstance(raw, str):
            return None
        try:
            workflow_id = UUID(raw)
        except ValueError:
            return None
        return workflow_id if workflow_id in allowed else None
    return None


async def _owned_eval_build_form(
    session: DbSession,
    principal: CurrentUser,
    refinement: Refinement,
    eval_id: str,
) -> tuple[dict[str, Any], UUID, str, dict[str, Any] | None, set[str]]:
    """Read *eval_id*'s build form across owned claims and resolve its workflow."""
    readable = await readable_workflow_owners(session, principal)
    await session.commit()
    for part in for_claims(row for row in readable if row[0] == principal.user_id):
        try:
            document = await refinement.read(
                principal.user_id,
                part,
                f"/v1/evals/{eval_id}/build-form",
                missing=NO_SUCH_EVAL,
            )
        except HTTPException as exc:
            if exc.status_code != status.HTTP_404_NOT_FOUND:
                raise
            continue
        build_form = document.get("build_form")
        round_id = build_form.get("round") if isinstance(build_form, dict) else None
        if not isinstance(round_id, str) or not re.fullmatch(ROUND_ID, round_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)
        round_doc: dict[str, Any] | None = None
        if len(part.workflow_ids) == 1:
            workflow_id = part.workflow_ids[0]
        else:
            round_doc = await refinement.read(
                principal.user_id,
                part,
                f"/v1/rounds/{round_id}",
                missing=NO_SUCH_EVAL,
            )
            resolved = _round_workflow_id(round_doc, round_id, part.workflow_ids)
            if resolved is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)
            workflow_id = resolved
        deleting = await open_lane_removals(session, workflow_id)
        await session.commit()
        return document, workflow_id, round_id, round_doc, deleting
    raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)


@router.get(
    "/evals/{eval_id}/build-form",
    response_model=dict[str, Any],
    summary="What the form that builds an eval from a saved map shows",
    responses=_NO_EVAL,
)
async def get_refinement_eval_build_form(
    eval_id: EvalId,
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The service's build-from-map form for *eval_id* with its owning workflow id."""
    document, workflow_id, round_id, round_doc, deleting = await _owned_eval_build_form(
        session, principal, refinement, eval_id
    )
    if deleting:
        if round_doc is None:
            await _check_round_not_deleting(
                refinement,
                principal.user_id,
                OwnedWorkflows(principal.user_id, (workflow_id,)),
                workflow_id,
                round_id,
                deleting,
                status_code=status.HTTP_404_NOT_FOUND,
                detail=NO_SUCH_EVAL,
                missing=NO_SUCH_EVAL,
            )
        elif _round_document_hides_lane(round_doc, workflow_id, deleting):
            raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL)
    document.pop("workflow", None)
    document["workflow"] = str(workflow_id)
    return document


class EvalBuildFromMap(BaseModel):
    """Build-only settings and roles for building an eval from a saved workflow map."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    roles: dict[RoleName, EvalRole]
    builder_timeout_minutes: StrictInt | None = None
    plan_timeout_minutes: StrictInt | None = None
    create_timeout_minutes: StrictInt | None = None
    repair_timeout_minutes: StrictInt | None = None
    review_timeout_minutes: StrictInt | None = None
    image_timeout_minutes: StrictInt | None = None
    verifier_timeout_minutes: StrictInt | None = None
    max_tasks: StrictInt | None = None
    repair_rounds: StrictInt | None = None
    lint: StrictBool | None = None
    check: StrictBool | None = None
    analyze: StrictBool | None = None


@router.post(
    "/evals/{eval_id}/build",
    response_model=dict[str, Any],
    summary="Build an eval from one of the caller's completed workflow maps",
    responses={**_REFUSED, **_NO_EVAL},
)
async def build_refinement_eval_from_map(
    eval_id: EvalId,
    sent: EvalBuildFromMap,
    principal: SessionUser,
    gateway: GatewayAvailable,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Save per-eval credential picks and forward build-only fields to the service."""
    (
        _document,
        workflow_id,
        round_id,
        round_doc,
        deleting,
    ) = await _owned_eval_build_form(session, principal, refinement, eval_id)
    if deleting:
        if round_doc is None:
            await _check_round_not_deleting(
                refinement,
                principal.user_id,
                OwnedWorkflows(principal.user_id, (workflow_id,)),
                workflow_id,
                round_id,
                deleting,
                status_code=status.HTTP_409_CONFLICT,
                detail=LANE_DELETING,
                missing=NO_SUCH_EVAL,
            )
        elif _round_document_hides_lane(round_doc, workflow_id, deleting):
            raise HTTPException(status.HTTP_409_CONFLICT, LANE_DELETING)
    try:
        await require_owned_folder(session, principal, workflow_id)
        await save_eval_choices(
            session,
            principal.user_id,
            workflow_id,
            sent.id,
            {name: (role.cli, role.credential_id) for name, role in sent.roles.items()},
            gateway=gateway,
        )
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_EVAL) from exc
    except RefinementRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await session.commit()
    form = {
        **sent.model_dump(mode="json", exclude={"roles"}, exclude_none=True),
        "roles": {
            name: role.model_dump(exclude={"credential_id"})
            for name, role in sent.roles.items()
        },
    }
    return await _eval_press(
        principal.user_id,
        session,
        refinement,
        f"/v1/evals/{eval_id}/build",
        "evals",
        form,
        claim=OwnedWorkflows(principal.user_id, (workflow_id,)),
        missing=NO_SUCH_EVAL,
    )
