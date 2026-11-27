"""Harbor checks: press the button on a task version or draft, and read its card."""

from __future__ import annotations

import contextlib
import tomllib
from collections.abc import Iterator
from typing import Annotated, Any, cast
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict

from ge_api.analysis_targets import PluginLaunch
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    DraftRevision,
    HarborCheckSweep,
    Task,
    UserCredential,
)
from ge_api.deps import (
    Admin,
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
    PluginSettingsWrite,
    RunGroupAllSelection,
    RunGroupSubsetSelection,
    SandboxSelection,
)
from ge_api.services.authoring import (
    AuthoringNotFound,
    AuthoringStorageUnavailable,
    AuthoringValidationError,
    get_draft,
    read_bundle_text,
    read_draft_file,
    revision_sealed,
    seed_draft_gate_projection,
)
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.gate import GateRunRefused, _GateSubject
from ge_api.services.harbor_check_sweeps import (
    HarborSweepNotFound,
    HarborSweepRefused,
    SweepRuntime,
    SweepSource,
    SweepStatus,
    SweepTaskState,
    _custom_tasks,
    _dataset_tasks,
    can_cancel_sweep,
    cancel_harbor_check_sweep,
    latest_sweep,
    start_harbor_check_sweep,
    sweep_tasks,
    visible_stop_reason,
)
from ge_api.services.harbor_checks import (
    HarborChecksCard,
    HarborChecksRefused,
    checker_clis,
    checks_lane,
    checks_launch,
    enqueue_harbor_checks,
    harbor_checks_card,
    locked_draft_subject,
    own_checker_pick,
    press_pick,
    save_checker_pick,
    save_checker_settings,
)
from ge_api.services.jobs import DraftRunSubject, image_publish_hold
from ge_api.services.plugin_runs import (
    PluginPick,
    PluginRunRefused,
    pick_of,
    picks_through_gateway,
)
from ge_api.services.sandbox import (
    ImagePublishPending,
    StoredRunSubject,
    resolve_sandbox,
)
from ge_api.services.task_access import may_run_task, visible_to
from ge_api.services.task_display import stored_task_display
from ge_api.settings import ApiSettings
from ge_core.harbor_checks import line_item_dicts
from ge_core.ports.identity import Principal
from ge_core.ports.meter import SpendRefused
from ge_core.task_judge import task_forwards_judge

router = APIRouter(tags=["harbor-checks"])


def _estimate(settings: ApiSettings) -> float:
    """nop and oracle, plus the two Claude steps (analyze and check)."""
    return settings.gate_estimated_usd + 2 * settings.gate_quality_estimated_usd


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
    press = await press_pick(session, principal) if may_run else None
    return HarborChecksRead(
        state=state,
        has_pick=press is not None and press.refusal is None,
        refusal=press.refusal if press is not None else None,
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
            judge=card.judge,
            judge_needed=card.judge_needed,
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


def _judged(task_toml: str) -> bool:
    """Whether the task's grader calls the launch's judge (task.toml forwards it)."""
    # Review finding shown invalid: ingest (`bundles`, BundleError) and draft saves
    # (`authoring._enforce_task_identity`) refuse a task.toml that does not parse, so a
    # stored version or revision never reaches this except.
    try:
        return task_forwards_judge(tomllib.loads(task_toml))
    except tomllib.TOMLDecodeError:
        return False


async def _source_toml(read: Any) -> str:
    """The subject's task.toml from *read*; 404 or 409 when it cannot be read."""
    try:
        return str(await read)
    except AuthoringNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (AuthoringValidationError, AuthoringStorageUnavailable) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc


async def _task_toml(session: DbSession, storage: Any, task: Task) -> str:
    """A version's task.toml: its stored display copy, else the one file from its
    bundle."""
    stored = await stored_task_display(session, task)
    if stored is not None:
        return stored[1]
    if task.archive_digest is None:
        raise AuthoringValidationError("task bundle is absent from object storage")
    return await read_bundle_text(storage, task.archive_digest, "task.toml")


async def _draft_toml(
    session: DbSession, storage: Any, principal: Principal, draft_id: UUID
) -> str:
    """The current revision's task.toml, read once the revision is locked."""
    found = await read_draft_file(session, storage, principal, draft_id, "task.toml")
    return found.content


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
    task_toml: str,
) -> None:
    """Queue a run on the pick the switch names (the presser's own on Everyone),
    turning each refusal into the status a client can act on."""
    lane = checks_lane(services)
    if refusal := services.settings.runner.lane_refusal(lane):
        raise HTTPException(status.HTTP_409_CONFLICT, detail=refusal)
    press = await press_pick(session, principal)
    if press.refusal is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=press.refusal)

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
            submitted_by=press.owner,
            pressed_by=principal.user_id,
            meter=services.meter,
            environment=lane,
            admit=admit,
            pick=press.pick,
            judged=_judged(task_toml),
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
    """Queue nop, oracle, analyze, check and lint on the pick the switch names."""
    task = await _visible_task(session, principal, task_id, lock=True)
    if not may_run_task(principal, task):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="only the task's author or an admin may run Harbor checks",
        )
    task_toml = await _source_toml(_task_toml(session, services.storage, task))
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
        task_toml=task_toml,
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
    task_toml = await _source_toml(_draft_toml(session, storage, principal, draft_id))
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
        task_toml=task_toml,
    )
    card = await harbor_checks_card(
        session, draft_revision_id=subject.draft_revision_id
    )
    return await _read(session, principal, card, may_run=True, settings=settings)


async def _pick_read(session: DbSession, principal: Principal) -> HarborChecksPickRead:
    """The pick the caller's settings show, as a plugin card does: an admin's is the
    shared one when the switch is not Everyone, anyone else's their own."""
    launch, row = await checks_launch(session)
    shared = principal.is_admin and launch != PluginLaunch.EVERYONE
    pick = (
        pick_of(row) if shared else await own_checker_pick(session, principal.user_id)
    )
    credential = (
        await session.get(UserCredential, pick.credential_id)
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
        launch=launch,
    )


def _written(body: PluginPickWrite) -> PluginPick:
    """The pick a settings body names."""
    return PluginPick(
        body.agent,
        body.model,
        body.credential_id,
        dict(body.agent_options),
        body.picked_model,
    )


@contextlib.contextmanager
def _save_refusals() -> Iterator[None]:
    """Answer a refused save: 409 for the switch or the CLI, 404 for an unknown key,
    403 for someone else's."""
    try:
        yield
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


@router.get(
    "/settings/harbor-checks",
    response_model=HarborChecksPickRead,
    summary="Who may press Harbor checks, and the CLI, model and key it runs on",
)
async def get_harbor_checks_pick(
    principal: CurrentUser, session: DbSession
) -> HarborChecksPickRead:
    """Any user: the switch and their own pick; an admin sees the shared pick when
    the switch is not Everyone."""
    return await _pick_read(session, principal)


@router.put(
    "/settings/harbor-checks",
    response_model=HarborChecksPickRead,
    summary="Save the CLI, model and key the caller's Harbor checks run on",
)
async def put_harbor_checks_pick(
    principal: CurrentUser, session: DbSession, body: PluginPickWrite
) -> HarborChecksPickRead:
    """Any user on Everyone, on a credential of their own: a sign-in or any
    gateway-callable key."""
    with _save_refusals():
        await save_checker_pick(session, principal, _written(body))
    return await _pick_read(session, principal)


@router.put(
    "/settings/harbor-checks/admin",
    response_model=HarborChecksPickRead,
    summary="Set who may press Harbor checks and the pick admins' presses run on",
)
async def put_harbor_checks_settings(
    principal: Admin, session: DbSession, body: PluginSettingsWrite
) -> HarborChecksPickRead:
    """Admins only, on a credential of their own, as a plugin's settings are saved."""
    with _save_refusals():
        await save_checker_settings(session, principal, body.launch, _written(body))
    return await _pick_read(session, principal)


class HarborCheckSweepTaskRead(BaseModel):
    """One task on a benchmark sweep and the state of its card."""

    task_id: UUID
    name: str
    state: SweepTaskState
    job_id: UUID | None = None
    passed: bool | None = None


class HarborCheckSweepRead(BaseModel):
    """The sweep the benchmark page lists."""

    sweep_id: UUID
    status: SweepStatus
    stop_reason: str | None
    can_cancel: bool
    tasks: list[HarborCheckSweepTaskRead]


class HarborCheckSweepRequest(BaseModel):
    """The tasks to check: the whole benchmark, or the current selection."""

    model_config = ConfigDict(extra="forbid")

    selection: RunGroupAllSelection | RunGroupSubsetSelection


def _selected(body: HarborCheckSweepRequest) -> set[UUID] | None:
    """The subset's ids, or None when the press names the whole benchmark."""
    if isinstance(body.selection, RunGroupSubsetSelection):
        return set(body.selection.task_ids)
    return None


async def _sweep_body(
    session: DbSession, sweep: HarborCheckSweep, principal: Principal
) -> HarborCheckSweepRead:
    """The sweep and each task's card state."""
    return HarborCheckSweepRead(
        sweep_id=sweep.sweep_id,
        status=cast(SweepStatus, sweep.status),
        stop_reason=visible_stop_reason(sweep, principal),
        can_cancel=can_cancel_sweep(sweep, principal),
        tasks=[
            HarborCheckSweepTaskRead(
                task_id=view.task_id,
                name=view.name,
                state=view.state,
                job_id=view.job_id,
                passed=view.passed,
            )
            for view in await sweep_tasks(session, sweep, principal)
        ],
    )


def _sweep_runtime(
    registry: HarnessRegistry,
    catalogs: ModelCatalogs,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
) -> SweepRuntime:
    """Bundle the launch collaborators shared across benchmark sweep routes."""
    return SweepRuntime(
        catalogs=catalogs,
        image_publisher=image_publisher,
        image_liveness=image_liveness,
        registry=registry,
    )


SweepRuntimeDep = Annotated[SweepRuntime, Depends(_sweep_runtime)]


async def _start_sweep(
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    runtime: SweepRuntime,
    principal: CurrentUser,
    *,
    source: SweepSource,
    tasks: list[Task],
) -> HarborCheckSweepRead:
    """Queue the sweep, mapping a refusal to the status the client can act on."""
    try:
        sweep = await start_harbor_check_sweep(
            session,
            services,
            principal,
            source=source,
            tasks=tasks,
            estimated_usd=_estimate(settings),
            runtime=runtime,
        )
    except HarborSweepNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except HarborSweepRefused as exc:
        raise HTTPException(exc.status, detail=str(exc)) from exc
    return await _sweep_body(session, sweep, principal)


@router.post(
    "/datasets/{dataset_id}/harbor-checks",
    response_model=HarborCheckSweepRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run Harbor checks on a library benchmark's selection",
)
async def run_dataset_harbor_checks(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    runtime: SweepRuntimeDep,
    dataset_id: UUID,
    body: HarborCheckSweepRequest,
) -> HarborCheckSweepRead:
    """An admin presses the library on the admin pick; anyone else is refused."""
    if not principal.is_admin:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="only an admin can run Harbor checks on a library benchmark",
        )
    try:
        tasks = await _dataset_tasks(session, principal, dataset_id, _selected(body))
    except HarborSweepNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except HarborSweepRefused as exc:
        raise HTTPException(exc.status, detail=str(exc)) from exc
    return await _start_sweep(
        session,
        services,
        settings,
        runtime,
        principal,
        source=SweepSource("dataset", dataset_id),
        tasks=tasks,
    )


@router.get(
    "/datasets/{dataset_id}/harbor-checks",
    response_model=HarborCheckSweepRead,
    responses={404: {"description": "No benchmark or Harbor checks sweep"}},
    summary="The library benchmark's latest Harbor checks sweep",
)
async def get_dataset_harbor_checks(
    principal: CurrentUser, session: DbSession, dataset_id: UUID
) -> HarborCheckSweepRead:
    """Anyone signed in can read a published dataset sweep; unpublished yields 404."""
    if await session.get(CanonicalDatasetPublication, dataset_id) is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail=f"no dataset {dataset_id}"
        )
    sweep = await latest_sweep(session, SweepSource("dataset", dataset_id))
    if sweep is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="no Harbor checks sweep")
    return await _sweep_body(session, sweep, principal)


@router.post(
    "/datasets/{dataset_id}/harbor-checks/cancel",
    response_model=HarborCheckSweepRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Cancel a library benchmark's Harbor checks sweep",
)
async def cancel_dataset_harbor_checks(
    principal: CurrentUser, session: DbSession, dataset_id: UUID
) -> HarborCheckSweepRead:
    """Stop enqueueing and cancel the in-flight job; finished cards stay."""
    published = await session.get(CanonicalDatasetPublication, dataset_id) is not None
    sweep = await latest_sweep(session, SweepSource("dataset", dataset_id))
    if not published and not (
        sweep is not None
        and sweep.pressed_by == principal.user_id
        and principal.is_admin
    ):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail=f"no dataset {dataset_id}"
        )
    if sweep is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="no Harbor checks sweep")
    try:
        sweep = await cancel_harbor_check_sweep(session, principal, sweep)
    except HarborSweepRefused as exc:
        raise HTTPException(exc.status, detail=str(exc)) from exc
    if not published:
        return HarborCheckSweepRead(
            sweep_id=sweep.sweep_id,
            status=cast(SweepStatus, sweep.status),
            stop_reason=visible_stop_reason(sweep, principal),
            can_cancel=can_cancel_sweep(sweep, principal),
            tasks=[],
        )
    return await _sweep_body(session, sweep, principal)


@router.post(
    "/custom-benchmarks/{benchmark_id}/harbor-checks",
    response_model=HarborCheckSweepRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run Harbor checks on a custom benchmark's selection",
)
async def run_custom_harbor_checks(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    runtime: SweepRuntimeDep,
    benchmark_id: UUID,
    body: HarborCheckSweepRequest,
) -> HarborCheckSweepRead:
    """The presser pays with their own Harbor checks pick."""
    try:
        tasks = await _custom_tasks(session, principal, benchmark_id, _selected(body))
    except HarborSweepNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except HarborSweepRefused as exc:
        raise HTTPException(exc.status, detail=str(exc)) from exc
    return await _start_sweep(
        session,
        services,
        settings,
        runtime,
        principal,
        source=SweepSource("custom", benchmark_id),
        tasks=tasks,
    )


async def _require_custom_sweep_access(
    session: DbSession, principal: Principal, benchmark_id: UUID
) -> None:
    """Authorize read or cancel on a custom benchmark's sweep without a launch check."""
    try:
        await load_owned(session, principal, benchmark_id, launch=True)
    except CustomBenchmarkNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get(
    "/custom-benchmarks/{benchmark_id}/harbor-checks",
    response_model=HarborCheckSweepRead,
    responses={404: {"description": "No benchmark or Harbor checks sweep"}},
    summary="A custom benchmark's latest Harbor checks sweep",
)
async def get_custom_harbor_checks(
    principal: CurrentUser, session: DbSession, benchmark_id: UUID
) -> HarborCheckSweepRead:
    """Someone who can launch the benchmark can read its sweep."""
    await _require_custom_sweep_access(session, principal, benchmark_id)
    sweep = await latest_sweep(session, SweepSource("custom", benchmark_id))
    if sweep is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="no Harbor checks sweep")
    return await _sweep_body(session, sweep, principal)


@router.post(
    "/custom-benchmarks/{benchmark_id}/harbor-checks/cancel",
    response_model=HarborCheckSweepRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Cancel a custom benchmark's Harbor checks sweep",
)
async def cancel_custom_harbor_checks(
    principal: CurrentUser, session: DbSession, benchmark_id: UUID
) -> HarborCheckSweepRead:
    """Stop enqueueing and cancel the active job; revoked pressers can cancel."""
    has_access = True
    try:
        await _require_custom_sweep_access(session, principal, benchmark_id)
    except HTTPException as access_exc:
        sweep = await latest_sweep(session, SweepSource("custom", benchmark_id))
        if sweep is None or sweep.pressed_by != principal.user_id:
            raise access_exc
        has_access = False
    else:
        sweep = await latest_sweep(session, SweepSource("custom", benchmark_id))
        if sweep is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, detail="no Harbor checks sweep"
            )
    try:
        sweep = await cancel_harbor_check_sweep(session, principal, sweep)
    except HarborSweepRefused as exc:
        raise HTTPException(exc.status, detail=str(exc)) from exc
    if not has_access:
        return HarborCheckSweepRead(
            sweep_id=sweep.sweep_id,
            status=cast(SweepStatus, sweep.status),
            stop_reason=visible_stop_reason(sweep, principal),
            can_cancel=can_cancel_sweep(sweep, principal),
            tasks=[],
        )
    return await _sweep_body(session, sweep, principal)
