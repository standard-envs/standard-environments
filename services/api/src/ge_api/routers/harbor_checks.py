"""Harbor checks: press the button on a task version or draft, and read its card."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, status

from ge_api.db.tables import DraftRevision, Task
from ge_api.deps import (
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    HarnessRegistry,
    ImageLivenessDep,
    ImagePublisher,
    ModelCatalogs,
    Storage,
)
from ge_api.schemas import (
    HarborChecksLineRead,
    HarborChecksPickRead,
    HarborChecksRead,
    HarborChecksRequest,
    HarborChecksRunRead,
    PluginPickWrite,
    SandboxSelection,
)
from ge_api.services.authoring import (
    get_draft,
    revision_sealed,
    seed_draft_gate_projection,
)
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
    read_credential,
)
from ge_api.services.gate import GateRunRefused, _GateSubject
from ge_api.services.harbor_checks import (
    HarborChecksCard,
    HarborChecksRefused,
    checker_clis,
    checker_of,
    enqueue_harbor_checks,
    harbor_checks_card,
    locked_draft_subject,
    own_checker_pick,
    save_checker_pick,
)
from ge_api.services.jobs import DraftRunSubject, image_publish_hold
from ge_api.services.plugin_runs import (
    PluginPick,
    PluginRunRefused,
    picks_through_gateway,
)
from ge_api.services.sandbox import (
    ImagePublishPending,
    StoredRunSubject,
    resolve_sandbox,
)
from ge_api.services.task_access import may_run_task, visible_to
from ge_api.settings import ApiSettings
from ge_core.adapters.factory import Services
from ge_core.harbor_checks import line_item_dicts
from ge_core.ports.identity import Principal
from ge_core.ports.meter import SpendRefused

router = APIRouter(tags=["harbor-checks"])


def _estimate(settings: ApiSettings) -> float:
    """nop and oracle, plus the two Claude steps (analyze and check)."""
    return settings.gate_estimated_usd + 2 * settings.gate_quality_estimated_usd


def _lane(services: Services) -> str:
    """The default lane, or the first allowed one when this deployment refuses it."""
    runner = services.settings.runner
    lane = str(runner.environment)
    if runner.lane_refusal(lane) is None or not runner.allowed_lanes:
        return lane
    return str(sorted(runner.allowed_lanes)[0])


async def _read(
    session: DbSession,
    principal: Principal,
    card: HarborChecksCard | None,
    *,
    may_run: bool,
    settings: ApiSettings,
) -> HarborChecksRead:
    """A card for the response; a version never checked reads `none`."""
    state = card.state if card is not None else "none"
    return HarborChecksRead(
        state=state,
        has_pick=may_run
        and checker_of(await own_checker_pick(session, principal.user_id)) is not None,
        # Review finding shown invalid (twice): a live gate ladder shows as the press's
        # 409 with its reason. Gate runs publish no change to this card, so folding one
        # in would leave the button stuck once it ends. Sealed revisions are in may_run.
        can_run=may_run and state not in ("running", "passed"),
        estimated_usd=_estimate(settings),
        run=None
        if card is None
        else HarborChecksRunRead(
            job_id=card.job_id,
            digest=card.digest,
            agent=card.agent,
            model=card.model,
            harbor_version=card.harbor_version,
            job_status=card.job_status,
            created_at=card.created_at,
            recorded_at=card.recorded_at,
            lines=[
                HarborChecksLineRead(**line) for line in line_item_dicts(card.lines)
            ],
            # Every reader gets the whole report, oracle trial too (review finding):
            # they can already page this version's tree, `solution/` included, and
            # fetch its bundle, so the oracle's analysis shows nothing new to them.
            report=card.report,
            nop_trial_id=card.nop_trial_id,
            oracle_trial_id=card.oracle_trial_id,
        ),
    )


async def _visible_task(
    session: DbSession, principal: Principal, task_id: UUID, *, lock: bool = False
) -> Task:
    """A task version the caller can see, or 404."""
    query = sa.select(Task).where(Task.task_id == task_id, visible_to(principal))
    task = await session.scalar(query.with_for_update() if lock else query)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"no task {task_id}")
    return task


async def _enqueue(
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    principal: Principal,
    subject: _GateSubject,
    body: HarborChecksRequest,
    registry: HarnessRegistry,
    catalogs: ModelCatalogs,
    *,
    stored: StoredRunSubject,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
) -> None:
    """Queue a run on the presser's own checker pick, turning each refusal into the
    status a client can act on."""
    lane = _lane(services)
    if refusal := services.settings.runner.lane_refusal(lane):
        raise HTTPException(status.HTTP_409_CONFLICT, detail=refusal)

    async def admit(gateway: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
        """Admit the subject on *lane* as a fresh run is (estate, machine shape, image
        mappings), held on the image publish an unpublished image starts."""
        # Review finding shown invalid: `lane` is never `gke`. No deployment sets it
        # (the main VM allows only gcpbatch, local runs docker) and it is no execution
        # lane (`lane_providers`), so a fresh run cannot pick it either; this selection
        # validates as a fresh run's request body does.
        try:
            _, kwargs = await resolve_sandbox(
                SandboxSelection(provider=lane),
                settings=services.settings,
                storage=services.storage,
                task=stored,
                session=session,
                image_publisher=image_publisher if principal.is_admin else None,
                image_liveness=image_liveness,
                gateway=gateway,
            )
        except ImagePublishPending as exc:
            return exc.environment_kwargs, image_publish_hold(exc.workflow_id)
        return kwargs, {}

    try:
        await enqueue_harbor_checks(
            session,
            subject,
            submitted_by=principal.user_id,
            meter=services.meter,
            environment=lane,
            admit=admit,
            pick=await own_checker_pick(session, principal.user_id),
            estimated_usd=_estimate(settings),
            judge_credential_id=body.judge_credential_id,
            env=body.env.as_mapping(),
            gateway_lifecycle=services.gateway_route_lifecycle,
            registry=registry,
            catalogs=catalogs,
        )
    except SpendRefused as exc:
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc)) from exc
    except (
        CredentialSelectionAmbiguous,
        CredentialRolesConflict,
        CredentialUnusable,
        GateRunRefused,
    ) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except CredentialNotFound as exc:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail=f"no credential {exc}"
        ) from exc
    except CredentialForbidden as exc:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="a credential belongs to the user who registered it",
        ) from exc


@router.get(
    "/tasks/{task_id}/harbor-checks",
    response_model=HarborChecksRead,
    summary="A task version's Harbor checks report card",
)
async def get_task_harbor_checks(
    principal: CurrentUser, session: DbSession, settings: ApiConfig, task_id: UUID
) -> HarborChecksRead:
    """Anyone who can see the version can read its card."""
    task = await _visible_task(session, principal, task_id)
    card = await harbor_checks_card(session, task_id=task.task_id)
    return await _read(
        session,
        principal,
        card,
        may_run=may_run_task(principal, task),
        settings=settings,
    )


@router.post(
    "/tasks/{task_id}/harbor-checks",
    response_model=HarborChecksRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run Harbor checks on a task version",
)
async def run_task_harbor_checks(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    registry: HarnessRegistry,
    catalogs: ModelCatalogs,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
    task_id: UUID,
    body: HarborChecksRequest | None = None,
) -> HarborChecksRead:
    """Queue nop, oracle, analyze, check and lint; the presser's credentials pay."""
    task = await _visible_task(session, principal, task_id, lock=True)
    if not may_run_task(principal, task):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="only the task's author or an admin may run Harbor checks",
        )
    subject = _GateSubject(
        task_id=task.task_id,
        draft_revision_id=None,
        digest=task.digest,
        archive_digest=task.archive_digest or "",
        org=task.org,
        name=task.name,
    )
    await _enqueue(
        session,
        services,
        settings,
        principal,
        subject,
        body or HarborChecksRequest(),
        registry,
        catalogs,
        stored=task,
        image_publisher=image_publisher,
        image_liveness=image_liveness,
    )
    card = await harbor_checks_card(session, task_id=task.task_id)
    return await _read(session, principal, card, may_run=True, settings=settings)


@router.get(
    "/drafts/{draft_id}/harbor-checks",
    response_model=HarborChecksRead,
    summary="The current draft revision's Harbor checks report card",
)
async def get_draft_harbor_checks(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    draft_id: UUID,
    revision_id: Annotated[UUID | None, Query()] = None,
) -> HarborChecksRead:
    """The card of *revision_id* (the page's own key), else of the current revision;
    each revision has its own card, and only the current one may run."""
    draft = await get_draft(session, principal, draft_id)
    wanted = revision_id or draft.current_revision_id
    if wanted is not None and wanted != draft.current_revision_id:
        revision = await session.get(DraftRevision, wanted)
        if revision is None or revision.draft_id != draft.draft_id:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, detail=f"no revision {wanted} of this draft"
            )
    card = (
        await harbor_checks_card(session, draft_revision_id=wanted)
        if wanted is not None
        else None
    )
    # Only the current revision runs, and not once a submission has sealed it.
    may_run = wanted is not None and wanted == draft.current_revision_id
    return await _read(
        session,
        principal,
        card,
        may_run=may_run and not await revision_sealed(session, wanted),
        settings=settings,
    )


@router.post(
    "/drafts/{draft_id}/harbor-checks",
    response_model=HarborChecksRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run Harbor checks on the draft's current revision",
)
async def run_draft_harbor_checks(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    services: CoreServices,
    settings: ApiConfig,
    registry: HarnessRegistry,
    catalogs: ModelCatalogs,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
    draft_id: UUID,
    body: HarborChecksRequest,
) -> HarborChecksRead:
    """Queue the run against the exact revision the presser saw."""
    if body.expected_revision_id is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="expected_revision_id is required for a draft",
        )
    await seed_draft_gate_projection(
        session, storage, principal, draft_id, body.expected_revision_id
    )
    try:
        subject = await locked_draft_subject(
            session, principal, draft_id, body.expected_revision_id
        )
    except HarborChecksRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    stored = DraftRunSubject(
        task_id=None,
        draft_id=draft_id,
        draft_revision_id=body.expected_revision_id,
        archive_digest=subject.archive_digest,
        digest=subject.digest,
        org=subject.org,
    )
    await _enqueue(
        session,
        services,
        settings,
        principal,
        subject,
        body,
        registry,
        catalogs,
        stored=stored,
        image_publisher=image_publisher,
        image_liveness=image_liveness,
    )
    card = await harbor_checks_card(
        session, draft_revision_id=subject.draft_revision_id
    )
    return await _read(session, principal, card, may_run=True, settings=settings)


async def _pick_read(session: DbSession, user_id: str) -> HarborChecksPickRead:
    """The caller's checker pick with the CLIs Harbor can drive, reopening a gateway
    route on the picker as one."""
    pick = await own_checker_pick(session, user_id)
    credential = (
        await read_credential(
            session, credential_id=pick.credential_id, user_id=user_id
        )
        if pick.credential_id is not None
        else None
    )
    return HarborChecksPickRead(
        agent=pick.agent,
        model=pick.model,
        picked_model=pick.picked_model,
        credential_id=pick.credential_id,
        agent_options=dict(pick.agent_options),
        clis=list(checker_clis()),
        gateway="litellm" if picks_through_gateway(pick.agent, credential) else None,
    )


@router.get(
    "/settings/harbor-checks",
    response_model=HarborChecksPickRead,
    summary="The CLI, model and key the caller's Harbor checks run on",
)
async def get_harbor_checks_pick(
    principal: CurrentUser, session: DbSession
) -> HarborChecksPickRead:
    """Any user's own pick; an empty one means their presses are refused."""
    return await _pick_read(session, principal.user_id)


@router.put(
    "/settings/harbor-checks",
    response_model=HarborChecksPickRead,
    summary="Save the CLI, model and key the caller's Harbor checks run on",
)
async def put_harbor_checks_pick(
    principal: CurrentUser, session: DbSession, body: PluginPickWrite
) -> HarborChecksPickRead:
    """Any user, on a credential of their own: a sign-in or any gateway-callable key."""
    try:
        await save_checker_pick(
            session,
            principal,
            PluginPick(
                body.agent,
                body.model,
                body.credential_id,
                dict(body.agent_options),
                body.picked_model,
            ),
        )
    except (HarborChecksRefused, PluginRunRefused) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except CredentialNotFound as exc:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail=f"no credential {exc}"
        ) from exc
    except CredentialForbidden as exc:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="a credential belongs to the user who registered it",
        ) from exc
    return await _pick_read(session, principal.user_id)
