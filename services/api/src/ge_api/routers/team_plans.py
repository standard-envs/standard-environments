"""Read a private team's launch choices and count trials without creating jobs."""

import asyncio
from collections.abc import Callable, Coroutine
from contextlib import suppress
from datetime import datetime
from decimal import Decimal
from itertools import batched
from typing import Any
from uuid import UUID

import tomlkit
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, PositiveInt, field_validator

from ge_api.deps import CoreServices, CurrentUser, DbSession, ModelCatalogs, Storage
from ge_api.schemas import TASK_ID_PAGE_SIZE
from ge_api.services.authoring import MAX_FILE_BYTES
from ge_api.services.credentials import credential_health, list_credentials
from ge_api.services.jobs import _byok_launch_row
from ge_api.services.owner_key_spend import may_spend_owner_keys
from ge_api.services.platform_catalogs import admission_snapshot, stored_gateway_models
from ge_api.services.task_tree import (
    MAX_CONCURRENT_MANIFEST_READS,
    ManifestReadBudget,
    TaskTreeNotFound,
    TaskTreeUnavailable,
    read_visible_task_digests,
)
from ge_cli_core.models.job_env import judge_provider_for_selector
from ge_cli_core.models.model_providers import (
    AccessMode,
    ModelProvider,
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
    LineupPlan,
    SeatChoices,
    SeatTarget,
    TeamJudge,
    command_inputs,
    workflow,
)
from ge_core.gcp_batch.machine_types import machine_shape
from ge_core.gcp_batch.shape import (
    InvalidHostKernelMin,
    declared_task,
    sized_for,
    team_vm_resources,
)
from ge_core.models.credential import RUNNABLE_HEALTH, CredentialKind
from ge_core.ports.model_gateway import (
    CatalogModel,
    ModelCatalog,
    ModelPrice,
    ModelTarget,
)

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
        return cls.model_validate(
            {**member, "model_in_command": model, "reasoning_in_command": reasoning}
        )


class ComputePreview(BaseModel):
    """One trial's machine and its per-task peak concurrent footprint."""

    machine_type: str
    vcpus: int
    memory_mib: int
    peak_vms: int
    peak_vcpus: int
    peak_memory_mib: int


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


class TeamPreview(BaseModel):
    """An ordinary task has no team plan and contributes no team trials."""

    tasks: dict[UUID, PlannedTask | None]
    trials: str
    next_offset: PositiveInt | None = None


def plan_version(
    raw: bytes,
    choices: SeatChoices,
    rounds: int,
    concurrency: int,
    judge: TeamJudge | None = None,
    *,
    machine_type: str | None = None,
) -> PlannedTask | None:
    """Count unique runtimes with the CLI planner without expanding the grid."""
    team = workflow(raw)
    if not team:
        return None
    plan = Experiment(
        **choices.model_dump(), rounds=rounds, concurrency=concurrency, judge=judge
    )
    grid = LineupPlan(team, plan)
    compute = None
    if machine_type and team["members"]:
        try:
            declared = declared_task(raw)
        except InvalidHostKernelMin:
            declared = None
        selected = None
        if declared is not None:
            cpus, memory = team_vm_resources(declared, n_agents=len(team["members"]))
            selected = sized_for(
                machine_type, cpus, memory, at_once=1, declared=True, reserve=True
            )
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


async def price_plans(
    output: dict[UUID, PlannedTask | None],
    body: TeamPlanRequest,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    catalogs: ModelCatalogs,
) -> None:
    """Attach rates from stored catalogs without resolving credential material."""
    judge_row = None
    judge_model = None
    if body.judge:
        selector = body.judge.env.get("REWARDKIT_JUDGE")
        judge_row = own_key_judge_row(selector or "")
        provider = judge_provider_for_selector(selector)
        if provider is None or provider.access_mode is AccessMode.USER_ENDPOINT:
            judge_model = None
        elif judge_row and selector:
            judge_model = own_key_judge_model(selector)
        elif (
            provider.judge_via_platform_gateway
            and provider.judge_route_wrapper
            and selector
        ):
            judge_model = selector.removeprefix(f"{provider.judge_route_wrapper}/")
        else:
            judge_model = selector

    key_ids: set[UUID] = set()
    platform_ids: set[str] = set()
    proxy = services.litellm_proxy

    def gather(
        model: str | None, credential_id: UUID | None, *, key: bool, platform: bool
    ) -> None:
        """Collect possible stored sources before opening a database session."""
        if not model or proxy is None:
            return
        if credential_id is not None:
            if key:
                key_ids.add(credential_id)
        elif platform and may_spend_owner_keys(principal, services.settings):
            with suppress(ValueError):
                platform_ids.add(
                    gateway_provider_for_model(
                        normalize_platform_gateway_model(model)
                    ).id
                )

    if body.judge and any(plan is not None for plan in output.values()):
        gather(
            judge_model,
            body.judge.credential_id,
            key=judge_row is not None,
            platform=judge_row is None,
        )
    for task_id, plan in output.items():
        if plan is None:
            continue
        for selection in body.tasks[task_id].seats.values():
            if not isinstance(selection, SeatTarget) or selection.gateway != "litellm":
                continue
            valid_key = False
            if selection.credential_id is not None and selection.provider_model_id:
                with suppress(ValueError):
                    ModelTarget(selection.harness, selection.provider_model_id)
                    valid_key = True
            gather(
                selection.provider_model_id,
                selection.credential_id,
                key=valid_key,
                platform=True,
            )

    credentials = {}
    if key_ids:
        rows = await list_credentials(session, user_id=principal.user_id)
        await session.close()
        credentials = {
            item.credential_id: item for item in rows if item.credential_id in key_ids
        }
    needs_byok = any(
        credential.kind is CredentialKind.API_KEY
        and credential_health(credential) in RUNNABLE_HEALTH
        and services.settings.cheaperinference_byok_enabled
        and services.gateway_route_lifecycle is not None
        for credential in credentials.values()
    )
    needs_public = "openrouter" in platform_ids or needs_byok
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
        await session.close()

    async def quote(
        name: str,
        model: str | None,
        credential_id: UUID | None,
        *,
        harness: str | None = None,
        judge_row: ModelProvider | None = None,
    ) -> PricePreview:
        """Quote a proven gateway route or leave the participant unpriced."""
        price: ModelPrice | None = None
        if model and proxy is not None:
            if (
                credential_id is None
                and judge_row is None
                and may_spend_owner_keys(principal, services.settings)
            ):
                try:
                    qualified = normalize_platform_gateway_model(model)
                    provider = gateway_provider_for_model(qualified)
                except ValueError:
                    provider = None
                if provider is not None:
                    if provider.id == "openrouter":
                        models = public.models if public is not None else ()
                    else:
                        models = gateway_lists.get(provider.id) or ()
                    price = next(
                        (
                            item.price
                            for item in models
                            if item.provider_model_id == gateway_selection_id(qualified)
                            and item.available
                            and item.price is not None
                        ),
                        None,
                    )
            elif (
                credential_id is not None
                and (credential := credentials.get(credential_id)) is not None
            ):
                if (
                    credential.kind is CredentialKind.API_KEY
                    and credential_health(credential) in RUNNABLE_HEALTH
                    and services.settings.cheaperinference_byok_enabled
                    and services.gateway_route_lifecycle is not None
                ):
                    row = judge_row
                    if row is None and harness:
                        try:
                            target = ModelTarget(harness, model)
                        except ValueError:
                            target = None
                        if target is not None:
                            row = await asyncio.to_thread(
                                _byok_launch_row,
                                [target],
                                credential.provider,
                                via_gateway=True,
                            )
                    if (
                        row
                        and row.credential_provider is credential.provider
                        and (canonical := own_key_model(row, model))
                    ):
                        model_id = canonical.removeprefix(f"{row.harbor_model_prefix}/")
                        if public is not None:
                            if row.id == "openrouter":
                                price = next(
                                    (
                                        item.price
                                        for item in public.models
                                        if item.provider_model_id == model_id
                                        and item.available
                                        and item.price is not None
                                    ),
                                    None,
                                )
                            else:
                                price = catalogs.openrouter_price_for(
                                    row.id, model_id, public
                                )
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
        judge = await quote(
            "Judge", judge_model, body.judge.credential_id, judge_row=judge_row
        )
    for task_id, plan in output.items():
        if plan is None:
            continue
        seats = []
        choices = body.tasks[task_id].seats
        for member in plan.members:
            choice = choices.get(member.name)
            if isinstance(choice, SeatTarget) and choice.gateway == "litellm":
                seat = await quote(
                    member.name,
                    choice.provider_model_id,
                    choice.credential_id,
                    harness=choice.harness,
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
) -> TeamPreview:
    """Authorize the selection before reading verified task files in batches."""
    output: dict[UUID, PlannedTask | None] = {}
    trials = used_bytes = member_count = 0

    async def finish(next_offset: int | None = None) -> TeamPreview:
        """Read prices after storage access and finish the ordered page."""
        await price_plans(output, body, principal, session, services, catalogs)
        return TeamPreview(tasks=output, trials=str(trials), next_offset=next_offset)

    try:
        digests = await read_visible_task_digests(session, principal, list(body.tasks))
        await session.close()
        budget = ManifestReadBudget()
        for batch in batched(body.tasks, MAX_CONCURRENT_MANIFEST_READS):
            with budget.working_set():
                manifests = await budget.read(storage, [digests[k] for k in batch])
                entries = {}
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
                await budget.read_files(
                    storage, list(entries.values()), max_bytes=MAX_FILE_BYTES
                )
                for task_id, entry in entries.items():
                    raw = await budget.read_file(
                        storage, entry, max_bytes=MAX_FILE_BYTES
                    )
                    used_bytes += len(raw)
                    if output and used_bytes > MAX_FILE_BYTES:
                        return await finish(len(output))
                    try:
                        task = await asyncio.to_thread(
                            plan_version,
                            raw,
                            body.tasks[task_id],
                            body.rounds,
                            body.concurrency,
                            body.judge,
                            machine_type=services.settings.gcpbatch.machine_type,
                        )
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
                        trials += int(task.trials)
    except TaskTreeNotFound as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except TaskTreeUnavailable as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    return await finish()
