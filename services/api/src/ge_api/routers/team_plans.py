"""Read a private team's launch choices and count trials without creating jobs."""

import asyncio
import logging
import tomllib
from collections.abc import Callable, Coroutine
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from itertools import batched
from typing import Any
from uuid import UUID

import tomlkit
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, PositiveInt, ValidationError, field_validator

from ge_api.db.tables import Task, UserCredential
from ge_api.deps import (
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    ModelCatalogs,
    Storage,
)
from ge_api.schemas import TASK_ID_PAGE_SIZE, JobSubmitRequest
from ge_api.services.authoring import MAX_FILE_BYTES
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
    credential_health,
    list_credentials,
)
from ge_api.services.harness_releases import freeze_launch_versions, target_harnesses
from ge_api.services.jobs import (
    JobSubmissionRefused,
    ModelAdmission,
    _byok_launch_row,
    _judge_key_through_gateway,
)
from ge_api.services.model_catalogs import stored_key_models
from ge_api.services.owner_key_spend import may_spend_owner_keys
from ge_api.services.platform_catalogs import admission_snapshot, stored_gateway_models
from ge_api.services.regrade import config_regrade_reasons
from ge_api.services.run_groups import RunGroupRefused
from ge_api.services.task_tree import (
    MAX_CONCURRENT_MANIFEST_READS,
    ManifestReadBudget,
    TaskTreeNotFound,
    TaskTreeUnavailable,
    read_visible_task_digests,
)
from ge_api.services.team_submission import (
    TeamLaunch,
    TeamTarget,
    TeamTargetSeat,
    _freeze_seats,
    _seat_binding,
    plan_lineups,
    unusable_team_fields,
)
from ge_cli_core.models.job_env import judge_provider_for_selector
from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    AccessMode,
    ModelProvider,
    litellm_byok_provider,
    own_key_judge_model,
    own_key_judge_row,
    own_key_model,
)
from ge_cli_core.models.model_shapes import gateway_selection_id
from ge_cli_core.models.platform_gateway_providers import (
    gateway_provider_for_model,
    normalize_platform_gateway_model,
)
from ge_cli_core.team import (
    Experiment,
    LineupChoices,
    LineupPlan,
    SeatChoices,
    SeatCredential,
    SeatTarget,
    TeamJudge,
    command_inputs,
    team_model_is_self_hosted,
    used_reasoning,
    workflow,
)
from ge_core.adapters.cheaperinference_catalog import current_price
from ge_core.adapters.model_catalogs import OpenRouterPriceIndex
from ge_core.config import GcpBatchSettings
from ge_core.gcp_batch.gpus import task_gpu_requests
from ge_core.gcp_batch.machine_types import launch_type, machine_shape
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.placement import phase_shapes
from ge_core.gcp_batch.shape import (
    ENVIRONMENT_COMPOSE,
    agent_phase_need,
    declared_task,
    raised_for_unbounded,
    with_compose,
)
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor.provider_support import seat_harnesses
from ge_core.harbor.team_contract import authored_workflow
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.ports.model_gateway import (
    CatalogModel,
    ModelCatalog,
    ModelPrice,
    ModelTarget,
)
from ge_core.task_judge import names_no_judge_selector

logger = logging.getLogger(__name__)

# 2026-12-18: 32,768 minimal overrides peaked at 28.5 MiB before planning.
# Half that page still fits every member of a 256 KiB imported task.toml.
MAX_PAGE_OVERRIDES = 16_384


class PreviewRoute(APIRoute):
    """Apply the authoring file budget before FastAPI decodes a preview."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Count actual bytes even for a chunked request."""
        handler = super().get_route_handler()

        async def bounded(request: Request) -> Response:
            """Buffer at most one page of lineup choices."""
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_FILE_BYTES:
                    raise HTTPException(413, "Preview request is too large")
                body.extend(chunk)
            request._body = bytes(body)
            return await handler(request)

        return bounded


router = APIRouter(prefix="/tasks", tags=["tasks"], route_class=PreviewRoute)


class TeamPlanRequest(BaseModel, extra="forbid"):
    """Run-wide settings with separate choices for each immutable version."""

    tasks: dict[UUID, SeatChoices] = Field(max_length=TASK_ID_PAGE_SIZE)
    rounds: PositiveInt = 1
    concurrency: PositiveInt = 1
    judge: TeamJudge | None = None

    @field_validator("tasks", mode="before")
    @classmethod
    def count_overrides(cls, tasks: object) -> object:
        """Count all supplied choices before constructing individual seat models."""
        if isinstance(tasks, dict):
            count = 0
            for task in tasks.values():
                if isinstance(task, dict) and isinstance(
                    seats := task.get("seats"), dict
                ):
                    count += len(seats)
                    if count > MAX_PAGE_OVERRIDES:
                        raise HTTPException(
                            413, "Too many seat choices in one preview page"
                        )
        return tasks


class TeamSeat(BaseModel):
    """Public seat fields only. Prompts, commands and environment stay in the task."""

    name: str
    cli: str
    #: The harness its CLI and model mean: a pick of it keeps the agent's own command.
    harnesses: list[str]
    own_command: bool
    model_in_command: bool
    reasoning_in_command: bool
    model: str | None = None
    reasoning: str | None = None
    start: str | None = None
    role: str | None = None

    @classmethod
    def from_member(cls, member: dict[str, object]) -> "TeamSeat":
        """Describe editable fields without exposing the template."""
        model, reasoning = command_inputs(member)
        named = str(member.get("model") or "")
        return cls.model_validate(
            {
                **member,
                "reasoning": used_reasoning(member),
                "harnesses": seat_harnesses(str(member["cli"]), named)[:1],
                "own_command": bool(member.get("command")),
                "model_in_command": model,
                "reasoning_in_command": reasoning,
            }
        )


class ComputePreview(BaseModel):
    """One trial's machine and its per-task peak concurrent footprint."""

    machine_type: str
    vcpus: int
    memory_mib: int
    peak_vms: int
    peak_vcpus: int
    peak_memory_mib: int


class SeatKey(BaseModel):
    """The caller's saved key a launch would give a seat, or why it refuses the seat."""

    id: UUID | None = None
    label: str | None = None
    provider: CredentialProvider | None = None
    #: What the task's own command runs with on that key; none is the CLI's default.
    effort: str | None = None
    refusal: str | None = None


class PricePreview(BaseModel):
    """Observed input and output token rates for one named participant."""

    name: str
    model: str | None = None
    input_usd_per_million: str | None = None
    output_usd_per_million: str | None = None
    observed_at: datetime | None = None


class PricingPreview(BaseModel):
    """Seat pricing availability and the separately selected judge."""

    seats: list[PricePreview]
    priced_seats: int
    unpriced_seats: int
    judge: PricePreview | None = None


class PlannedTask(BaseModel):
    """Use decimal strings because a grid can exceed JavaScript's safe integers."""

    members: list[TeamSeat]
    experiment: str
    lineups: str
    trials: str
    compute: ComputePreview | None = None
    pricing: PricingPreview | None = None
    #: Seat name -> the key a launch uses, for all but a harness pick that names one.
    seat_keys: dict[str, SeatKey] = Field(default_factory=dict)


class TeamPreview(BaseModel):
    """An ordinary task has no team plan and contributes no team trials."""

    tasks: dict[UUID, PlannedTask | None]
    trials: str
    next_offset: PositiveInt | None = None


def _agent_machine(
    raw: bytes, compose: bytes | None, batch: GcpBatchSettings
) -> str | None:
    """The machine a launch that names none starts this task's agents on, by the
    launch's own rule; None when the task's sizes do not parse or nothing holds it."""
    try:
        task = declared_task(raw)
        gpus = task_gpu_requests(raw.decode())
        requested = {name: gpu.model_dump(mode="json") for name, gpu in gpus.items()}
        if shapes := phase_shapes(batch, {"gpus": requested}, BatchPhase.AGENT.value):
            return shapes[0]
    except ValueError:
        return None
    files = {} if compose is None else {ENVIRONMENT_COMPOSE: compose}
    in_place = bool(config_regrade_reasons(tomllib.loads(raw.decode())))
    # Review finding shown invalid (PR 4594: a launch sizes every seat and the hub):
    # only a job with a stored operator contract reaches `hosted_team_shape`. New
    # launches store none and take this ordinary sum (ADR-0095).
    sized = with_compose(task, files)
    need = agent_phase_need(sized, in_place=in_place)
    need = raised_for_unbounded(need, sized, batch.machine_type)
    return launch_type(need, batch.machine_type)


def plan_version(
    raw: bytes,
    choices: SeatChoices,
    rounds: int,
    concurrency: int,
    judge: TeamJudge | None = None,
    *,
    compose: bytes | None = None,
    batch: GcpBatchSettings | None = None,
) -> PlannedTask | None:
    """Count unique runtimes with the CLI planner without expanding the grid."""
    team = workflow(raw)
    if not team:
        return None
    # The launch's own field check, so the preview plans only what a launch takes.
    try:
        team = authored_workflow(team)
    except ValidationError as exc:
        raise RunGroupRefused(unusable_team_fields(exc)) from exc
    plan = Experiment(
        **choices.model_dump(), rounds=rounds, concurrency=concurrency, judge=judge
    )
    grid = LineupPlan(team, plan)
    compute = None
    if batch is not None and team["members"]:
        selected = _agent_machine(raw, compose, batch)
        shape = machine_shape(selected) if selected else None
        if selected and shape:
            peak = min(grid.count * rounds, concurrency)
            compute = ComputePreview(
                machine_type=selected,
                vcpus=shape.vcpus,
                memory_mib=shape.memory_mib,
                peak_vms=peak,
                peak_vcpus=peak * shape.vcpus,
                peak_memory_mib=peak * shape.memory_mib,
            )
    return PlannedTask(
        members=[TeamSeat.from_member(member) for member in team["members"]],
        experiment=tomlkit.dumps(
            {
                "rounds": rounds,
                "concurrency": concurrency,
                **plan.model_dump(
                    mode="json", exclude_none=True, exclude_defaults=True
                ),
            }
        ),
        lineups=str(grid.count),
        trials=str(grid.count * rounds),
        compute=compute,
    )


type _PriceRoute = tuple[ModelProvider, str]


def _price_route(
    selection: TeamJudge | SeatTarget, seat_key: CredentialProvider | None = None
) -> _PriceRoute | None:
    """Resolve a selection to its provider and exact catalog model ID."""
    if isinstance(selection, TeamJudge):
        selector = selection.env["REWARDKIT_JUDGE"]
        if team_model_is_self_hosted(selector):
            return None
        if selection.credential_id is not None:
            env = _judge_key_through_gateway(
                selection.env,
                judge_credential_id=selection.credential_id,
                gateway_on=True,
            )
            assert env is not None
            selector = env["REWARDKIT_JUDGE"]
            row = own_key_judge_row(selector)
            return (row, own_key_judge_model(selector)) if row else None

        row = judge_provider_for_selector(selector)
        if (
            row is None
            or row.access_mode is not AccessMode.API_KEY
            or own_key_judge_row(selector) is not None
        ):
            return None
        slug = selector.removeprefix(f"{row.judge_route_prefix}/")
        model = row.harbor_model_name(slug)
    else:
        if (
            selection.gateway != "litellm"
            or not selection.provider_model_id
            or team_model_is_self_hosted(selection.provider_model_id)
        ):
            return None
        if selection.credential_id is not None:
            if seat_key is None:
                return None
            try:
                target = ModelTarget(selection.harness, selection.provider_model_id)
            except ValueError:
                return None
            row = _byok_launch_row([target], seat_key, via_gateway=True)
            if row is None or row.credential_provider is not seat_key:
                return None
            canonical = own_key_model(row, target.provider_model_id)
            if canonical is None:
                return None
            return row, canonical.removeprefix(f"{row.harbor_model_prefix}/")
        try:
            model = normalize_platform_gateway_model(selection.provider_model_id)
        except ValueError:
            return None
    try:
        gateway = gateway_provider_for_model(model)
    except ValueError:
        return None
    return MODEL_PROVIDERS[gateway.id], gateway_selection_id(model)


async def price_plans(
    output: dict[UUID, PlannedTask | None],
    body: TeamPlanRequest,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    catalogs: ModelCatalogs,
) -> None:
    """Attach rates from stored catalogs without resolving credential material."""
    judge_route = _price_route(body.judge) if body.judge else None
    key_ids: set[UUID] = set()
    platform_ids: set[str] = set()
    proxy = services.litellm_proxy

    def gather(selection: TeamJudge | SeatTarget) -> None:
        """Collect stored sources without running the seat harness lookup."""
        if proxy is None:
            return
        if selection.credential_id is not None:
            if isinstance(selection, SeatTarget):
                if not selection.provider_model_id:
                    return
                try:
                    ModelTarget(selection.harness, selection.provider_model_id)
                except ValueError:
                    return
            elif judge_route is None:
                return
            key_ids.add(selection.credential_id)
            return
        route = (
            judge_route if isinstance(selection, TeamJudge) else _price_route(selection)
        )
        if route and may_spend_owner_keys(principal, services.settings):
            platform_ids.add(route[0].id)

    if body.judge and any(plan is not None for plan in output.values()):
        gather(body.judge)
    for task_id, plan in output.items():
        if plan is None:
            continue
        for selection in body.tasks[task_id].seats.values():
            if isinstance(selection, SeatTarget) and selection.gateway == "litellm":
                gather(selection)

    usable: list[UserCredential] = []
    if key_ids:
        rows = await list_credentials(session, user_id=principal.user_id)
        await session.close()
        usable = [
            item
            for item in rows
            if item.credential_id in key_ids
            and item.kind is CredentialKind.API_KEY
            and credential_health(item) in RUNNABLE_HEALTH
            and services.settings.cheaperinference_byok_enabled
            and services.gateway_route_lifecycle is not None
        ]
    keys = {item.credential_id: item.provider for item in usable}
    # An OpenRouter key is priced from the platform's list, so its own is not read.
    own_keys = [
        (item, row)
        for item in usable
        if item.provider is not CredentialProvider.OPENROUTER
        and (row := litellm_byok_provider(item.provider)) is not None
    ]
    saved: dict[UUID, tuple[CatalogModel, ...]] = {}
    needs_public = "openrouter" in platform_ids or bool(keys)
    gateway_ids = platform_ids - {"openrouter"}
    public: ModelCatalog | None = None
    gateway_lists: dict[str, tuple[CatalogModel, ...] | None] = {}
    if needs_public or gateway_ids:
        if needs_public:
            public = await admission_snapshot(session, "openrouter")
        if proxy is not None:
            for provider_id in sorted(gateway_ids):
                gateway_lists[provider_id] = await stored_gateway_models(
                    session, provider_id, gateway_id=proxy.base_url
                )
        if own_keys:
            saved = await stored_key_models(session, principal.user_id, own_keys)
        await session.close()

    if public is not None:
        gateway_lists["openrouter"] = public.models
    direct: dict[tuple[str, str], ModelPrice] = {}
    for provider_id, models in gateway_lists.items():
        for item in models or ():
            if item.available and item.price is not None:
                direct.setdefault((provider_id, item.provider_model_id), item.price)
    borrowed = None
    if public is not None and any(
        provider is not CredentialProvider.OPENROUTER for provider in keys.values()
    ):
        borrowed = OpenRouterPriceIndex(public)

    def rate(
        route: _PriceRoute | None, credential_id: UUID | None
    ) -> ModelPrice | None:
        """Look up the authorized route in this request's stored snapshots."""
        if route is None:
            return None
        provider, model_id = route
        if credential_id is not None:
            if keys.get(credential_id) is not provider.credential_provider:
                return None
            if provider.id != "openrouter":
                # A model the key's stored list lacks is priced as listed bare. Review
                # (return None instead) does not hold: the preview proves no access
                # (ADR-0082), and a launch lists live, so a saved list can lag it.
                listed = next(
                    (
                        item
                        for item in saved.get(credential_id, ())
                        if item.provider_model_id == model_id
                    ),
                    None,
                ) or CatalogModel(
                    model_id, provider.harbor_model_name(model_id), model_id
                )
                priced = catalogs.own_key_priced(provider.id, listed, borrowed)
                return current_price(priced.price) if priced.available else None
        elif provider.id not in platform_ids:
            return None
        return direct.get((provider.id, model_id))

    def quote(name: str, model: str | None, price: ModelPrice | None) -> PricePreview:
        """Keep the selected display name separate from the catalog ID."""
        return PricePreview(
            name=name,
            model=model,
            input_usd_per_million=str(price.input_usd_per_token * Decimal(1_000_000))
            if price
            else None,
            output_usd_per_million=str(price.output_usd_per_token * Decimal(1_000_000))
            if price
            else None,
            observed_at=price.observed_at if price else None,
        )

    judge = None
    if body.judge:
        selector = body.judge.env["REWARDKIT_JUDGE"]
        provider = judge_provider_for_selector(selector)
        judge_model = None
        if provider and provider.access_mode is not AccessMode.USER_ENDPOINT:
            if own_key_judge_row(selector):
                judge_model = own_key_judge_model(selector)
            elif provider.judge_route_wrapper and judge_route:
                judge_model = judge_route[1]
            else:
                judge_model = selector
        judge = quote("Judge", judge_model, rate(judge_route, body.judge.credential_id))

    def price_seats() -> None:
        """Resolve each keyed route once per page after checking seat access."""
        routes: dict[
            tuple[str, str | None, CredentialProvider], _PriceRoute | None
        ] = {}
        for task_id, plan in output.items():
            if plan is None:
                continue
            seats = []
            choices = body.tasks[task_id].seats
            for member in plan.members:
                choice = choices.get(member.name)
                if isinstance(choice, SeatTarget) and choice.gateway == "litellm":
                    route = None
                    if choice.credential_id is None:
                        route = _price_route(choice)
                    elif (key := keys.get(choice.credential_id)) is not None:
                        identity = (choice.harness, choice.provider_model_id, key)
                        if identity not in routes:
                            routes[identity] = _price_route(choice, key)
                        route = routes[identity]
                    seat = quote(
                        member.name,
                        choice.provider_model_id,
                        rate(route, choice.credential_id),
                    )
                else:
                    seat = PricePreview(name=member.name, model=member.model)
                seats.append(seat)
            priced = sum(seat.input_usd_per_million is not None for seat in seats)
            plan.pricing = PricingPreview(
                seats=seats,
                priced_seats=priced,
                unpriced_seats=len(seats) - priced,
                judge=judge,
            )

    if keys:
        await asyncio.to_thread(price_seats)
    else:
        price_seats()


async def _seat_key(
    context: TeamLaunch,
    launch: JobSubmitRequest,
    target: TeamTarget,
    seat: TeamTargetSeat,
    member: dict[str, Any],
    *,
    pick: SeatCredential | SeatTarget | None,
) -> SeatKey | None:
    """One seat's key or refusal from the launch's own check, or none when the launch
    takes no saved key or the read fails."""
    effort = None
    try:
        # A savepoint: a failed read is undone without expiring the other seats' rows.
        async with context.session.begin_nested():
            if isinstance(pick, SeatTarget):
                chosen = await context._own_key(seat, launch)
                key = chosen.get(CredentialRole.AGENT)
                # A gateway seat that names no key takes none, so has none to check.
                if not seat.gateway:
                    frozen = await freeze_launch_versions(
                        context.session,
                        targets=target_harnesses(launch),
                        agents=launch.agents,
                        requested=launch.harness_versions,
                        enabled=context.services.settings.harness_versions_enabled,
                        refusal=JobSubmissionRefused,
                    )
                    await _seat_binding(
                        context.session,
                        context.catalogs,
                        seat,
                        key,
                        versions=launch.harness_versions,
                        frozen=frozen,
                        selection=pick,
                        lists=context.lists,
                    )
            else:
                admitted = await context.admit(launch, [replace(target, seats=(seat,))])
                [frozen_target], _ = _freeze_seats(admitted, [{"members": [member]}])
                [admitted_seat] = frozen_target.seats
                key = await context.session.get(
                    UserCredential, admitted_seat.credential_id
                )
                effort = admitted_seat.reasoning
    except RunGroupRefused as exc:
        # The cause is the refusal without the seat's name, which the row shows.
        return SeatKey(refusal=str(exc.__cause__))
    except (
        CredentialSelectionAmbiguous,
        CredentialUnusable,
        JobSubmissionRefused,
    ) as exc:
        return SeatKey(refusal=str(exc))
    except Exception:  # noqa: BLE001 -- a seat's key never costs the preview
        logger.warning("could not read a team seat's key", exc_info=True)
        return None
    if key is None:
        return None
    return SeatKey(
        id=key.credential_id, label=key.label, provider=key.provider, effort=effort
    )


async def name_seat_keys(
    output: dict[UUID, PlannedTask | None],
    sources: dict[UUID, bytes],
    body: TeamPlanRequest,
    context: TeamLaunch,
) -> None:
    """Give each seat the key and effort the launch would use, or why it would refuse
    the seat; one choice per distinct runtime and pick."""
    env = body.judge.env if body.judge else {}
    judge_id = body.judge.credential_id if body.judge else None
    try:
        # The launch checks its judge before any seat, so a refused one chooses none.
        await context.admission.select(
            context.session,
            user_id=context.principal.user_id,
            agents=[],
            judge_credential_id=judge_id,
            task_default_judge=names_no_judge_selector(env),
        )
    except (CredentialForbidden, CredentialNotFound, CredentialUnusable):
        return
    keys: dict[tuple[str | tuple[bool, bool] | None, ...], SeatKey | None] = {}
    for task_id, raw in sources.items():
        plan = output[task_id]
        assert plan is not None
        picks = body.tasks[task_id].seats
        try:
            # Validated as a submitted body is, so `env` is parsed as a launch's is.
            launch = JobSubmitRequest.model_validate(
                {
                    "task_id": task_id,
                    "team_lineup": LineupChoices(seats=picks),
                    "judge_credential_id": judge_id,
                    "env": env,
                }
            )
            [target], [team] = await asyncio.to_thread(plan_lineups, raw, launch, {})
        except ValueError:
            # The launch refuses such a task whole, not one of its seats.
            # Review finding shown invalid: seat choices make exactly one lineup
            # (`LineupPlan`, no grid), so no task with several lineups ends here.
            continue
        for seat, member in zip(target.seats, team["members"], strict=True):
            pick = picks.get(seat.seat_name)
            keyed = isinstance(pick, SeatTarget) and seat.credential_id
            # A script runs no model; a harness pick's key and effort are on the page.
            if seat.is_scripted or keyed:
                continue
            runtime = (
                seat.cli,
                seat.model,
                seat.reasoning,
                # The effort shown also turns on which of these its command passes.
                command_inputs(member) if member.get("command") else None,
                pick.model_dump_json() if pick else None,
            )
            # Review (this can list a key live) does not hold: each team route's list is
            # read from storage (`reads_stored_account`, or a user-listed row).
            # Review finding (cap the seats before these checks) shown invalid: no
            # incident asks for a cap (Code rule 12), and a launch checks every distinct
            # seat too; `context.lists` keeps one read per key, CLI and release.
            if runtime not in keys:
                keys[runtime] = await _seat_key(
                    context, launch, target, seat, member, pick=pick
                )
            if key := keys[runtime]:
                plan.seat_keys[seat.seat_name] = key


@router.post(
    "/team-plans",
    response_model=TeamPreview,
    summary="Preview team lineups without launching",
)
async def plan_tasks(
    body: TeamPlanRequest,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    services: CoreServices,
    catalogs: ModelCatalogs,
    settings: ApiConfig,
) -> TeamPreview:
    """Authorize the selection before reading verified task files in batches."""
    output: dict[UUID, PlannedTask | None] = {}
    sources: dict[UUID, bytes] = {}
    trials = used_bytes = member_count = 0

    async def finish(next_offset: int | None = None) -> TeamPreview:
        """Read prices and seat keys after storage access and finish the page."""
        await price_plans(output, body, principal, session, services, catalogs)
        # Review (prime the admission as the launch does) does not hold: priming serves
        # gateway and catalog picks, and the preview admits neither.
        context = TeamLaunch(
            session,
            principal,
            services,
            settings,
            catalogs,
            # Only a gateway route reads it, and no seat here gets one.
            HarnessRegistryView.unavailable("the team preview routes no seat"),
            ModelAdmission(),
            lists={},
        )
        try:
            await name_seat_keys(output, sources, body, context)
        except Exception:  # noqa: BLE001 -- seat keys never cost the preview
            logger.warning("could not name a team's seat keys", exc_info=True)
            await session.rollback()
        return TeamPreview(tasks=output, trials=str(trials), next_offset=next_offset)

    try:
        digests = await read_visible_task_digests(session, principal, list(body.tasks))
        await session.close()
        budget = ManifestReadBudget()
        for batch in batched(body.tasks, MAX_CONCURRENT_MANIFEST_READS):
            with budget.working_set():
                manifests = await budget.read(storage, [digests[k] for k in batch])
                entries = {}
                composes = {}
                for task_id in batch:
                    entry = next(
                        (
                            e
                            for e in manifests[digests[task_id]]
                            if e.path == "task.toml"
                        ),
                        None,
                    )
                    if (
                        not entry
                        or not entry.digest
                        or entry.size is None
                        or entry.link is not None
                    ):
                        raise TaskTreeUnavailable(f"Missing task.toml for {task_id}")
                    entries[task_id] = entry
                    for other in manifests[digests[task_id]]:
                        # One too large to read here leaves the size task.toml gives.
                        if (
                            other.path == ENVIRONMENT_COMPOSE
                            and other.digest
                            and other.link is None
                            and (other.size or 0) <= MAX_FILE_BYTES
                        ):
                            composes[task_id] = other
                await budget.read_files(
                    storage, list(entries.values()), max_bytes=MAX_FILE_BYTES
                )
                for task_id, entry in entries.items():
                    raw = await budget.read_file(
                        storage, entry, max_bytes=MAX_FILE_BYTES
                    )
                    found = composes.get(task_id)
                    used_bytes += len(raw) + ((found.size or 0) if found else 0)
                    if output and used_bytes > MAX_FILE_BYTES:
                        return await finish(len(output))
                    # Read once its task is on the page, so a batch holds no others.
                    compose = None
                    if found:
                        compose = await budget.read_file(
                            storage, found, max_bytes=MAX_FILE_BYTES
                        )
                    try:
                        task = await asyncio.to_thread(
                            plan_version,
                            raw,
                            body.tasks[task_id],
                            body.rounds,
                            body.concurrency,
                            body.judge,
                            compose=compose,
                            batch=services.settings.gcpbatch,
                        )
                    except RunGroupRefused as exc:
                        # Review finding shown invalid: a closed session reads
                        # again, as `price_plans` relies on.
                        refused = await session.get(Task, task_id)
                        # Its owner can delete it while this request reads files.
                        if refused is None:
                            raise TaskTreeNotFound(f"no task {task_id}") from exc
                        # The launch's own status and words for this task.
                        raise HTTPException(
                            409, detail=f"task {refused.org}/{refused.name}: {exc}"
                        ) from exc
                    except (ValueError, TypeError) as exc:
                        raise HTTPException(
                            422,
                            detail=f"Check the team configuration for {task_id}",
                        ) from exc
                    # Return an oversized roster whole when it starts the page.
                    member_count += len(task.members) if task else 0
                    if output and member_count > TASK_ID_PAGE_SIZE:
                        return await finish(len(output))
                    output[task_id] = task
                    if task:
                        # Review finding shown invalid: the page ends once its files
                        # pass `MAX_FILE_BYTES`, so `sources` holds no more than that.
                        sources[task_id] = raw
                        trials += int(task.trials)
    except TaskTreeNotFound as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except TaskTreeUnavailable as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    return await finish()
