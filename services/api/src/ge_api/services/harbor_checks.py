"""Harbor checks: one press queues one gate job that runs nop and oracle, then analyze,
check and lint on the same machine; its card is read back from that job's evidence."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import PluginLaunch
from ge_api.db.tables import (
    DraftQualityCheckRun,
    DraftRevision,
    DraftRevisionGateResult,
    HarborCheckRun,
    JobCredential,
    JobSubmission,
    PluginSettings,
    Task,
    UserCredential,
    UserPluginPick,
    ValidityGateRun,
)
from ge_api.services.analyze_judging import judge_label
from ge_api.services.credentials import (
    CredentialUnusable,
    assert_usable_for_run,
    read_credential,
    select_credentials_for_job,
)
from ge_api.services.gate import (
    GATE_KIND,
    NOP_AGENT,
    ORACLE_AGENT,
    GateEnqueueResult,
    GateRunRefused,
    RungResult,
    _gate_projection,
    _GateSubject,
    _locked_run_subject,
    _read_rungs,
    _record_passing_gate_history,
)
from ge_api.services.job_env import JobEnvRefused, build_job_env
from ge_api.services.jobs import (
    JobSubmissionRefused,
    LaunchOptionAdmission,
    _litellm_byok_intent,
    _own_key_routing,
    gateway_option_models,
    judge_selectors_for_jobs,
    launch_option_kwargs,
    sandbox_columns,
    source_build_environment,
)
from ge_api.services.model_catalogs import user_listed_catalog
from ge_api.services.plugin_runs import (
    PluginPick,
    _effort,
    _write_pick,
    check_pick_credential,
    launch_refusal,
    own_pick_refused,
    pick_credential_refusal,
    pick_of,
    picked_model,
    picks_through_gateway,
    refuse_keyless_own_picks,
)
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.bundle import task_reference
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor.launch_options import (
    LaunchOptionRefused,
    catalog_choices_for,
    spelled_scalar,
    user_facing_launch_options,
)
from ge_core.harbor.pin import HARBOR_PINNED_VERSION
from ge_core.harbor_checks import (
    CHECKS_CONFIG_KEY,
    REPORT_FILE,
    LineItem,
    RungScore,
    all_passed,
    checks_config,
    line_items,
)
from ge_core.models.credential import (
    CredentialKind,
    CredentialRole,
    provider_display_name,
)
from ge_core.models.job_env import with_default_judge_effort
from ge_core.models.model_providers import own_key_judge_row, provider_for_harness
from ge_core.models.task import GateRung
from ge_core.pinned_clis import plugin_harnesses_for
from ge_core.ports.gateway_route import GatewayRouteLifecycle
from ge_core.ports.identity import Principal
from ge_core.ports.meter import CostMeter, enforce_ceiling
from ge_core.ports.model_gateway import CatalogFreshness
from ge_core.ports.runner import RunStatus
from ge_core.scrubber import scrub as shape_scrub
from ge_core.task_judge import (
    JUDGE_SELECTOR,
    harness_judges,
    names_no_judge_selector,
    pick_judge_env,
)
from ge_core.task_tree import ManifestPath

HarborChecksState = Literal["none", "running", "failed_lines", "passed"]

_ACTIVE = (RunStatus.PENDING, RunStatus.RUNNING)


class HarborChecksRefused(GateRunRefused):
    """The press cannot queue a run; the message says why."""


class HarborChecksAlreadyPassed(HarborChecksRefused):
    """Every Harbor checks line already passed for this task or draft revision."""


class HarborChecksPickRefused(HarborChecksRefused):
    """A sweep-wide pick, gateway, or route refusal stops remaining tasks."""


class HarborChecksNotAllowed(HarborChecksRefused):
    """Presser run permission failed an unlocked admission write check."""


def checks_lane(services: Services) -> str:
    """The lane Harbor checks use: the default, or the first allowed when refused."""
    runner = services.settings.runner
    lane = str(runner.environment)
    if runner.lane_refusal(lane) is None or not runner.allowed_lanes:
        return lane
    return str(sorted(runner.allowed_lanes)[0])


#: The lane's admission, as a fresh run's: given the pick's gateway, it returns the
#: lane's kwargs and the hold (an image publish) the job waits on.
LaneAdmission = Callable[[str | None], Awaitable[tuple[dict[str, Any], dict[str, Any]]]]


#: A person's checker pick is a `user_plugin_picks` row under this plugin and role;
#: the switch and an admin's pick are the `plugin_settings` row of the same name.
PICK_PLUGIN, PICK_ROLE = "harbor-checks", "checker"
#: What a press with no saved pick hears: no platform default ever runs it.
NO_PICK = (
    "Pick the CLI, model and key Harbor checks runs on in Settings, Plugins; "
    "it runs on your own key only"
)
#: What another admin's press naming a judge hears: the job runs as the pick's owner.
OWNER_ONLY_OVERRIDES = (
    "only the pick's owner may name a judge or its settings; press without them "
    "to run on the saved pick"
)


def checker_clis() -> tuple[str, ...]:
    """The CLIs Harbor's analyze and check can drive that can also judge a task's
    grader: each pinned vendor CLI's agent with a judge row (principal, 2026-11-12)."""
    # Review finding shown invalid: a grok-build pick saved before this rule would still
    # press, but the shared database held only one Harbor checks pick, on claude-code
    # (2026-11-12), and every save now refuses grok-build.
    return tuple(cli for cli in plugin_harnesses_for(()) if harness_judges(cli))


async def own_checker_pick(session: AsyncSession, user_id: str) -> PluginPick:
    """*user_id*'s saved checker pick; an empty one when they never saved one."""
    return pick_of(await session.get(UserPluginPick, (user_id, PICK_PLUGIN, PICK_ROLE)))


async def checks_launch(
    session: AsyncSession,
) -> tuple[PluginLaunch, PluginSettings | None]:
    """Harbor checks' switch and settings row: a deployment that never saved one
    reads Everyone, as before the switch existed."""
    row = await session.get(PluginSettings, PICK_PLUGIN)
    return (PluginLaunch(row.launch) if row else PluginLaunch.EVERYONE), row


@dataclass(frozen=True, slots=True)
class PressPick:
    """The pick one person's press runs on, whose account it runs as (the pick's
    credential owner), and why they may not press, if they may not."""

    pick: PluginPick
    owner: str
    refusal: str | None


async def press_pick(session: AsyncSession, principal: Principal) -> PressPick:
    """On Everyone the presser's own pick; otherwise the one an admin saved, run as its
    credential's owner like a plugin's saved pick. Refusals use the plugins' words."""
    launch, row = await checks_launch(session)
    own = launch == PluginLaunch.EVERYONE
    pick = await own_checker_pick(session, principal.user_id) if own else pick_of(row)
    credential = (
        await session.get(UserCredential, pick.credential_id)
        if pick.credential_id is not None
        else None
    )
    refusal = launch_refusal(launch, {PICK_ROLE: pick}, principal)
    if refusal is None:
        refusal = await pick_credential_refusal(session, launch, credential)
    return PressPick(
        pick,
        credential.user_id if credential is not None else principal.user_id,
        refusal,
    )


def checker_of(pick: PluginPick) -> tuple[str, str, UUID] | None:
    """The CLI, model and key *pick* names, or None when one is missing and a press
    must refuse."""
    if pick.agent and pick.model and pick.credential_id:
        return pick.agent, pick.model, pick.credential_id
    return None


async def save_checker_pick(
    session: AsyncSession, principal: Principal, pick: PluginPick
) -> None:
    """Save *principal*'s own checker pick, which only Everyone takes, once it passes
    `_check_pick`."""
    if (refused := own_pick_refused((await checks_launch(session))[0])) is not None:
        raise refused
    await _check_pick(session, principal, pick)
    refuse_keyless_own_picks([pick])
    await _write_own_pick(session, principal.user_id, pick)


async def save_checker_settings(
    session: AsyncSession, principal: Principal, launch: PluginLaunch, pick: PluginPick
) -> None:
    """Save an admin's switch as a plugin's is saved: on Everyone, or when leaving
    Everyone for Off or with no pick, the pick is theirs and the shared one stays."""
    await _check_pick(session, principal, pick)
    row = await session.get(PluginSettings, PICK_PLUGIN, with_for_update=True)
    previous = PluginLaunch(row.launch) if row is not None else PluginLaunch.EVERYONE
    # Review finding shown invalid: like `plugin_runs.save_settings`, this keeps a
    # keyless pick, so Off can be saved over an older one; the form blocks keyless
    # picks, and the shared database held none on 2026-11-12.
    own = launch == PluginLaunch.EVERYONE or (
        previous == PluginLaunch.EVERYONE
        and (launch == PluginLaunch.OFF or pick == PluginPick(None, None, None))
    )
    if row is None:
        row = PluginSettings(plugin=PICK_PLUGIN)
        session.add(row)
    row.launch = launch
    row.updated_by = principal.user_id
    row.updated_at = datetime.now(UTC)
    if own:
        await _write_own_pick(session, principal.user_id, pick)
    else:
        _write_pick(row, pick)
    await session.flush()


async def _check_pick(
    session: AsyncSession, principal: Principal, pick: PluginPick
) -> None:
    """Refuse a pick whose CLI Harbor cannot drive as checker and judge, or whose
    credential is not *principal*'s own or does not fit that CLI."""
    if pick.agent is not None and pick.agent not in checker_clis():
        raise HarborChecksRefused(
            f"Harbor checks cannot run {pick.agent}; choose {', '.join(checker_clis())}"
        )
    credential = (
        await read_credential(
            session, credential_id=pick.credential_id, user_id=principal.user_id
        )
        if pick.credential_id is not None
        else None
    )
    if pick.agent is not None:
        check_pick_credential(pick.agent, credential)
        await _check_catalog_bound_options(session, pick, credential)


async def _check_catalog_bound_options(
    session: AsyncSession, pick: PluginPick, credential: UserCredential | None
) -> None:
    """Refuse an off-catalog value for a catalog-bound option at save, naming the
    option and its allowed values, or the fresh list the option needs."""
    if (
        pick.agent is None
        or not pick.agent_options
        or credential is None
        or pick.model is None
    ):
        return
    try:
        options = user_facing_launch_options(pick.agent)
    except (ImportError, ValueError, LaunchOptionRefused) as exc:
        # A pick whose options cannot be inspected is refused, not saved unchecked.
        raise HarborChecksRefused(
            f"launch options are unavailable for {pick.agent}"
        ) from exc
    bound = [
        option
        for option in options
        if option.catalog_field and option.name in pick.agent_options
    ]
    if not bound or picks_through_gateway(pick.agent, credential):
        return
    provider = provider_for_harness(pick.agent)
    if provider is None:
        return
    catalog = await user_listed_catalog(session, provider, credential, version=None)
    picked = (
        next(
            (
                model
                for model in catalog.models
                if model.harbor_model_name == pick.model
            ),
            None,
        )
        if catalog.freshness is CatalogFreshness.FRESH
        else None
    )
    if picked is None:
        names = ", ".join(option.name for option in bound)
        raise HarborChecksRefused(
            f"{names} needs the picked model's fresh list; refresh the model list"
        )
    offered = catalog_choices_for([picked])
    for option in bound:
        assert option.catalog_field is not None
        allowed = offered[option.catalog_field]
        if spelled_scalar(pick.agent_options[option.name]) not in allowed:
            raise HarborChecksRefused(
                f"{option.name} is not offered for the picked model; "
                f"choose {', '.join(map(str, allowed)) or 'none'}"
            )


async def _write_own_pick(
    session: AsyncSession, user_id: str, pick: PluginPick
) -> None:
    """Save *pick* as *user_id*'s own checker pick."""
    values = {
        "agent": pick.agent,
        "model": pick.model,
        "picked_model": pick.picked_model,
        "credential_id": pick.credential_id,
        "agent_options": dict(pick.agent_options),
        "updated_at": datetime.now(UTC),
    }
    await session.execute(
        insert(UserPluginPick)
        .values(user_id=user_id, plugin=PICK_PLUGIN, role=PICK_ROLE, **values)
        .on_conflict_do_update(
            index_elements=["user_id", "plugin", "role"], set_=values
        )
    )


def _pick_judge(
    agent: str,
    model: str,
    pick: PluginPick,
    credential: UserCredential,
    through_gateway: bool,
    gateway_lifecycle: GatewayRouteLifecycle | None,
) -> dict[str, str] | None:
    """The judge the checker pick names on its own credential; None when it names
    none, or names an own-key route this deployment's gateway cannot carry."""
    judge = pick_judge_env(
        agent,
        model,
        _effort(pick.agent_options),
        credential_kind=credential.kind,
        credential_provider=credential.provider,
        through_gateway=through_gateway,
    )
    if judge is None:
        return None
    if own_key_judge_row(judge[JUDGE_SELECTOR]) and not _own_key_routing(
        gateway_lifecycle
    ):
        return None
    return judge


def harbor_checks_job_config(
    archive_digest: str,
    agent: str,
    model: str,
    kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """nop then oracle, one trial at a time, then GE's tail (`CHECKS_CONFIG_KEY`)."""
    return {
        "n_attempts": 1,
        "n_concurrent_trials": 1,
        "agents": [{"name": NOP_AGENT}, {"name": ORACLE_AGENT}],
        "tasks": [{"path": task_reference(archive_digest)}],
        CHECKS_CONFIG_KEY: checks_config(agent, model, kwargs),
    }


async def _checker_kwargs(
    session: AsyncSession,
    catalogs: ModelCatalogService | None,
    agent: str,
    pick: PluginPick,
    gateway_model: str | None,
) -> dict[str, Any]:
    """The pick's options as Harbor agent kwargs, admitted as a run's are: on a gateway
    route against the routed model's catalog rows (`gateway_option_models`)."""
    if not pick.agent_options:
        return {}
    if gateway_model is None:
        # A saved native pick was validated when saved (`_check_pick`); no catalog
        # rows are in hand here, so re-admit its values rather than refuse them.
        return launch_option_kwargs(
            None,
            agent=agent,
            agent_options=pick.agent_options,
            admission=LaunchOptionAdmission.SAVED_PICK,
        )
    provider, _, _ = gateway_model.partition("/")
    served = await gateway_option_models(
        catalogs, agent, gateway_model, session=session
    )
    return launch_option_kwargs(
        None,
        agent=agent,
        agent_options=pick.agent_options,
        catalog_models=list(served),
        gateway_provider=provider,
    )


def _subject_filter(
    task_id: UUID | None, draft_revision_id: UUID | None
) -> sa.ColumnElement[bool]:
    """Gate runs aimed at exactly this task version or draft revision."""
    return sa.and_(
        ValidityGateRun.task_id.is_not_distinct_from(task_id),
        ValidityGateRun.draft_revision_id.is_not_distinct_from(draft_revision_id),
    )


async def _latest(
    session: AsyncSession, task_id: UUID | None, draft_revision_id: UUID | None
) -> tuple[HarborCheckRun, ValidityGateRun, JobSubmission] | None:
    """The newest Harbor-checks run for one subject, with its gate run and job."""
    row = (
        await session.execute(
            sa.select(HarborCheckRun, ValidityGateRun, JobSubmission)
            .join(ValidityGateRun, ValidityGateRun.job_id == HarborCheckRun.job_id)
            .join(JobSubmission, JobSubmission.job_id == HarborCheckRun.job_id)
            .where(_subject_filter(task_id, draft_revision_id))
            .order_by(
                HarborCheckRun.active.desc(),
                HarborCheckRun.created_at.desc(),
                HarborCheckRun.job_id.desc(),
            )
            .limit(1)
        )
    ).one_or_none()
    return None if row is None else (row[0], row[1], row[2])


async def _ladder_active(
    session: AsyncSession, task_id: UUID | None, draft_revision_id: UUID | None
) -> bool:
    """Whether any gate or check job (including an inactive stopping duplicate) is still
    non-terminal for this subject."""
    rungs = sa.select(ValidityGateRun.job_id).where(
        _subject_filter(task_id, draft_revision_id)
    )
    checks = sa.select(DraftQualityCheckRun.job_id).where(
        DraftQualityCheckRun.task_id.is_not_distinct_from(task_id),
        DraftQualityCheckRun.revision_id.is_not_distinct_from(draft_revision_id),
    )
    return (
        await session.scalar(
            sa.select(JobSubmission.job_id)
            .where(
                JobSubmission.job_id.in_(rungs.union(checks)),
                JobSubmission.status.in_(_ACTIVE),
            )
            .limit(1)
        )
    ) is not None


async def enqueue_harbor_checks(
    session: AsyncSession,
    subject: _GateSubject,
    *,
    submitted_by: str,
    meter: CostMeter,
    environment: str,
    admit: LaneAdmission,
    pick: PluginPick,
    estimated_usd: float,
    judge_credential_id: UUID | None = None,
    env: dict[str, str] | None = None,
    gateway_lifecycle: GatewayRouteLifecycle | None = None,
    registry: HarnessRegistryView | None = None,
    catalogs: ModelCatalogService | None = None,
    judged: bool = False,
    pressed_by: str,
    job_id: UUID | None = None,
    task_guard: sa.ColumnElement[bool] | None = None,
) -> GateEnqueueResult:
    """Queue one run for a locked subject on the checker *pick*, run as *submitted_by*
    and pressed by *pressed_by*, who alone names a judge if they are the owner."""
    # The job runs as the pick's owner, so only the owner may pick its judge (SEC-1808),
    # checked before a running job is returned so the answer never depends on timing.
    if pressed_by != submitted_by and (judge_credential_id or env):
        raise HarborChecksPickRefused(OWNER_ONLY_OVERRIDES)
    latest = await _latest(session, subject.task_id, subject.draft_revision_id)
    if latest is not None:
        run, _, job = latest
        if job.status in _ACTIVE:
            return GateEnqueueResult(job=job, created=False)
        if run.passed:
            raise HarborChecksAlreadyPassed(
                "every line already passed for this version"
            )
    # Review finding shown invalid: `_latest` sees only Harbor checks runs, but this
    # refuses beside a live ladder rung or check job, a draft revision's included, so
    # `_active_draft_gate_job` never finds two jobs (PR 1779 probe, draft subject).
    if await _ladder_active(session, subject.task_id, subject.draft_revision_id):
        raise HarborChecksRefused(
            "a nop → oracle gate run is going for this version; "
            "run Harbor checks when it ends"
        )
    if not subject.archive_digest:
        raise HarborChecksRefused("this version has no stored bundle to check")

    if (complete := checker_of(pick)) is None:
        raise HarborChecksPickRefused(NO_PICK)
    agent, saved_model, credential_id = complete
    credential = await read_credential(
        session, credential_id=credential_id, user_id=submitted_by
    )
    # The CLI's own model id for a sign-in; the own-key row's name for a gateway key.
    named = picked_model(saved_model, pick.picked_model, credential)
    model = named.cli_model
    job_id = job_id or uuid4()
    bindings: dict[CredentialRole, UUID] = {}
    route, channel, gateway_model = None, None, None
    through_gateway = picks_through_gateway(agent, credential)
    # Review finding shown invalid: the owner chose (2026-11-12) never to refuse a press
    # for lack of a judge; an unjudged run's Oracle line says why it is void.
    if judged and judge_credential_id is None and JUDGE_SELECTOR not in (env or {}):
        judge_env = _pick_judge(
            agent, model, pick, credential, through_gateway, gateway_lifecycle
        )
        # Review finding shown invalid: the judge's credential reaches the task's
        # verifier as any run's CLI judge does (worker `judge_credential`, scrubbed on
        # read); the owner accepted a pick's credential in the task's throwaway VM
        # (2026-11-12).
        if judge_env is not None:
            env, judge_credential_id = {**(env or {}), **judge_env}, credential_id
    task_default_judge = names_no_judge_selector(env)
    if through_gateway:
        checked = await assert_usable_for_run(
            session, credential_id=credential.credential_id, user_id=submitted_by
        )
        if checked.kind is not CredentialKind.API_KEY:
            raise CredentialUnusable(
                f"{provider_display_name(checked.provider)} credential is not runnable"
            )
    try:
        if through_gateway:
            if gateway_lifecycle is None or registry is None or catalogs is None:
                raise HarborChecksPickRefused("the model gateway is unavailable")
            intent = await _litellm_byok_intent(
                session,
                gateway_lifecycle,
                registry,
                catalogs,
                job_id=job_id,
                submitted_by=submitted_by,
                credential_id=credential.credential_id,
                targets=(),
                agents=[agent],
                models=[named.name],
                self_hosted={},
                judge_selector=None,
                judge_credential_id=None,
            )
            if intent is None:
                raise HarborChecksPickRefused(
                    "the gateway cannot call this key's provider"
                )
            route, channel = intent.route_row(job_id=job_id), intent.plan.channel
            model, gateway_model = intent.plan.harbor_model, intent.plan.gateway_model
        else:
            selected = await select_credentials_for_job(
                session,
                user_id=submitted_by,
                agents=[agent],
                agent_credential_id=credential.credential_id,
                judge_credential_id=judge_credential_id,
                task_default_judge=task_default_judge,
            )
            checker = selected.get(CredentialRole.AGENT)
            if checker is None:
                raise CredentialUnusable(f"your {agent} credential is not usable")
            bindings[CredentialRole.AGENT] = checker.credential_id
        kwargs = await _checker_kwargs(session, catalogs, agent, pick, gateway_model)
    except JobSubmissionRefused as exc:
        raise HarborChecksPickRefused(str(exc)) from exc
    # An own-key judge's route is frozen by the worker at launch from this binding.
    if judge_credential_id is not None:
        judge = await assert_usable_for_run(
            session,
            credential_id=judge_credential_id,
            user_id=submitted_by,
            role=CredentialRole.JUDGE,
            task_default_judge=task_default_judge,
        )
        bindings[CredentialRole.JUDGE] = judge.credential_id
    try:
        env_rows = build_job_env(with_default_judge_effort(env))
    except JobEnvRefused as exc:
        raise HarborChecksPickRefused(str(exc)) from exc

    await enforce_ceiling(meter, user_id=submitted_by, estimated_usd=estimated_usd)
    # Admit last after all preflight refusals, inside the nested savepoint so
    # any concurrent conflict rollback leaves no lane hold behind.
    try:
        async with session.begin_nested():
            try:
                environment_kwargs, hold = await admit(
                    "litellm" if through_gateway else None
                )
            except JobSubmissionRefused as exc:
                raise HarborChecksRefused(str(exc)) from exc

            config = harbor_checks_job_config(
                subject.archive_digest, agent, model, kwargs
            )
            config[CHECKS_CONFIG_KEY]["judge_needed"] = judged
            # The pick's owner submits and pays (the worker scopes credentials to the
            # submitter); under Admins only another admin may press, recorded here.
            config[CHECKS_CONFIG_KEY]["pressed_by"] = pressed_by
            if (
                source := source_build_environment(environment, environment_kwargs)
            ) is not None:
                config["environment"] = source
            if channel is not None:
                config["gateway_channel"] = channel.as_mapping()
            job = JobSubmission(
                job_id=job_id,
                gateway_route=route,
                credentials=[
                    JobCredential(role=role, credential_id=bound)
                    for role, bound in bindings.items()
                ],
                env=env_rows,
                kind=GATE_KIND,
                submitted_by=submitted_by,
                status=RunStatus.PENDING,
                environment=environment,
                **{
                    **sandbox_columns(environment_kwargs),
                    "sandbox_graded_in_place": True,
                },
                harbor_job_config=config,
                estimated_usd=estimated_usd,
                **hold,
            )
            session.add(job)
            await session.flush()
            session.add(
                ValidityGateRun(
                    job_id=job.job_id,
                    task_id=subject.task_id,
                    draft_revision_id=subject.draft_revision_id,
                    digest=subject.digest,
                    quality_credential_id=credential.credential_id,
                    rung=None,
                    oracle_authorized=True,
                )
            )
            await session.flush()
            if subject.task_id is not None and task_guard is not None:
                draft_expr = (
                    sa.cast(sa.null(), sa.Uuid())
                    if subject.draft_revision_id is None
                    else sa.literal(subject.draft_revision_id, type_=sa.Uuid())
                )
                inserted = await session.scalar(
                    sa.insert(HarborCheckRun)
                    .from_select(
                        [
                            HarborCheckRun.job_id,
                            HarborCheckRun.task_id,
                            HarborCheckRun.draft_revision_id,
                            HarborCheckRun.active,
                            HarborCheckRun.agent,
                            HarborCheckRun.model,
                            HarborCheckRun.harbor_version,
                        ],
                        sa.select(
                            sa.literal(job.job_id, type_=sa.Uuid()),
                            sa.literal(subject.task_id, type_=sa.Uuid()),
                            draft_expr,
                            sa.literal(True),
                            sa.literal(agent),
                            sa.literal(model),
                            sa.literal(HARBOR_PINNED_VERSION),
                        ).where(Task.task_id == subject.task_id, task_guard),
                    )
                    .returning(HarborCheckRun.job_id)
                )
                if inserted is None:
                    raise HarborChecksNotAllowed(
                        "only the task's author or an admin may run Harbor checks"
                    )
            else:
                session.add(
                    HarborCheckRun(
                        job_id=job.job_id,
                        task_id=subject.task_id,
                        draft_revision_id=subject.draft_revision_id,
                        active=True,
                        agent=agent,
                        model=model,
                        harbor_version=HARBOR_PINNED_VERSION,
                    )
                )
                await session.flush()
    except IntegrityError as exc:
        constraint = str(exc.orig)
        if (
            "uq_harbor_check_runs_active_task" not in constraint
            and "uq_harbor_check_runs_active_draft" not in constraint
        ):
            raise
        latest = await _latest(session, subject.task_id, subject.draft_revision_id)
        if latest is not None:
            existing_run, _, existing_job = latest
            if existing_job.status in _ACTIVE:
                return GateEnqueueResult(job=existing_job, created=False)
            if existing_run.passed:
                raise HarborChecksAlreadyPassed(
                    "every line already passed for this version"
                ) from exc
        raise
    return GateEnqueueResult(job=job, created=True)


async def locked_draft_subject(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    expected_revision_id: UUID,
) -> _GateSubject:
    """The locked revision the presser saw; refused if it moved or was submitted."""
    from ge_api.services.authoring import AuthoringConflict, get_draft, revision_sealed

    draft = await get_draft(session, principal, draft_id, for_update=True)
    if draft.current_revision_id != expected_revision_id:
        raise AuthoringConflict(
            "draft changed since it was read; reload before running Harbor checks",
            current_revision_id=draft.current_revision_id,
        )
    revision = await session.get(DraftRevision, expected_revision_id)
    if revision is None or revision.draft_id != draft.draft_id:
        raise HarborChecksRefused(f"draft {draft_id} has no valid current revision")
    if await revision_sealed(session, revision.revision_id):
        raise HarborChecksRefused(
            "a submitted draft revision is sealed from Harbor checks"
        )
    return _GateSubject(
        task_id=None,
        draft_revision_id=revision.revision_id,
        digest=revision.harbor_digest,
        archive_digest=revision.manifest_digest,
        org=draft.org,
        name=draft.name,
    )


def _score(result: RungResult) -> RungScore:
    """A rung as the card reads it."""
    return RungScore(reward=result.reward, exceptions=result.exceptions)


@dataclass(frozen=True, slots=True)
class HarborChecksCard:
    """The latest run's card for one subject."""

    job_id: UUID
    state: HarborChecksState
    digest: str
    agent: str
    model: str
    harbor_version: str
    job_status: str
    created_at: datetime
    recorded_at: datetime | None
    lines: list[LineItem]
    report: dict[str, Any] | None
    nop_trial_id: UUID | None
    oracle_trial_id: UUID | None
    #: The judge the run's grader used (backend, model, effort); None for none.
    judge: str | None = None
    #: The task's grader calls the launch's judge (its task.toml forwards it); None for
    #: a run pressed before the press recorded that.
    judge_needed: bool | None = None


#: The Oracle line's result when its grader needed an AI judge the pick cannot provide.
UNJUDGED_ORACLE = "void: the grader needs an AI judge and this pick cannot judge"


def with_judge_reason(
    lines: list[LineItem], *, needed: bool | None, judge: str | None
) -> list[LineItem]:
    """*lines*, a void Oracle line saying why when its grader needed a judge and the
    press could name none."""
    if not needed or judge is not None:
        return lines
    return [
        replace(line, result=UNJUDGED_ORACLE)
        if line.step == GateRung.ORACLE.value and line.result == "void"
        else line
        for line in lines
    ]


async def _job_judge(
    session: AsyncSession, job: JobSubmission
) -> tuple[bool | None, str | None]:
    """Whether the press found the task judged (None for a run from before it recorded
    that), and the judge its env rows name, in Analyze's `judge_label` form."""
    checks = (job.harbor_job_config or {}).get(CHECKS_CONFIG_KEY)
    recorded = checks.get("judge_needed") if isinstance(checks, dict) else None
    needed = recorded if isinstance(recorded, bool) else None
    found = (await judge_selectors_for_jobs(session, [job.job_id])).get(job.job_id)
    return needed, judge_label(found) if found is not None else None


async def harbor_checks_card(
    session: AsyncSession,
    *,
    task_id: UUID | None = None,
    draft_revision_id: UUID | None = None,
) -> HarborChecksCard | None:
    """The newest run's numbered lines; None when the subject has never been checked."""
    latest = await _latest(session, task_id, draft_revision_id)
    if latest is None:
        return None
    run, gate_run, job = latest
    # No early-finish window (review finding): the worker commits `recorded_at` before
    # `store.ack` moves the job's status, so status alone ends only runs that record
    # nothing (a cancel, a launch failure), and a press after those is wanted.
    terminal = run.recorded_at is not None or job.status not in _ACTIVE
    nop_trial: UUID | None = None
    oracle_trial: UUID | None = None
    if terminal:
        rungs, _ = await _read_rungs(session, job.job_id)
        nop, oracle = rungs[GateRung.NOP.value], rungs[GateRung.ORACLE.value]
        nop_trial, oracle_trial = nop.trial_id, oracle.trial_id
        lines = line_items(run.report or {}, nop=_score(nop), oracle=_score(oracle))
    else:
        lines = line_items(None, nop=None, oracle=None)
    state: HarborChecksState = (
        "passed" if run.passed else "failed_lines" if terminal else "running"
    )
    # Review finding shown invalid: two indexed reads per card with no measured cost; a
    # judge stored on the run row would be a second copy of the job's env rows.
    needed, judge = await _job_judge(session, job)
    lines = with_judge_reason(lines, needed=needed, judge=judge)
    return HarborChecksCard(
        job_id=job.job_id,
        state=state,
        digest=gate_run.digest,
        agent=run.agent,
        model=run.model,
        harbor_version=run.harbor_version,
        job_status=str(job.status),
        created_at=run.created_at,
        recorded_at=run.recorded_at,
        lines=lines,
        report=run.report,
        nop_trial_id=nop_trial,
        oracle_trial_id=oracle_trial,
        judge=judge,
        judge_needed=needed,
    )


def _read_report(
    output_dir: str | ManifestPath, scrub: Callable[[str], str]
) -> dict[str, Any] | None:
    """The tail's report beside the job's `result.json`, scrubbed of the job's own
    secrets; None when it wrote none."""
    # Decoding cannot fail (review finding): only the tail writes this file, as ASCII
    # JSON (`json.dumps` escapes the rest) staged and renamed into place, never partial.
    root = output_dir if isinstance(output_dir, ManifestPath) else Path(output_dir)
    path = root / REPORT_FILE
    if not path.is_file():
        return None
    # Review finding shown invalid: provider tokens are ASCII, which `json.dumps` writes
    # verbatim, so the exact-value forms match them in this text, analysis and
    # exception text included; an encoded echo is beyond any scrub (PR 1779, ds0M).
    try:
        value = json.loads(scrub(path.read_text()))
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


async def record_harbor_checks(
    session: AsyncSession,
    job_id: UUID,
    *,
    run_status: RunStatus,
    output_dir: str | ManifestPath | None,
    scrub: Callable[[str], str] = shape_scrub,
) -> HarborCheckRun | None:
    """Keep the finished run's card and write its check line where submission reads
    it; runs after `record_gate_result` wrote nop and oracle."""
    run = await session.scalar(
        sa.select(HarborCheckRun)
        .where(HarborCheckRun.job_id == job_id)
        .execution_options(populate_existing=True)
    )
    if run is None or run.recorded_at is not None:
        return run
    gate_run = await session.get(ValidityGateRun, job_id)
    if gate_run is None:
        raise GateRunRefused(f"Harbor checks run {job_id} has no gate run")
    report = (
        await asyncio.to_thread(_read_report, output_dir, scrub)
        if output_dir is not None and run_status is not RunStatus.CANCELLED
        else None
    )
    rungs, _ = await _read_rungs(session, job_id)
    lines = line_items(
        report or {},
        nop=_score(rungs[GateRung.NOP.value]),
        oracle=_score(rungs[GateRung.ORACLE.value]),
    )
    recorded_at = datetime.now(UTC)
    passed = all_passed(lines)
    report_value = sa.null() if report is None else report
    subject = None
    was_active = False
    if run_status is not RunStatus.CANCELLED and run.active:
        subject = await _locked_run_subject(session, gate_run)
        # Other paths clear `active` without `_locked_run_subject`; claim `active`
        # conditionally so no row lock is added and only a winning claim writes `gate`.
        claimed_job_id = await session.scalar(
            sa.update(HarborCheckRun)
            .where(
                HarborCheckRun.job_id == job_id,
                HarborCheckRun.active.is_(True),
            )
            .values(
                report=report_value,
                passed=passed,
                recorded_at=recorded_at,
                active=False,
            )
            .returning(HarborCheckRun.job_id)
        )
        was_active = claimed_job_id is not None
    if not was_active:
        await session.execute(
            sa.update(HarborCheckRun)
            .where(
                HarborCheckRun.job_id == job_id,
                HarborCheckRun.recorded_at.is_(None),
            )
            .values(
                report=report_value,
                passed=passed,
                recorded_at=recorded_at,
                active=False,
            )
        )
    await session.refresh(run)
    if was_active:
        assert subject is not None
        gate = await _gate_projection(session, subject)
        if gate is not None:
            check = next(line for line in lines if line.step == "check")
            gate.quality_check_passed = check.passed is True
            gate.quality_check_notes = f"Harbor check: {check.result}"
            if isinstance(gate, DraftRevisionGateResult):
                gate.harbor_checks_job_id = job_id
            await session.flush()
            await session.refresh(gate)
            history_id = await _record_passing_gate_history(
                session, gate, gate_run, rungs
            )
            if history_id is not None:
                gate.evidence_history_id = history_id
    await session.flush()
    return run
