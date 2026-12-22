"""Turn team lineups into frozen targets and their jobs: one per run-group slot, or
a single job of one task, and copy a job's lineup onto its retry."""

from __future__ import annotations

import asyncio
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
)
from ge_api.schemas import (
    RUN_GROUP_TARGET_LIMIT,
    JobSubmitRequest,
    RunGroupLaunchRequest,
)
from ge_api.services.continuation import plan_continuation
from ge_api.services.credentials import (
    CREDENTIAL_RUN_SECONDS_CONFIG_KEY,
    CredentialForbidden,
    CredentialNotFound,
    CredentialPreflight,
    CredentialUnusable,
    assert_usable_for_run,
    credential_requirements_for_agents,
    reresolve_for_retry,
)
from ge_api.services.endpoints import owned_alias_facts
from ge_api.services.job_env import build_job_env
from ge_api.services.jobs import (
    DraftRunSubject,
    JobSubmissionRefused,
    ModelAdmission,
    _declared_run_seconds,
    _incompatible_active_fields,
    _judge_rides_platform_gateway,
    _litellm_byok_intent,
    _lock_submission_scope,
    _platform_gateway_intent,
    _refuse_a_gateway_tier_without_effort,
    _refuse_a_tiered_model_without_effort,
    active_task_job,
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
from ge_api.services.model_catalogs import credential_ref
from ge_api.services.owner_key_spend import (
    OWNER_KEYS_SPEND_REFUSAL,
    may_spend_owner_keys,
    spends_owner_keys,
)
from ge_api.services.run_groups import PreparedRunGroup, RunGroupRefused, SelectedTask
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.task_storage import task_storage_reachable
from ge_api.settings import ApiSettings
from ge_cli_core.models.model_shapes import is_self_hosted_alias
from ge_cli_core.team import (
    TEAM_HARNESS,
    Experiment,
    LineupPlan,
    SeatCredential,
    SeatTarget,
    command_inputs,
    workflow,
)
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.bundle import LegacyTarballBundle, read_bundle_files
from ge_core.harbor.continuation import TaskContinuation
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor.team_contract import authored_workflow
from ge_core.models.credential import CredentialRole
from ge_core.ports.identity import Principal
from ge_core.ports.meter import enforce_ceiling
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

    @property
    def key(self) -> tuple[Any, ...]:
        """What admission checks: a seat that differs only by lineup is checked once."""
        return self.seat_name, self.cli, self.model, self.credential_id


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
    """Each target's digest without whose key a seat uses or whether it compacts; only
    a catalog or key choice, which makes one lineup, puts either in the digest."""
    if plan.bindings:
        seats: dict[str, SeatCredential | SeatTarget] = {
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
            reasoning=member.get("reasoning"),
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
        fields = {".".join(map(str, error["loc"])) for error in exc.errors()}
        raise RunGroupRefused(
            f"task {name}: a hosted team cannot use {', '.join(sorted(fields))}"
        ) from exc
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

    async def _own_key(self, seat: TeamTargetSeat) -> dict[CredentialRole, Any]:
        """The seat's named key, owned and live and, when Harbor knows the CLI and no
        gateway sits between, of the provider and kind it takes."""
        user_id = self.principal.user_id
        if seat.credential_id is None:
            return {}
        if seat.gateway or credential_requirements_for_agents([seat.cli]) == [None]:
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

    async def _gateway_model(self, seat: TeamTargetSeat, *, own_key: bool) -> str:
        """The model a gateway seat routes to, on the caller's key or the platform's."""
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
        model = intent.plan.gateway_model
        if not may_spend_owner_keys(
            self.principal, self.services.settings
        ) and spends_owner_keys(own_key, intent.deployment_alias or model, None):
            raise JobSubmissionRefused(OWNER_KEYS_SPEND_REFUSAL)
        return model

    async def _catalog_options(
        self, seat: TeamTargetSeat, selected: dict[CredentialRole, Any]
    ) -> dict[str, Any]:
        """A catalog seat's options, once its model, route and level pass what a
        single-agent launch of that harness must."""
        row = self.catalogs.provider_for_harness(seat.cli)
        read: dict[str, Any] = {
            "session": self.session,
            "admission": self.admission,
        }
        if seat.gateway:
            key = selected.get(CredentialRole.AGENT)
            model = await self._gateway_model(seat, own_key=key is not None)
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
        )
        listed = served.get(row.id) if row is not None else None
        kwargs = launch_option_kwargs(
            row,
            agent=seat.cli,
            agent_options=seat.options,
            catalog_models=[
                model
                for model in (listed.models if listed is not None else ())
                if model.harbor_model_name in models
            ],
        )
        _refuse_a_tiered_model_without_effort(
            self.catalogs, served, [seat.cli], models, kwargs
        )
        return kwargs

    async def admit(
        self,
        launch: RunGroupLaunchRequest | JobSubmitRequest,
        targets: Sequence[TeamTarget],
    ) -> tuple[TeamTarget, ...]:
        """*targets* once each distinct seat passed, with its options as admitted."""
        choices = launch.team_lineup.seats if launch.team_lineup else {}
        admitted: dict[tuple[Any, ...], dict[str, Any]] = {}
        distinct = {seat.key: seat for target in targets for seat in target.seats}
        for key, seat in distinct.items():
            options = admitted[key] = {}
            choice = choices.get(seat.seat_name)
            try:
                selected = await self._own_key(seat)
                if isinstance(choice, SeatTarget):
                    options |= await self._catalog_options(seat, selected)
                    # `job_team_seats` has no column of its own for this choice.
                    if choice.compaction is not None:
                        options["compaction"] = choice.compaction
            except (JobSubmissionRefused, CredentialUnusable) as exc:
                raise RunGroupRefused(f"seat {seat.seat_name!r}: {exc}") from exc
        return tuple(
            replace(
                target,
                seats=tuple(replace(s, options=admitted[s.key]) for s in target.seats),
            )
            for target in targets
        )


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


async def add_team_rows(
    session: AsyncSession,
    lineups: Sequence[JobTeamLineup],
    seats: Sequence[JobTeamSeat],
    keys: Mapping[tuple[UUID, str], UUID],
) -> None:
    """Write lineups, then seats, then keys: each table refers to the one before."""
    session.add_all(lineups)
    await session.flush()
    session.add_all(seats)
    await session.flush()
    session.add_all(
        JobSeatCredential(job_id=job_id, seat_name=name, credential_id=key)
        for (job_id, name), key in keys.items()
    )
    await session.flush()


async def _write_team_jobs(
    session: AsyncSession,
    slots: Sequence[
        tuple[JobSubmission, Task | DraftRunSubject, TeamTarget, dict[str, Any]]
    ],
) -> None:
    """Write each job with the lineup, seats and seat keys it runs."""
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
        {
            (job.job_id, name): key
            for job, _, target, _ in slots
            for name, key in _seat_keys(target).items()
        },
    )


def _seat_keys(target: TeamTarget) -> dict[str, UUID]:
    """Seat name -> the saved key it runs on, for the seats that name one."""
    return {
        seat.seat_name: seat.credential_id
        for seat in target.seats
        if seat.credential_id is not None
    }


async def add_team_jobs(
    session: AsyncSession,
    prepared: PreparedRunGroup,
    plan: TeamPlan,
    *,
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
    await _write_team_jobs(session, slots)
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
    """One lineup's pending job, priced at one trial per model-backed seat."""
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
    harness_versions: Mapping[str, str],
    sandboxes: Sequence[ChildSandbox],
    continuations: Mapping[str | None, TaskContinuation],
    organization_id: UUID | None,
) -> tuple[list[JobSubmission], tuple[TeamTarget, ...]]:
    """Check one launch's lineups, keys and judge, then write a job per slot."""
    plan = await plan_group(
        context.services.storage, prepared, launch, harness_versions
    )
    plan = replace(plan, targets=await context.admit(launch, plan.targets))
    judge = await _team_judge(context, launch, [s.ran for s in prepared.tasks])
    sandbox_by_task = {
        selected.task.task_id: sandbox
        for selected, sandbox in zip(prepared.tasks, sandboxes, strict=True)
    }
    jobs = await add_team_jobs(
        context.session,
        prepared,
        plan,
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
    keys: Mapping[str, UUID],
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
    return digest, rows, dict(keys)


async def _active_lineup(
    session: AsyncSession, job_id: UUID, picked: Mapping[str, str]
) -> tuple[Any, ...] | None:
    """The lineup a stored job runs, or none for a single-agent job."""
    if (lineup := await session.get(JobTeamLineup, job_id)) is None:
        return None
    return _lineup_identity(
        lineup.lineup_digest,
        await _job_seats(session, job_id),
        await _job_seat_keys(session, job_id),
        picked,
    )


async def submit_team_job(
    context: TeamLaunch,
    launch: JobSubmitRequest,
    task: Task,
    harness_versions: Mapping[str, str],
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
        harness_versions,
    )
    [target] = await context.admit(launch, targets)
    judge = await _team_judge(context, launch, [task])
    job = _team_job(context, task, target, sandbox, continuation, judge)
    keys = _seat_keys(target)
    bindings = {role: key.credential_id for role, key in judge.keys.items()}
    await credential_preflight(
        [*keys.values(), *bindings.values()],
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
                target.lineup_digest, target.seats, keys, picked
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
    await _write_team_jobs(session, [(job, task, target, team)])
    return job


async def _job_seats(session: AsyncSession, job_id: UUID) -> list[JobTeamSeat]:
    """The seats a stored job runs."""
    return list(
        await session.scalars(
            sa.select(JobTeamSeat).where(JobTeamSeat.job_id == job_id)
        )
    )


async def _job_seat_keys(session: AsyncSession, job_id: UUID) -> dict[str, UUID]:
    """Seat name -> the saved key a stored job runs it on, in seat order."""
    rows = await session.scalars(
        sa.select(JobSeatCredential)
        .where(JobSeatCredential.job_id == job_id)
        .order_by(JobSeatCredential.seat_name)
    )
    return {row.seat_name: row.credential_id for row in rows}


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


async def retry_seat_keys(
    session: AsyncSession, source_id: UUID, *, user_id: str, may_spend_owner_keys: bool
) -> dict[str, UUID]:
    """The keys an ungrouped team job launched its seats with, all still runnable. A
    deleted key is only revoked, so its row still names the seat it refuses."""
    keys = await _job_seat_keys(session, source_id)
    # A team job has no route: a gateway seat with no key of its own is on the owner's.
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
    return keys


async def clone_team(
    session: AsyncSession,
    source_id: UUID,
    job_id: UUID,
    keys: Mapping[str, UUID],
    *,
    refusal: type[Exception],
) -> None:
    """Give a replacement its source's exact lineup and seats, on the given *keys*."""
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
        {(job_id, name): key for name, key in keys.items()},
    )
