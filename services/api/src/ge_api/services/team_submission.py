"""Turn team lineups into frozen targets and their jobs: one per run-group slot, or
a single job of one task, and copy a job's lineup onto its retry."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobCredential,
    JobSeatCredential,
    JobSubmission,
    JobTeamLineup,
    JobTeamSeat,
    Task,
    UserCredential,
)
from ge_api.schemas import (
    RUN_GROUP_TARGET_LIMIT,
    JobSubmitRequest,
    RunGroupLaunchRequest,
)
from ge_api.services.bundles import open_launcher_bundle
from ge_api.services.continuation import plan_continuation
from ge_api.services.credentials import (
    CREDENTIAL_RUN_SECONDS_CONFIG_KEY,
    CredentialForbidden,
    CredentialNotFound,
    CredentialPreflight,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
    assert_usable_for_run,
    credential_health,
    credential_requirements_for_agents,
    lock_credential_admission_scope,
    preferred_credential,
    reresolve_for_retry,
)
from ge_api.services.endpoints import (
    OVER_COPIED_BUDGET_REFUSAL,
    owned_alias_facts,
    self_hosted_seat_refusal,
)
from ge_api.services.job_env import build_job_env
from ge_api.services.jobs import (
    DraftRunSubject,
    EffortUnnamed,
    JobSubmissionRefused,
    ModelAdmission,
    PlatformGatewayIntent,
    _declared_run_seconds,
    _incompatible_active_fields,
    _judge_rides_platform_gateway,
    _litellm_byok_intent,
    _lock_submission_scope,
    _own_key_routing,
    _platform_gateway_intent,
    _refuse_a_gateway_tier_without_effort,
    _refuse_a_tiered_model_without_effort,
    active_task_job,
    endpoint_option_kwargs,
    estimate_task_job_usd,
    gateway_option_models,
    launch_judge_env,
    launch_option_kwargs,
    require_judge_key,
    sandbox_columns,
    source_build_environment,
    submission_hold,
    task_job_config,
)
from ge_api.services.launch_admission import admit_launch
from ge_api.services.model_catalogs import (
    credential_models_catalog,
    credential_ref,
    user_listed_catalog,
)
from ge_api.services.owner_key_spend import (
    OWNER_KEYS_SPEND_REFUSAL,
    may_spend_owner_keys,
    spends_owner_keys,
)
from ge_api.services.plugin_runs import SeatGateway
from ge_api.services.run_groups import PreparedRunGroup, RunGroupRefused, SelectedTask
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.start_env import (
    agent_login_env,
    declared_gateway_seats,
    launcher_gateway_origin,
    start_sh_grading,
)
from ge_api.services.task_storage import task_storage_reachable
from ge_api.settings import ApiSettings
from ge_cli_core.models.job_env import judge_provider_for_selector
from ge_cli_core.models.model_providers import (
    CatalogSource,
)
from ge_cli_core.models.model_shapes import is_self_hosted_alias
from ge_cli_core.team import (
    TEAM_HARNESS,
    Experiment,
    LineupChoices,
    LineupPlan,
    SeatChoice,
    SeatCredential,
    SeatOverride,
    SeatTarget,
    admitted_model,
    command_inputs,
    launched_reasoning,
    planned_reasoning,
    runs_own_command,
    used_reasoning,
    workflow,
)
from ge_cli_core.team import TeamJudge as JudgeSelection
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.bundle import LegacyTarballBundle, read_bundle_files
from ge_core.gcp_batch.start_sh import START_SH_KEY
from ge_core.harbor.continuation import TaskContinuation
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor.launch_options import (
    EFFORT_OPTION,
    LaunchOptionKind,
    user_facing_launch_options,
)
from ge_core.harbor.launcher_inputs import (
    FrozenLauncherInputs,
    LauncherInputDeclaration,
    MemberValues,
    render_launcher_inputs,
)
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    TeamCatalogUnread,
    TeamCliRoute,
    TeamCredential,
    harness_admits_model,
    native_credential_provider,
    resolve_team_judge,
    resolve_team_seat,
    seat_harnesses,
    team_cli_route,
    team_owner_route,
)
from ge_core.harbor.team_contract import authored_workflow
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.load_settings import configuration_settings
from ge_core.models.start_env import ENV_EXAMPLES, launcher_gateway_env_names
from ge_core.ports.gateway_route import GatewayRouteLifecycle
from ge_core.ports.identity import Principal
from ge_core.ports.meter import enforce_ceiling
from ge_core.ports.model_gateway import ModelCatalog
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.task_judge import names_no_judge_selector


@dataclass(frozen=True, slots=True)
class TeamTargetSeat:
    """One seat of one lineup, named as `run_group_team_target_seats` stores it."""

    seat_name: str
    role: str | None
    cli: str
    model: str | None
    reasoning: str | None
    command_bound_model: bool
    command_bound_reasoning: bool
    is_scripted: bool
    is_override: bool
    harness_version: str | None = None
    credential_id: UUID | None = None
    gateway: str | None = None
    options: dict[str, Any] = field(default_factory=dict)
    #: What the seat was admitted to run on its key; stored beside that key, because
    #: `job_team_seats.options` feeds the public evaluation digest.
    binding: dict[str, Any] | None = None

    @property
    def key(self) -> tuple[Any, ...]:
        """What admission checks: a seat that differs only by lineup is checked once."""
        return (
            self.seat_name,
            self.cli,
            self.model,
            self.reasoning,
            self.credential_id,
        )


#: A model seat's saved key, or None on the platform's gateway, and its binding.
SeatGrant = tuple[UUID | None, dict[str, Any] | None]


@dataclass(frozen=True, slots=True)
class TeamTarget:
    """One distinct lineup every task of the group runs."""

    lineup_digest: str
    #: The lineup without keys or compaction choices, which split no cohort (ADR-0070).
    cohort_digest: str
    seats: tuple[TeamTargetSeat, ...]


@dataclass(frozen=True, slots=True)
class TeamPlan:
    """A group's lineups, and each task's own full roster for each of them."""

    targets: tuple[TeamTarget, ...]
    teams: Mapping[UUID, Sequence[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class ChildSandbox:
    """Where one task's jobs run and what they wait for before they start."""

    environment: str
    environment_kwargs: dict[str, Any]
    image_publish_workflow_id: str | None = None
    preflight_pending: bool = False


#: The `job_team_seats` columns a target seat fills.
JOB_SEAT = tuple(c.name for c in JobTeamSeat.__table__.columns if c.name != "job_id")


def _runtime_keys(plan: LineupPlan, named: Mapping[str, UUID]) -> dict[str, UUID]:
    """Each distinct runtime's key; two names for one runtime must agree on it."""
    # Review finding shown invalid (PR 4338): only a launch that compares lineups
    # collapses names. In any other, each seat keeps its own key, so none conflict.
    keys: dict[str, UUID] = {}
    for label, credential_id in named.items():
        if label not in plan.aliases:
            raise ValueError(f"profile_credentials names no agent seat: {label!r}")
        if keys.setdefault(plan.aliases[label], credential_id) != credential_id:
            raise ValueError(
                f"{label!r} runs the same CLI and model as another name with a "
                "different credential; give both one credential"
            )
    return keys


def _cohort_digests(plan: LineupPlan) -> list[str]:
    """Hash the effective team with its catalog picks, without keys or compaction."""
    if plan.bindings:
        seats: dict[str, SeatChoice] = {
            name: target.model_copy(update={"credential_id": None, "compaction": None})
            for name, target in plan.overrides.items()
        }
        plan = LineupPlan(plan.team, Experiment(seats=seats))
    return [digest for digest, _ in plan.targets()]


def plan_lineups(
    raw: bytes,
    run: RunGroupLaunchRequest | JobSubmitRequest,
    harness_versions: Mapping[str, str],
) -> tuple[tuple[TeamTarget, ...], list[dict[str, Any]]]:
    """The distinct lineups *run* selects from one task.toml, in the planner's order,
    and the full roster of each."""
    assert run.team_lineup is not None
    if not (team := workflow(raw)):
        raise ValueError("its task.toml declares no team")
    plan = LineupPlan(
        authored_workflow(team), Experiment(**run.team_lineup.model_dump())
    )
    if isinstance(run, JobSubmitRequest) and plan.count > 1:
        if run.start_sh is not None:
            raise ValueError(
                f"a package job runs one lineup, not {plan.count}; "
                "choose one lineup with team_lineup.seats"
            )
        raise ValueError(
            f"a job runs one lineup, not {plan.count}; launch them through "
            "POST /run-groups"
        )
    if plan.count > RUN_GROUP_TARGET_LIMIT:
        raise ValueError(
            f"{plan.count} lineups are more than the {RUN_GROUP_TARGET_LIMIT} "
            "targets one run group holds"
        )
    keys = _runtime_keys(plan, run.profile_credentials)

    def seat(member: dict[str, Any], label: str | None) -> TeamTargetSeat:
        """One resolved member, running the runtime *label* names."""
        name = member["name"]
        model_bound, reasoning_bound = command_inputs(member)
        choice = run.team_lineup.seats.get(name) if run.team_lineup else None
        catalog = choice if isinstance(choice, SeatTarget) else None
        return TeamTargetSeat(
            seat_name=name,
            role=member.get("role"),
            cli=member["cli"],
            model=member.get("model"),
            reasoning=planned_reasoning(member, choice),
            command_bound_model=model_bound,
            command_bound_reasoning=reasoning_bound,
            is_scripted=label is None,
            is_override=catalog is not None or label != plan.base.get(name),
            harness_version=harness_versions.get(catalog.harness) if catalog else None,
            credential_id=choice.credential_id if choice else keys.get(label or ""),
            gateway=catalog.gateway if catalog else None,
            options=dict(catalog.options) if catalog else {},
        )

    targets, teams = [], []
    for assigned, (digest, team), cohort in zip(
        plan.assignments(), plan.targets(), _cohort_digests(plan), strict=True
    ):
        seats = tuple(seat(m, assigned.get(m["name"])) for m in team["members"])
        targets.append(TeamTarget(digest, cohort, seats))
        teams.append(team)
    return tuple(targets), teams


def unusable_team_fields(exc: ValidationError) -> str:
    """Name the team fields a hosted team cannot use, by location only."""
    fields = {".".join(map(str, error["loc"])) for error in exc.errors()}
    return f"a hosted team cannot use {', '.join(sorted(fields))}"


async def _read_lineups(
    storage: ObjectStorage,
    name: str,
    archive_digest: str | None,
    run: RunGroupLaunchRequest | JobSubmitRequest,
    harness_versions: Mapping[str, str],
) -> tuple[tuple[TeamTarget, ...], list[dict[str, Any]]]:
    """The lineups *run* selects from the stored task *name*, refused by that name."""
    try:
        with task_storage_reachable(storage):
            files = await read_bundle_files(
                storage, archive_digest or "", ("task.toml",)
            )
        return await asyncio.to_thread(
            plan_lineups, files["task.toml"], run, harness_versions
        )
    # Review finding shown invalid: a malformed member is a ValidationError below,
    # so a KeyError here is only a bundle with no task.toml.
    except (FileNotFoundError, LegacyTarballBundle, KeyError) as exc:
        raise RunGroupRefused(f"task {name} has no readable task.toml") from exc
    except ValidationError as exc:
        # Locations only: a member's prompt and command are private to the task.
        raise RunGroupRefused(f"task {name}: {unusable_team_fields(exc)}") from exc
    except ValueError as exc:
        raise RunGroupRefused(f"task {name}: {exc}") from exc


async def plan_group(
    storage: ObjectStorage,
    prepared: PreparedRunGroup,
    run: RunGroupLaunchRequest,
    harness_versions: Mapping[str, str],
) -> TeamPlan:
    """Every task's lineups, refused unless all tasks run the same ones: a group
    stores one lineup and one roster per target for all of its tasks."""
    shared: tuple[TeamTarget, ...] | None = None
    teams = {}
    for selected in prepared.tasks:
        name = f"{selected.task.org}/{selected.task.name}"
        targets, teams[selected.task.task_id] = await _read_lineups(
            storage, name, selected.ran.archive_digest, run, harness_versions
        )
        if shared is not None and targets != shared:
            raise RunGroupRefused(
                f"task {name} has a different team from the first task; launch "
                "tasks with different teams as separate run groups"
            )
        shared = targets
    assert shared is not None
    return TeamPlan(shared, teams)


async def _team_credential(
    session: AsyncSession,
    catalogs: ModelCatalogService | None,
    key: UserCredential,
    role: CredentialRole,
    route: TeamCliRoute | None,
    version: str | None,
    lists: dict[tuple[Any, ...], ModelCatalog] | None = None,
) -> TeamCredential:
    """*key* with its own model list, read once per *lists* entry when given one. A
    judge the gateway serves has no CLI *route*."""
    row = route.catalog_provider if route else None
    read = (key.credential_id, row.id if row else None, version)
    if lists is not None and read in lists:
        catalog = lists[read]
    elif row is not None and row.catalog_source is CatalogSource.USER_LISTED:
        catalog = await user_listed_catalog(session, row, key, version=version)
    elif catalogs is None:
        raise JobSubmissionRefused("its credential's models cannot be read")
    else:
        catalog = await credential_models_catalog(session, catalogs, key)
    if lists is not None:
        lists[read] = catalog
    return TeamCredential(
        credential_id=key.credential_id,
        role=role,
        provider=key.provider,
        kind=key.kind,
        route=route.mode if route else "byok",
        catalog=catalog,
    )


async def _seat_binding(
    session: AsyncSession,
    catalogs: ModelCatalogService | None,
    seat: TeamTargetSeat | JobTeamSeat,
    key: UserCredential | None,
    *,
    versions: Mapping[str, str],
    frozen: Mapping[str, str] | None = None,
    selection: SeatChoice | None = None,
    lists: dict[tuple[Any, ...], ModelCatalog] | None = None,
    allow_default_effort: bool = False,
) -> dict[str, Any] | None:
    """What *seat* runs on *key*, or none for a script, with no credential material. Its
    release is the pick in *versions*, else *frozen*'s, else its model list's."""
    member = {"cli": seat.cli, "model": seat.model, "reasoning": seat.reasoning}
    credential = version = release = None
    try:
        if not seat.is_scripted:
            if key is None:
                raise JobSubmissionRefused(
                    "a model seat needs a saved credential, and none was picked or "
                    "could be chosen for it"
                )
            route = team_cli_route(seat.cli, key.provider, key.kind)
            version = versions.get(route.harness)
            # As in an ordinary run, only a pick must match its list's release.
            release = version or (frozen or {}).get(route.harness)
            credential = await _team_credential(
                session, catalogs, key, CredentialRole.AGENT, route, release, lists
            )
            named = {"credential_id": key.credential_id}
            selection = (selection or SeatCredential(**named)).model_copy(update=named)
        choice = resolve_team_seat(
            member,
            selection,
            version=version,
            credential=credential,
            allow_default_effort=allow_default_effort,
        )
    except ValueError as exc:
        raise JobSubmissionRefused(str(exc)) from exc
    if choice is None:
        return None
    return {
        "provider": choice.provider.value,
        "kind": choice.kind.value,
        "route": choice.route,
        "protocol": choice.protocol,
        "harness": choice.harness,
        "version": release or choice.version,
        "model": choice.model,
        "effort": choice.effort,
    }


async def require_team_judge(
    session: AsyncSession,
    catalogs: ModelCatalogService | None,
    env: Mapping[str, str] | None,
    key: UserCredential | None,
) -> None:
    """Refuse a team's judge unless its own key serves the model its selectors name.
    A run that names neither keeps the task's own grading."""
    selector = (env or {}).get("REWARDKIT_JUDGE")
    if not selector and key is None:
        return
    if not selector or key is None:
        raise JobSubmissionRefused(
            "a team's judge needs both REWARDKIT_JUDGE and a judge credential"
        )
    route = None
    row = judge_provider_for_selector(selector)
    try:
        if row is not None and row.harness:
            route = team_cli_route(row.harness, key.provider, key.kind)
        resolve_team_judge(
            JudgeSelection(env=dict(env or {}), credential_id=key.credential_id),
            version=None,
            credential=await _team_credential(
                session, catalogs, key, CredentialRole.JUDGE, route, None
            ),
        )
    except ValueError as exc:
        raise JobSubmissionRefused(f"judge: {exc}") from exc


@dataclass(frozen=True, slots=True)
class TeamLaunch:
    """What every check and job of one team launch reads."""

    session: AsyncSession
    principal: Principal
    services: Services
    settings: ApiSettings
    catalogs: ModelCatalogService
    registry: HarnessRegistryView
    admission: ModelAdmission
    #: Each catalog seat's release: the launch's pick, else the newest one.
    versions: Mapping[str, str] = field(default_factory=dict)
    #: One preview's read lists, so seats sharing one read it once; a launch has none.
    lists: dict[tuple[Any, ...], ModelCatalog] | None = None

    @property
    def seat_gateway(self) -> SeatGateway:
        """Use the launch's gateway switch and reuse its catalog listings."""
        return SeatGateway(
            self.services.gateway_route_lifecycle,
            self.catalogs,
            self.admission,
            own_keys=self.services.settings.cheaperinference_byok_enabled,
        )

    async def _own_key(
        self, seat: TeamTargetSeat, launch: RunGroupLaunchRequest | JobSubmitRequest
    ) -> dict[CredentialRole, Any]:
        """The seat's named key, owned, live and of a kind its CLI takes when no gateway
        sits between; a seat that names none gets the one an ordinary run would."""
        user_id = self.principal.user_id
        if seat.credential_id is None:
            harnesses = seat_harnesses(seat.cli, seat.model)
            if seat.is_scripted or seat.gateway or not harnesses:
                return {}
            # Review (ask before a sign-in is attached) does not hold: an ordinary run
            # and an untouched `cursor-cli` seat hand over the same one unasked. A key
            # on a `direct` route, which an ordinary run needs named, is left out.
            if len(harnesses) > 1 or native_credential_provider(harnesses[0]) is None:
                return await self._listed_key(seat, launch, harnesses)
            selected = await self.admission.select(
                self.session,
                user_id=user_id,
                agents=[harnesses[0]],
                judge_credential_id=launch.judge_credential_id,
                task_default_judge=names_no_judge_selector(launch.env.as_mapping()),
            )
            return {
                role: key
                for role, key in selected.items()
                if role is CredentialRole.AGENT
            }
        if (
            seat.gateway
            or isinstance(launch, JobSubmitRequest)
            and launch.start_sh is not None
            or credential_requirements_for_agents([seat.cli]) == [None]
        ):
            key = await assert_usable_for_run(
                self.session, credential_id=seat.credential_id, user_id=user_id
            )
            return {CredentialRole.AGENT: key}
        return await self.admission.select(
            self.session,
            user_id=user_id,
            agents=[seat.cli],
            agent_credential_id=seat.credential_id,
        )

    async def _listed_key(
        self,
        seat: TeamTargetSeat,
        launch: RunGroupLaunchRequest | JobSubmitRequest,
        harnesses: Sequence[str],
    ) -> dict[CredentialRole, Any]:
        """The default or only saved key that can run *seat*, on the first of
        *harnesses* that has one, never the judge's or one on a `direct` route."""
        usable: dict[str, list[UserCredential]] = {}
        unread: Exception | None = None
        choices = launch.team_lineup.seats if launch.team_lineup else {}
        user_id = self.principal.user_id
        for key in await self.admission.stored(self.session, user_id=user_id):
            judges = key.credential_id == launch.judge_credential_id
            if judges or credential_health(key) not in RUNNABLE_HEALTH:
                continue
            # Review (try Grok Build on another provider's key for a Grok model) does
            # not hold: with no key named, an ordinary Grok Build run takes only xAI's.
            try:
                if team_cli_route(seat.cli, key.provider, key.kind).mode == "direct":
                    continue
                binding = await _seat_binding(
                    self.session,
                    self.catalogs,
                    seat,
                    key,
                    versions=launch.harness_versions,
                    selection=choices.get(seat.seat_name),
                    lists=self.lists,
                )
            except (JobSubmissionRefused, ValueError) as exc:
                if isinstance(exc.__cause__, TeamCatalogUnread):
                    unread = exc
                continue
            if binding is not None:
                usable.setdefault(binding["harness"], []).append(key)
        keys = next((usable[name] for name in harnesses if name in usable), None)
        if keys is None:
            if unread is not None:
                raise unread
            return {}
        if (preferred := preferred_credential(keys)) is None:
            raise CredentialSelectionAmbiguous(
                "more than one stored credential could run this seat ("
                + ", ".join(sorted(repr(key.label) for key in keys))
                + "); name one explicitly with credential_id"
            )
        return {CredentialRole.AGENT: preferred}

    async def _gateway_intent(
        self, seat: TeamTargetSeat, *, own_key: bool
    ) -> PlatformGatewayIntent:
        """What a gateway seat routes to, on the caller's key or the platform's."""
        lifecycle = self.services.gateway_route_lifecycle
        user_id = self.principal.user_id
        if lifecycle is None:
            raise JobSubmissionRefused("LiteLLM gateway is not configured")
        if own_key and not self.services.settings.cheaperinference_byok_enabled:
            raise JobSubmissionRefused("user-funded routing is not enabled")
        route: dict[str, Any] = {
            "targets": (),
            "agents": [seat.cli],
            "models": [seat.model] if seat.model else None,
            "submitted_by": user_id,
            "credential_id": seat.credential_id,
            "judge_selector": None,
            "judge_credential_id": None,
            "self_hosted": await owned_alias_facts(
                self.session,
                user_id=user_id,
                aliases=[seat.model],
                hold_sampling=True,
            )
            if seat.model and is_self_hosted_alias(seat.model)
            else {},
        }
        intent = (
            await _litellm_byok_intent(
                self.session,
                lifecycle,
                self.registry,
                self.catalogs,
                job_id=uuid4(),
                admission=self.admission,
                **route,
            )
            if own_key
            else _platform_gateway_intent(
                lifecycle, registry=self.registry, litellm_key=None, **route
            )
        )
        if intent is None:
            raise JobSubmissionRefused("its credential has no gateway route")
        entry = intent.deployment_alias or intent.plan.gateway_model
        if not may_spend_owner_keys(
            self.principal, self.services.settings
        ) and spends_owner_keys(own_key, entry, None):
            raise JobSubmissionRefused(OWNER_KEYS_SPEND_REFUSAL)
        return intent

    def _owner_binding(
        self,
        seat: TeamTargetSeat,
        choice: SeatTarget,
        versions: Mapping[str, str],
        intent: PlatformGatewayIntent,
    ) -> dict[str, Any]:
        """What *seat* runs on the platform's gateway: `_seat_binding`'s record with no
        kind of saved key, and what a self-hosted model's endpoint said of it."""
        if choice.compaction is not None:
            raise JobSubmissionRefused("unsupported team seat option")
        model = intent.plan.gateway_model
        try:
            route = team_owner_route(seat.cli, model)
        except ValueError as exc:
            raise JobSubmissionRefused(str(exc)) from exc
        provider = route.catalog_provider.credential_provider
        assert provider is not None
        return {
            "provider": provider.value,
            "kind": None,
            "route": route.mode,
            "protocol": route.protocol,
            "harness": route.harness,
            "version": versions.get(route.harness) or self.versions.get(route.harness),
            "model": model,
            "effort": seat.reasoning,
            **_self_hosted_record(intent),
        }

    async def preview_endpoint_options(self, seat: TeamTargetSeat) -> None:
        """Check an explicit self-hosted choice without reserving its deployment."""
        if (
            seat.credential_id is None
            and seat.options
            and seat.model
            and is_self_hosted_alias(seat.model)
        ):
            facts = await owned_alias_facts(
                self.session, user_id=self.principal.user_id, aliases=[seat.model]
            )
            served = facts.get(seat.model)
            if served is not None and served.copied_over_budget:
                raise JobSubmissionRefused(OVER_COPIED_BUDGET_REFUSAL)
            endpoint_option_kwargs(
                seat.cli, seat.options, served.catalog_model if served else None
            )

    async def _catalog_options(
        self,
        seat: TeamTargetSeat,
        selected: dict[CredentialRole, Any],
        intent: PlatformGatewayIntent | None,
    ) -> dict[str, Any]:
        """A catalog seat's options, once its model, route and level pass what a
        single-agent launch of that harness must."""
        if intent is not None and intent.endpoint_model is not None:
            return endpoint_option_kwargs(seat.cli, seat.options, intent.endpoint_model)
        row = self.catalogs.provider_for_harness(seat.cli)
        read: dict[str, Any] = {
            "session": self.session,
            "admission": self.admission,
        }
        if seat.gateway:
            key = selected.get(CredentialRole.AGENT)
            if intent is None:
                intent = await self._gateway_intent(seat, own_key=True)
            model = intent.plan.gateway_model
            kwargs = launch_option_kwargs(
                row,
                agent=seat.cli,
                agent_options=seat.options,
                catalog_models=await gateway_option_models(
                    self.catalogs,
                    seat.cli,
                    model,
                    credential=credential_ref(key) if key is not None else None,
                    **read,
                )
                if seat.options
                else (),
                gateway_provider=model.partition("/")[0],
            )
            await _refuse_a_gateway_tier_without_effort(
                self.catalogs, [seat.cli], model, kwargs, **read
            )
            return kwargs
        models = [seat.model] if seat.model else []
        version = seat.harness_version
        served = await self.admission(
            self.session,
            models=models,
            selected=selected,
            catalogs=self.settings.credential_model_catalogs,
            service=self.catalogs,
            agents=[seat.cli],
            harness_versions={seat.cli: version} if version else None,
            # The page sends the id its list shows; `_seat_binding` takes either name.
            by_id=True,
        )
        listed = served.get(row.id) if row is not None else None
        picked = [
            model
            for model in (listed.models if listed is not None else ())
            if seat.model in (model.provider_model_id, model.harbor_model_name)
        ]
        kwargs = launch_option_kwargs(
            row, agent=seat.cli, agent_options=seat.options, catalog_models=picked
        )
        _refuse_a_tiered_model_without_effort(
            self.catalogs,
            served,
            [seat.cli],
            [model.harbor_model_name for model in picked],
            kwargs,
        )
        return kwargs

    async def admit(
        self,
        launch: RunGroupLaunchRequest | JobSubmitRequest,
        targets: Sequence[TeamTarget],
    ) -> tuple[TeamTarget, ...]:
        """*targets* once each distinct seat passed, with its key, options, binding."""
        choices = launch.team_lineup.seats if launch.team_lineup else {}
        admitted: dict[tuple[Any, ...], dict[str, Any]] = {}
        distinct = {seat.key: seat for target in targets for seat in target.seats}
        for key, seat in distinct.items():
            choice = choices.get(seat.seat_name)
            try:
                selected = await self._own_key(seat, launch)
                own = selected.get(CredentialRole.AGENT)
                intent = (
                    await self._gateway_intent(seat, own_key=False)
                    if isinstance(choice, SeatTarget) and seat.gateway and own is None
                    else None
                )
                options = (
                    await self._catalog_options(seat, selected, intent)
                    if isinstance(choice, SeatTarget)
                    else {}
                )
                binding = (
                    self._owner_binding(seat, choice, launch.harness_versions, intent)
                    if isinstance(choice, SeatTarget) and intent is not None
                    else await _seat_binding(
                        self.session,
                        self.catalogs,
                        seat,
                        own,
                        versions=launch.harness_versions,
                        frozen=self.versions
                        if isinstance(choice, SeatTarget)
                        else None,
                        selection=choice,
                        lists=self.lists,
                    )
                )
            except (
                JobSubmissionRefused,
                CredentialUnusable,
                CredentialSelectionAmbiguous,
            ) as exc:
                raise RunGroupRefused(f"seat {seat.seat_name!r}: {exc}") from exc
            admitted[key] = {"options": options, "binding": binding}
            if own is not None:
                admitted[key]["credential_id"] = own.credential_id
            if isinstance(choice, SeatTarget) and binding is not None:
                admitted[key]["harness_version"] = binding["version"]
        return tuple(
            replace(
                target,
                seats=tuple(replace(s, **admitted[s.key]) for s in target.seats),
            )
            for target in targets
        )


def _self_hosted_record(intent: PlatformGatewayIntent) -> dict[str, Any]:
    """What an ordinary route freezes for a self-hosted model, as JSON returns it, or
    nothing for another model. Speed-only settings and lanes are not its setup."""
    if intent.deployment_alias is None:
        return {}
    settings = configuration_settings(intent.model_load_settings)
    # Review finding (cap what a large team copies of this) declined: true, but no
    # incident asks for a cap (Code rule 12). A seat's binding is 490 bytes with four
    # extra arguments and 33 kB at `MAX_COPIED_SETTINGS_BYTES`, stored once per job.
    return {
        "self_hosted": {
            "entry": intent.deployment_alias,
            "quantization": intent.model_quantization,
            "context_length": intent.model_context_length,
            "sampling": intent.model_sampling,
            "load_settings": {
                name: value if isinstance(value, str) else list(value)
                for name, value in settings.items()
            },
        }
    }


def _launched_effort(
    member: Mapping[str, Any], binding: Mapping[str, Any]
) -> str | None:
    """The effort *member* starts with as *binding* admits it. On a gateway key the
    worker gives the task's command the served name, which holds no level."""
    served = binding["route"] == "byok"
    return launched_reasoning(
        dict(member), binding["model"], binding["effort"], served=served
    )


def _frozen_binding(
    member: Mapping[str, Any], binding: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """*binding* without an effort that the task's own command does not pass, so that
    Harbor's class sets none either."""
    if binding is None:
        return None
    effort = binding["effort"] and _launched_effort(member, binding)
    return {**binding, "effort": effort}


def _frozen_runtime(
    member: Mapping[str, Any], binding: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The model and effort *member* runs as admitted. A tier in its model's name moves
    to its effort, unless its own command has no place for one; one it needs stays."""
    if binding is None:
        return {}
    model, effort = member["model"], binding["effort"]
    if binding["kind"] is None:
        # As on an ordinary run, the model the gateway serves; a retry reads this name
        # to tell whose keys pay.
        return {"model": binding["model"], "reasoning": effort}
    if effort is None:
        # A level Harbor cannot take: its own command passes it, or the runner logs it.
        own = runs_own_command(dict(member))
        level = (
            _launched_effort(member, binding) if own else used_reasoning(dict(member))
        )
        named = member.get("reasoning") is not None
        return {"reasoning": level} if named or level else {}
    if not member.get("command") or command_inputs(dict(member))[1]:
        model = model.replace("{reasoning}", effort)
        base, tier = admitted_model(model, binding["model"])
        model = base if tier == effort else model
    return {"model": model, "reasoning": effort}


def _frozen_seat(seat: TeamTargetSeat, member: dict[str, Any]) -> TeamTargetSeat:
    """*seat* saying the model admitted for its frozen *member* and the effort it
    launched with, so a retry, which has only the seat, needs no level in a name."""
    if seat.binding is None:
        return seat
    named = member["model"].replace("{reasoning}", member.get("reasoning") or "")
    return replace(
        seat,
        model=admitted_model(named, seat.binding["model"])[0],
        reasoning=_launched_effort(member, seat.binding),
    )


def _check_override(
    seat: TeamTargetSeat, member: dict[str, Any], pick: SeatOverride
) -> None:
    """Check that the selected inputs reach the CLI on its admitted route."""
    if (
        pick.override.model is not None
        and runs_own_command(member)
        and not seat.command_bound_model
    ):
        raise JobSubmissionRefused("the command has no model input")
    effort = pick.override.reasoning
    if effort is not None and seat.reasoning != effort:
        raise JobSubmissionRefused(
            "the command cannot pass the selected reasoning effort"
        )


def _freeze_seats(
    targets: Sequence[TeamTarget],
    teams: Sequence[dict[str, Any]],
    lineup: LineupChoices | None = None,
) -> tuple[tuple[TeamTarget, ...], list[dict[str, Any]]]:
    """Admitted *targets* and their *teams*, each seat, its grant and its member naming
    one model and effort: the VM runs the team, and pages and retries read the seats."""
    frozen_targets, frozen_teams = [], []
    for target, team in zip(targets, teams, strict=True):
        written = {m["name"]: m for m in team["members"]}
        admitted = [
            replace(s, binding=_frozen_binding(written[s.seat_name], s.binding))
            for s in target.seats
        ]
        bindings = {s.seat_name: s.binding for s in admitted}
        members = [
            {**m, **_frozen_runtime(m, bindings[m["name"]])} for m in team["members"]
        ]
        ran = {m["name"]: m for m in members}
        seats = tuple(_frozen_seat(s, ran[s.seat_name]) for s in admitted)
        for seat in seats:
            pick = lineup.seats.get(seat.seat_name) if lineup else None
            if not isinstance(pick, SeatOverride):
                continue
            try:
                _check_override(seat, written[seat.seat_name], pick)
            except JobSubmissionRefused as exc:
                raise RunGroupRefused(f"seat {seat.seat_name!r}: {exc}") from exc
        frozen_targets.append(replace(target, seats=seats))
        frozen_teams.append({**team, "members": members})
    return tuple(frozen_targets), frozen_teams


def team_job_config(
    subject: Task | DraftRunSubject, continuation: TaskContinuation | None = None
) -> dict[str, Any]:
    """One team trial's Harbor config; its lineup rows say what each seat runs."""
    return {
        **task_job_config(
            subject,
            agents=[TEAM_HARNESS],
            continuation=plan_continuation(continuation, [TEAM_HARNESS]),
        ),
        CREDENTIAL_RUN_SECONDS_CONFIG_KEY: _declared_run_seconds(continuation),
    }


async def hold_seat_keys(
    session: AsyncSession,
    grants: Iterable[tuple[str, SeatGrant]],
    *,
    refusal: type[Exception] = JobSubmissionRefused,
) -> None:
    """Hold each own-key seat's admission lock to commit, refusing a key revoked since
    it was checked, so a revoke never misses the routes these jobs are about to get."""
    # Before the first write: a row naming the key makes revoke's row lock wait, while
    # revoke already holds this lock. Shared, so no launch or retry waits for another.
    named = {
        key: name
        for name, (key, binding) in grants
        if key is not None
        # Review finding (hold sign-in and native seats too) shown invalid: revoke
        # reads gateway routes, and those seats freeze none. A native login is checked
        # at launch by design, as in `submit_task_job`.
        and binding
        and binding.get("route") == "byok"
    }
    for credential_id in sorted(named):
        await lock_credential_admission_scope(
            session, credential_id=credential_id, shared=True
        )
        key = await session.get(UserCredential, credential_id)
        if key is not None:
            await session.refresh(key)
        if key is None or credential_health(key) not in RUNNABLE_HEALTH:
            raise refusal(
                f"seat {named[credential_id]!r}: its credential became unusable "
                "before enqueue"
            )


async def hold_retry_seat_keys(
    session: AsyncSession, source_id: UUID, *, refusal: type[Exception]
) -> None:
    """`hold_seat_keys` for the seats a retry of *source_id* copies."""
    grants = await _job_seat_grants(session, source_id)
    await hold_seat_keys(session, grants.items(), refusal=refusal)


async def add_team_rows(
    session: AsyncSession,
    lineups: Sequence[JobTeamLineup],
    seats: Sequence[JobTeamSeat],
    grants: Mapping[tuple[UUID, str], SeatGrant],
    gateway: SeatGateway,
    *,
    refusal: type[Exception] = JobSubmissionRefused,
) -> None:
    """Write lineups, then seats, then keys: each table refers to the one before."""
    session.add_all(lineups)
    await session.flush()
    session.add_all(seats)
    await session.flush()
    credentials = [
        JobSeatCredential(
            job_id=job_id, seat_name=name, credential_id=key, binding=binding
        )
        for (job_id, name), (key, binding) in grants.items()
    ]
    session.add_all(credentials)
    await freeze_seat_gateways(session, credentials, gateway, refusal=refusal)
    await session.flush()


async def freeze_seat_gateways(
    session: AsyncSession,
    credentials: Sequence[JobSeatCredential],
    gateway: SeatGateway,
    *,
    refusal: type[Exception] = JobSubmissionRefused,
) -> None:
    """Add role-scoped routes for the supplied seat bindings."""
    for seat in credentials:
        try:
            route = await gateway.freeze(session, seat)
        except (JobSubmissionRefused, ValueError) as exc:
            raise refusal(f"seat {seat.seat_name!r}: {exc}") from exc
        if route is not None:
            session.add(route)


def launcher_seat_grants(job: JobSubmission) -> list[JobSeatCredential]:
    """Read launcher gateway grants without inserting hosted team seat rows."""
    launch = job.harbor_job_config.get(START_SH_KEY) or {}
    return [
        JobSeatCredential(
            job_id=job.job_id,
            seat_name=name,
            credential_id=UUID(grant["credential_id"]),
            binding=grant["binding"],
        )
        for name, grant in launch.get("gateway_seats", {}).items()
    ]


async def freeze_launcher_seats(
    session: AsyncSession,
    job: JobSubmission,
    *,
    lifecycle: GatewayRouteLifecycle | None,
    catalogs: ModelCatalogService | None,
    admission: ModelAdmission | None,
    own_keys: bool,
    retry: bool = False,
) -> None:
    """Hold the selected keys through the insert of a new launch or retry."""
    grants = launcher_seat_grants(job)
    if retry:
        assert job.submitted_by is not None
        await require_seat_keys(
            session,
            {
                seat.seat_name: seat.credential_id
                for seat in grants
                if seat.credential_id is not None
            },
            user_id=job.submitted_by,
            refusal=JobSubmissionRefused,
        )
    await hold_seat_keys(
        session,
        ((seat.seat_name, (seat.credential_id, seat.binding)) for seat in grants),
    )
    await freeze_seat_gateways(
        session, grants, SeatGateway(lifecycle, catalogs, admission, own_keys)
    )


async def _write_team_jobs(
    session: AsyncSession,
    slots: Sequence[
        tuple[JobSubmission, Task | DraftRunSubject, TeamTarget, dict[str, Any]]
    ],
    gateway: SeatGateway,
) -> None:
    """Write each job with the lineup, seats and seat keys it runs."""
    grants = {
        (job.job_id, name): grant
        for job, _, target, _ in slots
        for name, grant in _seat_grants(target).items()
    }
    await hold_seat_keys(session, ((name, key) for (_, name), key in grants.items()))
    session.add_all([job for job, *_ in slots])
    await session.flush()
    await add_team_rows(
        session,
        [
            JobTeamLineup(
                job_id=job.job_id,
                lineup_digest=target.lineup_digest,
                source_task_digest=ran.digest,
                effective_team=team,
                n_seats=len(target.seats),
            )
            for job, ran, target, team in slots
        ],
        [
            JobTeamSeat(
                job_id=job.job_id, **{name: getattr(seat, name) for name in JOB_SEAT}
            )
            for job, _, target, _ in slots
            for seat in target.seats
        ],
        grants,
        gateway,
    )


def _seat_grants(target: TeamTarget) -> dict[str, SeatGrant]:
    """Seat name -> its saved key, if any, and binding, for every model seat."""
    return {
        seat.seat_name: (seat.credential_id, seat.binding)
        for seat in target.seats
        if seat.binding is not None
    }


async def add_team_jobs(
    session: AsyncSession,
    prepared: PreparedRunGroup,
    plan: TeamPlan,
    *,
    gateway: SeatGateway,
    n_attempts: int,
    build: Callable[[SelectedTask, TeamTarget], JobSubmission],
) -> list[JobSubmission]:
    """One job per task, target and sample, in the order `finalize_run_group` reads."""
    slots = [
        (build(selected, target), selected.ran, target, team)
        for selected in prepared.tasks
        for target, team in zip(
            plan.targets, plan.teams[selected.task.task_id], strict=True
        )
        for _ in range(n_attempts)
    ]
    await _write_team_jobs(session, slots, gateway)
    return [job for job, *_ in slots]


@dataclass(frozen=True, slots=True)
class TeamJudge:
    """One launch's judge: its environment and the saved key it runs on."""

    env: dict[str, str] | None
    keys: Mapping[CredentialRole, Any]


async def _team_judge(
    context: TeamLaunch,
    launch: RunGroupLaunchRequest | JobSubmitRequest,
    tasks: Sequence[Task | DraftRunSubject],
) -> TeamJudge:
    """The judge every one of *tasks* may run with, refused on the platform gateway."""
    user_id = context.principal.user_id
    env = launch_judge_env(
        launch.env.as_mapping(),
        judge_credential_id=launch.judge_credential_id,
        gateway_on=context.services.settings.cheaperinference_byok_enabled,
    )
    judge = (env or {}).get("REWARDKIT_JUDGE")
    if _judge_rides_platform_gateway(judge):
        raise JobSubmissionRefused(
            "this judge needs a platform gateway route, which a team run has not got"
        )
    keys = await context.admission.select(
        context.session,
        user_id=user_id,
        agents=[],
        judge_credential_id=launch.judge_credential_id,
        task_default_judge=names_no_judge_selector(env),
    )
    for task in tasks:
        require_judge_key(task, user_id, judge, keys.get(CredentialRole.JUDGE))
    await require_team_judge(
        context.session, context.catalogs, env, keys.get(CredentialRole.JUDGE)
    )
    return TeamJudge(env, keys)


def _team_job(
    context: TeamLaunch,
    task: Task | DraftRunSubject,
    target: TeamTarget,
    sandbox: ChildSandbox,
    continuation: TaskContinuation | None,
    judge: TeamJudge,
    organization_id: UUID | None = None,
) -> JobSubmission:
    """One lineup's pending job, priced at one trial per model-backed seat. Its task,
    machine and grading are an ordinary run's (ADR-0095)."""
    settings = context.settings
    environment, kwargs = sandbox.environment, sandbox.environment_kwargs
    config = team_job_config(task, continuation)
    if (source := source_build_environment(environment, kwargs)) is not None:
        config["environment"] = source
    return JobSubmission(
        job_id=uuid4(),
        kind=HARBOR_RUN_KIND,
        submitted_by=context.principal.user_id,
        organization_id=organization_id,
        task_id=task.task_id,
        status=RunStatus.PENDING,
        environment=environment,
        **sandbox_columns(kwargs),
        harbor_job_config=config,
        estimated_usd=estimate_task_job_usd(
            agents=[seat.cli for seat in target.seats if not seat.is_scripted],
            models=None,
            n_attempts=1,
            tokens_per_trial=settings.job_estimated_tokens_per_trial,
            usd_per_million_tokens=settings.job_blended_usd_per_million_tokens,
        ),
        # Read again once stored; left unset, that read is a lazy load, which fails.
        gateway_route=None,
        judge_estimated_usd=0.0,
        max_attempts=3,
        env=build_job_env(judge.env),
        credentials=[
            JobCredential(role=role, credential_id=key.credential_id)
            for role, key in judge.keys.items()
        ],
        **submission_hold(
            environment,
            image_publish_workflow_id=sandbox.image_publish_workflow_id,
            preflight_pending=sandbox.preflight_pending,
        ),
    )


async def submit_team_jobs(
    context: TeamLaunch,
    launch: RunGroupLaunchRequest,
    prepared: PreparedRunGroup,
    sandboxes: Sequence[ChildSandbox],
    continuations: Mapping[str | None, TaskContinuation],
    organization_id: UUID | None,
    credential_preflight: CredentialPreflight,
) -> tuple[list[JobSubmission], tuple[TeamTarget, ...]]:
    """Check one launch's lineups, judge and keys, then write a job per slot."""
    plan = await plan_group(
        context.services.storage, prepared, launch, context.versions
    )
    # The judge first: an unnamed seat's pick leaves its key out, so must know it holds.
    judge = await _team_judge(context, launch, [s.ran for s in prepared.tasks])
    admitted = await context.admit(launch, plan.targets)
    # The router checked the named keys; this covers the picks, before any row.
    await credential_preflight(
        [seat.credential_id for target in admitted for seat in target.seats]
    )
    frozen = {
        task: _freeze_seats(admitted, teams, launch.team_lineup)
        for task, teams in plan.teams.items()
    }
    plan = replace(
        plan,
        # Every task has the same targets, or `plan_group` refused the launch.
        targets=next(iter(frozen.values()))[0],
        teams={task: teams for task, (_, teams) in frozen.items()},
    )
    sandbox_by_task = {
        selected.task.task_id: sandbox
        for selected, sandbox in zip(prepared.tasks, sandboxes, strict=True)
    }
    jobs = await add_team_jobs(
        context.session,
        prepared,
        plan,
        gateway=context.seat_gateway,
        n_attempts=launch.n_attempts,
        build=lambda selected, target: _team_job(
            context,
            selected.ran,
            target,
            sandbox_by_task[selected.task.task_id],
            continuations[selected.ran.archive_digest],
            judge,
            organization_id,
        ),
    )
    return jobs, plan.targets


def _lineup_identity(
    digest: str,
    seats: Iterable[TeamTargetSeat | JobTeamSeat],
    grants: Mapping[str, SeatGrant],
    picked: Mapping[str, str],
) -> tuple[Any, ...]:
    """What makes two launches one lineup. A release counts only where this launch
    *picked* one: an unpicked default stays the one the active job froze."""
    rows = {
        seat.seat_name: {
            name: getattr(seat, name)
            for name in JOB_SEAT
            if name != "harness_version" or seat.cli in picked
        }
        for seat in seats
    }
    keys = {
        name: (key, binding)
        if binding is None or binding["harness"] in picked
        else (key, {**binding, "version": None})
        for name, (key, binding) in grants.items()
    }
    return digest, rows, keys


async def _active_lineup(
    session: AsyncSession, job_id: UUID, picked: Mapping[str, str]
) -> tuple[Any, ...] | None:
    """The lineup a stored job runs, or none for a single-agent job."""
    if (lineup := await session.get(JobTeamLineup, job_id)) is None:
        return None
    return _lineup_identity(
        lineup.lineup_digest,
        await _job_seats(session, job_id),
        await _job_seat_grants(session, job_id),
        picked,
    )


async def submit_team_job(
    context: TeamLaunch,
    launch: JobSubmitRequest,
    task: Task,
    sandbox: ChildSandbox,
    continuation: TaskContinuation | None,
    credential_preflight: CredentialPreflight,
) -> JobSubmission:
    """Check one task's single lineup, its keys and its judge, then write its job, or
    answer with the active one when it runs the same launch."""
    session, user_id = context.session, context.principal.user_id
    targets, [team] = await _read_lineups(
        context.services.storage,
        f"{task.org}/{task.name}",
        task.archive_digest,
        launch,
        context.versions,
    )
    judge = await _team_judge(context, launch, [task])
    admitted = await context.admit(launch, targets)
    [target], [team] = _freeze_seats(admitted, [team], launch.team_lineup)
    job = _team_job(context, task, target, sandbox, continuation, judge)
    grants = _seat_grants(target)
    bindings = {role: key.credential_id for role, key in judge.keys.items()}
    await credential_preflight(
        [*(key for key, _ in grants.values()), *bindings.values()],
        run_seconds=_declared_run_seconds(continuation),
    )
    # Review finding (look for the active job before checking its keys) shown invalid:
    # `submit_task_job` keeps this order too, so a dead key refuses both replays alike.
    # Then the lock, the replay, and only for a new job the ceiling and the balance.
    await _lock_submission_scope(session, submitted_by=user_id, task_id=task.task_id)
    active = await active_task_job(session, submitted_by=user_id, task_id=task.task_id)
    if active is not None:
        picked = launch.harness_versions
        incompatible = _incompatible_active_fields(
            active,
            config=job.harbor_job_config,
            environment=sandbox.environment,
            estimated_usd=job.estimated_usd or 0.0,
            max_attempts=job.max_attempts,
            litellm_key=None,
            bindings=bindings,
            env_rows=job.env,
            model_route=None,
            environment_kwargs=sandbox.environment_kwargs,
            active_team_lineup=await _active_lineup(session, active.job_id, picked),
            team_lineup=_lineup_identity(
                target.lineup_digest, target.seats, grants, picked
            ),
        )
        if incompatible:
            raise JobSubmissionRefused(
                "active job has incompatible intent: " + ", ".join(incompatible)
            )
        return active
    await enforce_ceiling(
        context.services.meter,
        user_id=user_id,
        estimated_usd=job.estimated_usd or 0.0,
    )
    job.organization_id = await admit_launch(session, user_id=user_id)
    await _write_team_jobs(session, [(job, task, target, team)], context.seat_gateway)
    return job


def _keeps_cli(stored: Mapping[str, Any], cli: str) -> bool:
    """Whether *cli* is what an agent's *stored* entry starts: its own CLI, or the
    harness that its program and model mean."""
    own = seat_harnesses(stored["cli"], stored.get("model"))[:1]
    return cli == stored["cli"] or cli in own


def _command_model_prefix(member: Mapping[str, Any]) -> str:
    """Read the model namespace already written before a command's placeholder."""
    named = re.search(r"([^\s\"'=]+/)\{model\}", member.get("command") or "")
    return named[1] if named else ""


def _launcher_member(
    stored: Mapping[str, Any],
    picked: Mapping[str, Any],
    binding: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """An agent's *stored* roster entry as *picked*. On its own CLI it keeps its command
    and an effort left unpicked; on another it is named by the program that starts, or
    by its harness when others run that program too."""
    cli = picked["cli"]
    if not _keeps_cli(stored, cli):
        row = PINNED_HARNESS_PROVIDER_SUPPORT.get(cli)
        program = row.programs[0] if row and row.programs else cli
        alone = seat_harnesses(program) == (cli,)
        member = {**picked, "cli": program if alone else cli}
        return member | _frozen_runtime(member, binding)
    model, effort = stored.get("model") or "", stored.get("reasoning")
    member = {**stored, "model": picked.get("model") or model}
    member["reasoning"] = picked.get("reasoning")
    member |= _frozen_runtime(member, binding)
    if effort and model.endswith(f"-{effort}") and not command_inputs(member)[1]:
        # Its command has no other place for a level than the model's name.
        level = f"-{member['reasoning'] or ''}"
        if level != "-" and not member["model"].endswith(level):
            member["model"] = member["model"].removesuffix(f"-{effort}") + level
    else:
        member["reasoning"] = member["reasoning"] or effort
    # A command that names the provider before the model would name it twice.
    member["model"] = member["model"].removeprefix(_command_model_prefix(stored))
    return member


async def _login_binding(
    context: TeamLaunch,
    launch: JobSubmitRequest,
    target: TeamTarget,
    seat: TeamTargetSeat,
    stored: dict[str, Any],
    picked: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return the saved login binding and any options admitted against its catalog.
    Retry a missing effort with the one the command keeps."""
    try:
        [admitted] = await context.admit(launch, [replace(target, seats=(seat,))])
    except RunGroupRefused as refused:
        unnamed = isinstance(refused.__cause__, EffortUnnamed)
        if not unnamed or not _keeps_cli(stored, seat.cli):
            raise
        # Review findings (a KeyError or a 500 below) shown invalid: only a lineup's own
        # entry raises `EffortUnnamed`, so the seat has one, and a key revoked since the
        # first read is a 409, as the router answers `CredentialUnusable`.
        choice = (launch.team_lineup or LineupChoices()).seats[seat.seat_name]
        assert isinstance(choice, SeatTarget)
        own = await context._own_key(seat, launch)
        effort = used_reasoning(_launcher_member(stored, picked, None))
        takes_one = not stored.get("command") or command_inputs(stored)[1]
        allow_default_effort = effort is None and not (
            takes_one or used_reasoning(stored)
        )
        lists: dict[tuple[Any, ...], ModelCatalog] = {}
        try:
            binding = await _seat_binding(
                context.session,
                context.catalogs,
                seat,
                own[CredentialRole.AGENT],
                versions=launch.harness_versions,
                frozen=context.versions,
                selection=choice,
                lists=lists,
                allow_default_effort=allow_default_effort,
            )
        except JobSubmissionRefused as exc:
            if allow_default_effort:
                raise RunGroupRefused(f"seat {seat.seat_name!r}: {exc}") from exc
        else:
            # Its CLI may have levels where the model lists none: none is asked of it.
            if allow_default_effort or not any(
                model.efforts
                for catalog in lists.values()
                for model in catalog.models
                if seat.model in (model.provider_model_id, model.harbor_model_name)
            ):
                return binding, None
        if effort is None:
            raise
        options = choice.options | {EFFORT_OPTION: effort}
        choice = choice.model_copy(update={"options": options})
        seat = replace(seat, reasoning=effort, options=options)
        lineup = LineupChoices(seats={seat.seat_name: choice})
        [admitted] = await context.admit(
            launch.model_copy(update={"team_lineup": lineup}),
            [replace(target, seats=(seat,))],
        )
    return admitted.seats[0].binding, admitted.seats[0].options


async def _freeze_launcher_inputs(
    context: TeamLaunch,
    task: Task,
    members: dict[str, MemberValues],
    kinds: dict[str, dict[str, LaunchOptionKind]],
) -> FrozenLauncherInputs | None:
    """Check the submitted fields against this version's registered native files."""
    await context.session.refresh(task, attribute_names=["launcher_input_declaration"])
    raw = task.launcher_input_declaration
    storage = context.services.storage
    digest = task.archive_digest or ""
    try:
        declaration = (
            LauncherInputDeclaration.model_validate(raw) if raw is not None else None
        )
        sources = (
            tuple(source for source in declaration.inputs if source.path != "task.toml")
            if declaration
            else ()
        )
        if not sources or declaration is None:
            if kinds:
                raise RunGroupRefused("launch options require a declared native roster")
            return None
        frozen = FrozenLauncherInputs(
            task_id=task.task_id,
            declaration=declaration.model_copy(update={"inputs": sources}),
            members=members,
            option_kinds=kinds,
        )
        if declaration.task_id != task.task_id or declaration.archive_digest != digest:
            raise RunGroupRefused("launcher inputs belong to another package version")
        with task_storage_reachable(storage):
            async with open_launcher_bundle(storage, digest, frozen) as opened:
                await asyncio.to_thread(
                    render_launcher_inputs,
                    opened.root,
                    frozen.declaration,
                    task_id=task.task_id,
                    archive_digest=digest,
                    members=members,
                    registry_options=frozen.registry_options(),
                )
    except (ValueError, FileNotFoundError) as exc:
        raise RunGroupRefused(
            f"cannot apply selected launcher fields for {task.org}/{task.name}"
        ) from exc
    return frozen


async def start_sh_picks(
    context: TeamLaunch, launch: JobSubmitRequest, task: Task
) -> dict[str, Any]:
    """The `start_sh` a job keeps when its launch picked agents: what each changes in
    the package's roster, and the names of its login. The rest stay the launcher's."""
    assert launch.start_sh is not None
    source = context.services.storage, f"{task.org}/{task.name}", task.archive_digest
    authored = launch.model_copy(update={"team_lineup": LineupChoices()})
    _, [stored] = await _read_lineups(*source, authored, context.versions)
    [target], [team] = await _read_lineups(*source, launch, context.versions)
    chosen = launch.start_sh.model_dump(exclude={"selected_fields"})
    members, grants = {}, {}
    native: dict[str, MemberValues] = {}
    kinds: dict[str, dict[str, LaunchOptionKind]] = {}
    choices = launch.team_lineup.seats if launch.team_lineup else {}
    gateway_seats: list[str] | None = None
    for seat, old, new in zip(
        target.seats, stored["members"], team["members"], strict=True
    ):
        label = f"seat {seat.seat_name!r}"
        # An agent with no login picked runs on the launcher's own: none is chosen here.
        binding, admitted = (
            await _login_binding(context, launch, target, seat, old, new)
            if seat.credential_id
            else (None, None)
        )
        if (
            seat.is_override
            and seat.model
            and not harness_admits_model(seat.cli, seat.model)
        ):
            raise RunGroupRefused(
                f"{label}: model does not match the harness's native catalog"
            )
        if seat.is_override:
            changed = _launcher_member(old, new, binding)
            fields = launch.start_sh.selected_fields.get(seat.seat_name)
            if fields:
                values = {
                    "cli": changed["cli"],
                    "model": seat.model,
                    "reasoning": seat.options.get(EFFORT_OPTION),
                }
                if binding and binding["route"] == "byok":
                    values["model"] = binding["model"]
                options = {
                    key: seat.options[key] for key in fields if key not in values
                }
                if options:
                    if admitted is None:
                        admitted = launch_option_kwargs(
                            context.catalogs.provider_for_harness(seat.cli),
                            agent=seat.cli,
                            agent_options=options,
                        )
                    if options.keys() - admitted.keys():
                        raise RunGroupRefused(f"{label}: unavailable launch option")
                    values.update({key: admitted[key] for key in options})
                    kinds.setdefault(seat.cli, {}).update(
                        (option.name, option.kind)
                        for option in user_facing_launch_options(seat.cli)
                        if option.name in options
                    )
                native[seat.seat_name] = MemberValues(
                    {key: values[key] for key in fields}, seat.cli
                )
            members[seat.seat_name] = {
                name: changed.get(name)
                for name in old.keys() | changed.keys()
                if changed.get(name) != old.get(name)
            }
        if binding is not None and seat.credential_id is not None:
            if binding["route"] == "byok":
                if gateway_seats is None:
                    gateway_seats = []
                    if (
                        context.services.gateway_route_lifecycle is not None
                        and launcher_gateway_origin(context.services.settings)
                    ):
                        with task_storage_reachable(context.services.storage):
                            files = await read_bundle_files(
                                context.services.storage,
                                task.archive_digest or "",
                                ("task.toml", *ENV_EXAMPLES),
                            )
                        gateway_seats = declared_gateway_seats(files)
                if seat.seat_name not in gateway_seats:
                    raise RunGroupRefused(
                        f"{label}: the launcher has no usable gateway input"
                    )
                served = binding["model"]
                if _keeps_cli(old, seat.cli) and old.get("command"):
                    prefix = _command_model_prefix(old)
                    if (prefix and not served.startswith(prefix)) or (
                        not command_inputs(old)[0] and served != old.get("model")
                    ):
                        raise RunGroupRefused(
                            f"{label}: its command cannot pass the gateway model"
                        )
                    served = served.removeprefix(prefix)
                    pick = choices.get(seat.seat_name)
                    effort = (
                        pick.options.get(EFFORT_OPTION)
                        if isinstance(pick, SeatTarget)
                        else None
                    )
                    passed = used_reasoning(
                        {**old, **members.get(seat.seat_name, {}), "model": served}
                    )
                    if effort is not None and effort != passed:
                        raise RunGroupRefused(
                            f"{label}: the command cannot pass the selected reasoning"
                            " effort"
                        )
                    if binding["effort"] is not None and binding["effort"] != passed:
                        binding = {**binding, "effort": None}
                if served != old.get("model") or "model" in members.get(
                    seat.seat_name, {}
                ):
                    members.setdefault(seat.seat_name, {})["model"] = served
                grants[seat.seat_name] = {
                    "credential_id": str(seat.credential_id),
                    "binding": binding,
                }
                continue
            # Review finding (a login with no route is a 500) shown invalid: the binding
            # comes from `team_cli_route`, and its refusal is a 409 by agent.
            chosen["env"] |= agent_login_env(
                seat.seat_name,
                binding["harness"],
                seat.credential_id,
                CredentialProvider(binding["provider"]),
                CredentialKind(binding["kind"]),
            )
    if grants:
        chosen["gateway_seats"] = grants
        gateway_names = launcher_gateway_env_names(chosen)
        chosen["env"] = {
            name: value
            for name, value in chosen["env"].items()
            if name not in gateway_names
        }
    if native:
        frozen = await _freeze_launcher_inputs(context, task, native, kinds)
        if frozen is not None:
            chosen["launcher_inputs"] = frozen.model_dump(mode="json")
    return chosen | ({"members": members} if members else {})


async def resolve_start_sh_launch(
    context: TeamLaunch,
    launch: JobSubmitRequest,
    task: Task,
    sandbox: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve an admitted package launch's picks and final grading placement."""
    assert launch.start_sh is not None
    chosen = (
        await start_sh_picks(context, launch, task)
        if launch.team_lineup is not None
        else launch.start_sh.model_dump()
    )
    return await start_sh_grading(
        context.session,
        context.services.storage,
        task,
        chosen,
        sandbox,
        judge=launch.env.as_mapping(),
        judge_credential_id=launch.judge_credential_id,
        user_id=context.principal.user_id,
    )


async def _job_seats(session: AsyncSession, job_id: UUID) -> list[JobTeamSeat]:
    """The seats a stored job runs."""
    return list(
        await session.scalars(
            sa.select(JobTeamSeat).where(JobTeamSeat.job_id == job_id)
        )
    )


async def _job_seat_grants(session: AsyncSession, job_id: UUID) -> dict[str, SeatGrant]:
    """Seat name -> the saved key, if any, and binding a stored job runs it on, in seat
    order."""
    rows = await session.scalars(
        sa.select(JobSeatCredential)
        .where(JobSeatCredential.job_id == job_id)
        .order_by(JobSeatCredential.seat_name)
    )
    return {row.seat_name: (row.credential_id, row.binding) for row in rows}


async def require_seat_keys(
    session: AsyncSession,
    keys: Mapping[str, UUID],
    *,
    user_id: str,
    refusal: type[Exception],
) -> None:
    """Refuse a retry, as the caller's own error, by the first seat whose original key
    its owner can no longer run; the seat never runs without it."""
    for name, credential_id in keys.items():
        try:
            await reresolve_for_retry(
                session,
                user_id=user_id,
                bindings=[(CredentialRole.AGENT, credential_id)],
            )
        except (CredentialNotFound, CredentialForbidden) as exc:
            raise refusal(
                f"seat {name!r}: the original credential is unavailable to "
                "the run owner; explicitly select an owned credential for a new run"
            ) from exc
        except CredentialUnusable as exc:
            raise refusal(f"seat {name!r}: {exc}") from exc


async def require_seat_bindings(
    session: AsyncSession,
    source_id: UUID,
    keys: Mapping[str, UUID],
    *,
    user_id: str,
    catalogs: ModelCatalogService | None,
    refusal: type[Exception],
) -> None:
    """Refuse a retry by the first seat whose runnable key, or self-hosted model of
    *user_id*'s, no longer gives exactly the binding *source_id* froze."""
    grants = await _job_seat_grants(session, source_id)
    for seat in await _job_seats(session, source_id):
        name = seat.seat_name
        key_id, frozen = grants.get(name, (None, None))
        try:
            paid_by_key = frozen is not None and frozen["kind"] is not None
            if key_id != keys.get(name) or (key_id is None and paid_by_key):
                raise JobSubmissionRefused("its original credential is gone")
            if key_id is None and frozen is not None:
                # The platform paid, so no key's list is read again, as on an ordinary
                # retry; a seat with no stored grant never gets here.
                changed = await self_hosted_seat_refusal(
                    session, frozen, user_id=user_id, hold_sampling=True
                )
                if changed is not None:
                    raise JobSubmissionRefused(changed)
                continue
            key = await session.get(UserCredential, key_id) if key_id else None
            versions = {frozen["harness"]: frozen["version"]} if frozen else {}
            binding = await _seat_binding(
                session, catalogs, seat, key, versions={}, frozen=versions
            )
        except JobSubmissionRefused as exc:
            raise refusal(f"seat {name!r}: {exc}") from exc
        # Review finding (a seat stored with no binding can never be retried) shown
        # invalid: no lane ran a team before the column, so no such row exists.
        if binding != frozen:
            raise refusal(
                f"seat {name!r}: its credential no longer gives the model and route "
                "this run froze; launch a new run"
            )


async def require_retry_seats(
    session: AsyncSession,
    source_id: UUID,
    *,
    user_id: str,
    may_spend_owner_keys: bool,
    catalogs: ModelCatalogService | None,
) -> None:
    """Refuse an ungrouped team job's retry unless every seat still runs as launched.
    A deleted key is only revoked, so its row still names the seat it refuses."""
    grants = await _job_seat_grants(session, source_id)
    keys = {name: key for name, (key, _) in grants.items() if key is not None}
    # Team seats have no shared agent route. Check owner spend for each seat.
    if not may_spend_owner_keys and any(
        seat.gateway
        and seat.seat_name not in keys
        and spends_owner_keys(False, seat.model or "", None)
        for seat in await _job_seats(session, source_id)
    ):
        raise JobSubmissionRefused(OWNER_KEYS_SPEND_REFUSAL)
    await require_seat_keys(
        session, keys, user_id=user_id, refusal=JobSubmissionRefused
    )
    await require_seat_bindings(
        session,
        source_id,
        keys,
        user_id=user_id,
        catalogs=catalogs,
        refusal=JobSubmissionRefused,
    )


async def clone_team(
    session: AsyncSession,
    source_id: UUID,
    job_id: UUID,
    *,
    refusal: type[Exception],
    lifecycle: GatewayRouteLifecycle | None,
    catalogs: ModelCatalogService | None,
    admission: ModelAdmission | None,
) -> None:
    """Give a replacement its source's exact lineup, seats, seat keys and bindings."""
    lineup = await session.get(JobTeamLineup, source_id)
    if lineup is None:
        raise refusal("retry source has no frozen team lineup")
    await add_team_rows(
        session,
        [
            JobTeamLineup(
                job_id=job_id,
                lineup_digest=lineup.lineup_digest,
                source_task_digest=lineup.source_task_digest,
                effective_team=deepcopy(lineup.effective_team),
                n_seats=lineup.n_seats,
            )
        ],
        [
            JobTeamSeat(
                job_id=job_id,
                **{name: deepcopy(getattr(seat, name)) for name in JOB_SEAT},
            )
            for seat in await _job_seats(session, source_id)
        ],
        {
            (job_id, name): grant
            for name, grant in (await _job_seat_grants(session, source_id)).items()
        },
        SeatGateway(
            lifecycle, catalogs, admission, own_keys=_own_key_routing(lifecycle)
        ),
        refusal=refusal,
    )
