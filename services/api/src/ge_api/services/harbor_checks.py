"""Harbor checks: one press queues one gate job that runs nop and oracle, then analyze,
check and lint on the same machine; its card is read back from that job's evidence."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    DraftQualityCheckRun,
    DraftRevision,
    DraftRevisionGateResult,
    HarborCheckRun,
    JobCredential,
    JobSubmission,
    Submission,
    UserPluginPick,
    ValidityGateRun,
)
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
    _litellm_byok_intent,
    launch_option_kwargs,
)
from ge_api.services.plugin_runs import (
    PluginPick,
    check_pick_credential,
    pick_of,
    picked_model,
    picks_through_gateway,
)
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.bundle import task_reference
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor.launch_options import (
    LaunchOptionRefused,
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
from ge_core.models.credential import CredentialRole
from ge_core.models.job_env import with_default_judge_effort
from ge_core.models.review import SEALED_STATES
from ge_core.models.task import GateRung
from ge_core.pinned_clis import plugin_harnesses_for
from ge_core.ports.gateway_route import GatewayRouteLifecycle
from ge_core.ports.identity import Principal
from ge_core.ports.meter import CostMeter, enforce_ceiling
from ge_core.ports.model_gateway import CatalogFreshness, FreshnessRequirement
from ge_core.ports.runner import RunStatus
from ge_core.scrubber import scrub as shape_scrub
from ge_core.task_tree import ManifestPath

HarborChecksState = Literal["none", "running", "failed_lines", "passed"]

_ACTIVE = (RunStatus.PENDING, RunStatus.RUNNING)


class HarborChecksRefused(GateRunRefused):
    """The press cannot queue a run; the message says why."""


#: A person's checker pick is a `user_plugin_picks` row under this plugin and role.
PICK_PLUGIN, PICK_ROLE = "harbor-checks", "checker"
#: What a press with no saved pick hears: no platform default ever runs it.
NO_PICK = (
    "Pick the CLI, model and key Harbor checks runs on in Settings, Plugins; "
    "it runs on your own key only"
)


def checker_clis() -> tuple[str, ...]:
    """The CLIs Harbor's analyze and check can drive: each pinned vendor CLI's agent."""
    return plugin_harnesses_for(())


async def own_checker_pick(session: AsyncSession, user_id: str) -> PluginPick:
    """*user_id*'s saved checker pick; an empty one when they never saved one."""
    return pick_of(await session.get(UserPluginPick, (user_id, PICK_PLUGIN, PICK_ROLE)))


def checker_of(pick: PluginPick) -> tuple[str, str, UUID] | None:
    """The CLI, model and key *pick* names, or None when one is missing and a press
    must refuse."""
    if pick.agent and pick.model and pick.credential_id:
        return pick.agent, pick.model, pick.credential_id
    return None


async def save_checker_pick(
    session: AsyncSession, principal: Principal, pick: PluginPick
) -> None:
    """Save *principal*'s checker pick once its CLI is one Harbor can drive and its
    credential is their own and fits that CLI (a sign-in or a gateway-callable key)."""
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
        .values(user_id=principal.user_id, plugin=PICK_PLUGIN, role=PICK_ROLE, **values)
        .on_conflict_do_update(
            index_elements=["user_id", "plugin", "role"], set_=values
        )
    )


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
    catalogs: ModelCatalogService | None,
    agent: str,
    pick: PluginPick,
    gateway_model: str | None,
) -> dict[str, Any]:
    """The pick's options as Harbor agent kwargs, admitted as a run's are: on a gateway
    route, only where its provider takes options, against the routed model's tiers."""
    if not pick.agent_options:
        return {}
    if gateway_model is None:
        return launch_option_kwargs(None, agent=agent, agent_options=pick.agent_options)
    provider, _, _ = gateway_model.partition("/")
    try:
        offered = user_facing_launch_options(agent)
    except (LaunchOptionRefused, ImportError, ValueError) as exc:
        raise JobSubmissionRefused(
            f"launch options are unavailable for {agent}"
        ) from exc
    if catalogs is None or not any(provider in o.gateway_providers for o in offered):
        raise JobSubmissionRefused("this gateway route does not accept launch options")
    catalog = await catalogs.catalog(
        provider, freshness=FreshnessRequirement.ADMISSION_FRESH
    )
    if catalog.freshness is not CatalogFreshness.FRESH:
        raise JobSubmissionRefused(
            "Gateway capabilities are unavailable; refresh the model catalog"
        )
    return launch_option_kwargs(
        None,
        agent=agent,
        agent_options=pick.agent_options,
        catalog_models=[
            row
            for row in catalog.models
            if row.harbor_model_name == gateway_model and row.available
        ],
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
            .order_by(HarborCheckRun.created_at.desc(), HarborCheckRun.job_id)
            .limit(1)
        )
    ).one_or_none()
    return None if row is None else (row[0], row[1], row[2])


async def _ladder_active(
    session: AsyncSession, task_id: UUID | None, draft_revision_id: UUID | None
) -> bool:
    """Whether a ladder rung or its check job is still going for the subject; it writes
    the same gate projection, as `enqueue_gate_run` refuses the other way round."""
    rungs = sa.select(ValidityGateRun.job_id).where(
        _subject_filter(task_id, draft_revision_id), ValidityGateRun.rung.is_not(None)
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
    pick: PluginPick,
    estimated_usd: float,
    judge_credential_id: UUID | None = None,
    env: dict[str, str] | None = None,
    gateway_lifecycle: GatewayRouteLifecycle | None = None,
    registry: HarnessRegistryView | None = None,
    catalogs: ModelCatalogService | None = None,
) -> GateEnqueueResult:
    """Queue one run for a locked subject on the presser's own checker *pick*; a run
    already going is returned instead."""
    latest = await _latest(session, subject.task_id, subject.draft_revision_id)
    if latest is not None:
        run, _, job = latest
        if job.status in _ACTIVE:
            return GateEnqueueResult(job=job, created=False)
        if run.passed:
            raise HarborChecksRefused("every line already passed for this version")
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
        raise HarborChecksRefused(NO_PICK)
    agent, saved_model, credential_id = complete
    credential = await read_credential(
        session, credential_id=credential_id, user_id=submitted_by
    )
    # The CLI's own model id for a sign-in; the own-key row's name for a gateway key.
    named = picked_model(saved_model, pick.picked_model, credential)
    model = named.cli_model
    job_id = uuid4()
    bindings: dict[CredentialRole, UUID] = {}
    route, channel, gateway_model = None, None, None
    try:
        if picks_through_gateway(agent, credential):
            if gateway_lifecycle is None or registry is None or catalogs is None:
                raise HarborChecksRefused("the model gateway is unavailable")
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
                raise HarborChecksRefused("the gateway cannot call this key's provider")
            route, channel = intent.route_row(job_id=job_id), intent.plan.channel
            model, gateway_model = intent.plan.harbor_model, intent.plan.gateway_model
        else:
            selected = await select_credentials_for_job(
                session,
                user_id=submitted_by,
                agents=[agent],
                agent_credential_id=credential.credential_id,
                judge_credential_id=judge_credential_id,
            )
            checker = selected.get(CredentialRole.AGENT)
            if checker is None:
                raise CredentialUnusable(f"your {agent} credential is not usable")
            bindings[CredentialRole.AGENT] = checker.credential_id
        kwargs = await _checker_kwargs(catalogs, agent, pick, gateway_model)
    except JobSubmissionRefused as exc:
        raise HarborChecksRefused(str(exc)) from exc
    if judge_credential_id is not None:
        judge = await assert_usable_for_run(
            session, credential_id=judge_credential_id, user_id=submitted_by
        )
        bindings[CredentialRole.JUDGE] = judge.credential_id
    try:
        env_rows = build_job_env(with_default_judge_effort(env))
    except JobEnvRefused as exc:
        raise HarborChecksRefused(str(exc)) from exc

    await enforce_ceiling(meter, user_id=submitted_by, estimated_usd=estimated_usd)

    config = harbor_checks_job_config(subject.archive_digest, agent, model, kwargs)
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
        harbor_job_config=config,
        estimated_usd=estimated_usd,
        sandbox_graded_in_place=True,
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
    session.add(
        HarborCheckRun(
            job_id=job.job_id,
            agent=agent,
            model=model,
            harbor_version=HARBOR_PINNED_VERSION,
        )
    )
    await session.flush()
    return GateEnqueueResult(job=job, created=True)


async def locked_draft_subject(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    expected_revision_id: UUID,
) -> _GateSubject:
    """The locked revision the presser saw; refused if it moved or was submitted."""
    from ge_api.services.authoring import AuthoringConflict, get_draft

    draft = await get_draft(session, principal, draft_id, for_update=True)
    if draft.current_revision_id != expected_revision_id:
        raise AuthoringConflict(
            "draft changed since it was read; reload before running Harbor checks",
            current_revision_id=draft.current_revision_id,
        )
    revision = await session.get(DraftRevision, expected_revision_id)
    if revision is None or revision.draft_id != draft.draft_id:
        raise HarborChecksRefused(f"draft {draft_id} has no valid current revision")
    if await session.scalar(
        sa.select(Submission.submission_id).where(
            Submission.draft_revision_id == revision.revision_id,
            Submission.state.in_(SEALED_STATES),
        )
    ):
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
    run = await session.get(HarborCheckRun, job_id)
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
    run.report = report
    run.passed = all_passed(lines)
    run.recorded_at = datetime.now(UTC)
    if run_status is not RunStatus.CANCELLED:
        subject = await _locked_run_subject(session, gate_run)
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
