"""Durable Harbor ``analyze`` runs over retained trial trajectories."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ge_api.db.tables import (
    JobCredential,
    JobSubmission,
    Trial,
    TrialAnalysis,
    UserCredential,
)
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.credentials import (
    SPENDLESS_AGENTS,
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
    candidate_credentials_for_agent,
    credential_health,
    list_credentials,
    read_credential,
    select_credentials_for_job,
    unusable_reason,
)
from ge_api.services.launch_admission import admit_launch
from ge_api.services.run_outputs import LaneOutputStorage
from ge_api.services.transcript_projection import run_in_projection_slot
from ge_api.services.trial_artifacts import (
    TrialArtifactContent,
    read_artifact,
    resolve_job_trial,
    trial_present,
)
from ge_cli_core.models.credential import GATEWAY_KINDS
from ge_cli_core.models.model_shapes import names_self_hosted_model
from ge_cli_core.scrubber import scrub
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.bundle import (
    materialise_bundle,
    resolve_task_path,
    task_reference,
    wrapper_reference,
)
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor.start_report import START_REPORT_KEY
from ge_core.lanes import REMOTE_PHASE_LANES
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialHealth,
    CredentialRole,
)
from ge_core.ports.gateway_route import GatewayRouteLifecycle
from ge_core.ports.meter import CostMeter, enforce_ceiling
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

TRIAL_ANALYZE_KIND = "trial_analyze"

#: The reasons readiness or launch can refuse admission (ticket 170, PR 235).
#: `TrialAnalysisBlockedCode` on the API schema mirrors this exact literal.
BlockedCode = Literal[
    "no_credential",
    "credential_expired",
    "credential_ambiguous",
    "unsupported_route",
    "artifact_unavailable",
    "model_unknown",
]
BLOCKED_NO_CREDENTIAL: BlockedCode = "no_credential"
BLOCKED_CREDENTIAL_EXPIRED: BlockedCode = "credential_expired"
BLOCKED_CREDENTIAL_AMBIGUOUS: BlockedCode = "credential_ambiguous"
BLOCKED_UNSUPPORTED_ROUTE: BlockedCode = "unsupported_route"
BLOCKED_MODEL_UNKNOWN: BlockedCode = "model_unknown"
BLOCKED_ARTIFACT_UNAVAILABLE: BlockedCode = "artifact_unavailable"


class TrialAnalysisRefused(RuntimeError):
    def __init__(self, message: str, *, code: BlockedCode | None = None) -> None:
        super().__init__(message)
        self.code = code


def _config(wrapper: str, *, agent: str, model: str) -> dict:
    """The analysis Harbor config; *wrapper* is a `local:` reference built at claim."""
    return {
        "n_attempts": 1,
        "agents": [{"name": agent, "model_name": model}],
        "tasks": [{"path": wrapper}],
    }


async def _load_job(session: AsyncSession, job_id: UUID) -> JobSubmission | None:
    """Reload the job and the relationships readiness reads; an expired
    identity-map instance must never lazy-refresh (MissingGreenlet under asyncpg)."""
    return await session.get(
        JobSubmission,
        job_id,
        populate_existing=True,
        options=[
            selectinload(JobSubmission.credentials),
            selectinload(JobSubmission.gateway_route),
        ],
    )


async def _source_job(session: AsyncSession, trial: Trial) -> JobSubmission | None:
    if trial.job_id is None:
        return None
    return await _load_job(session, trial.job_id)


def _artifact_available(trial: Trial, source_job: JobSubmission | None) -> bool:
    """Require retained source outputs before advertising analysis availability."""
    return (
        trial.finished_at is not None
        and source_job is not None
        and source_job.output_dir is not None
        and source_job.purged_at is None
    )


def _is_zero_cost(agent: str) -> bool:
    """Whether *agent* makes no model call (`nop`), so it needs no stored credential."""
    from ge_api.services.jobs import ZERO_COST_NATIVE_AGENTS

    return agent in ZERO_COST_NATIVE_AGENTS


async def _resolve_analysis_credential(
    session: AsyncSession,
    *,
    agent: str,
    trial: Trial,
    source_job: JobSubmission,
    credential_id: UUID | None,
    submitted_by: str,
    source_agent: str | None = None,
) -> UUID | None:
    """The one credential id this analysis will use (None for `nop`), resolved
    once before the duplicate check so launch and comparison cannot disagree."""
    if _is_zero_cost(agent):
        return None
    if credential_id is None and agent == (source_agent or trial.agent_name):
        credential_id = source_job.credential_for(CredentialRole.AGENT)
    try:
        selected = await select_credentials_for_job(
            session,
            user_id=submitted_by,
            agents=[agent],
            agent_credential_id=credential_id,
            judge_credential_id=None,
        )
    except CredentialSelectionAmbiguous as exc:
        raise TrialAnalysisRefused(str(exc), code=BLOCKED_CREDENTIAL_AMBIGUOUS) from exc
    except (CredentialForbidden, CredentialNotFound) as exc:
        raise TrialAnalysisRefused(str(exc), code=BLOCKED_NO_CREDENTIAL) from exc
    except (CredentialRolesConflict, CredentialUnusable) as exc:
        code = BLOCKED_UNSUPPORTED_ROUTE
        if credential_id is not None:
            try:
                supplied = await read_credential(
                    session, credential_id=credential_id, user_id=submitted_by
                )
            except (CredentialNotFound, CredentialForbidden):
                supplied = None
            if (
                supplied is not None
                and credential_health(supplied) not in RUNNABLE_HEALTH
            ):
                code = BLOCKED_CREDENTIAL_EXPIRED
        raise TrialAnalysisRefused(str(exc), code=code) from exc
    credential = selected.get(CredentialRole.AGENT)
    if credential is None:
        raise TrialAnalysisRefused(
            "analysis requires one exact runnable credential",
            code=BLOCKED_NO_CREDENTIAL,
        )
    return credential.credential_id


async def _retained_analysis_target(
    session: AsyncSession, trial: Trial, source_job: JobSubmission, *, user_id: str
) -> tuple[str, str | None, JobSubmission]:
    """Resolve the caller's inherited target identically for readiness and launch."""
    previous = await session.scalar(
        sa.select(TrialAnalysis)
        .join(JobSubmission, JobSubmission.job_id == TrialAnalysis.job_id)
        .where(
            TrialAnalysis.source_trial_id == trial.trial_id,
            JobSubmission.submitted_by == user_id,
        )
        .order_by(TrialAnalysis.created_at.desc(), TrialAnalysis.job_id.desc())
        .limit(1)
    )
    target_job = await _load_job(session, previous.job_id) if previous else source_job
    assert target_job is not None
    return (
        previous.agent if previous else trial.agent_name,
        previous.model if previous else trial.resolved_model_name or trial.model_name,
        target_job,
    )


async def enqueue_trial_analysis(
    session: AsyncSession,
    trial: Trial,
    *,
    agent: str | None,
    model: str | None,
    credential_id: UUID | None,
    submitted_by: str,
    environment: str,
    gateway_lifecycle: GatewayRouteLifecycle | None = None,
    registry: HarnessRegistryView | None = None,
    catalogs: ModelCatalogService | None = None,
    may_spend_owner_keys: bool = False,
    meter: CostMeter,
    estimated_tokens_per_trial: int = 100_000,
    blended_usd_per_million_tokens: float = 15.0,
) -> TrialAnalysis:
    """Queue analysis with explicit dependencies, matching job submission services.
    The router assembles them once; a context wrapper would retain that assembly.
    """
    # Use the canonical job admission path so Analyze shares retry route and
    # spend checks; a second service contract would still delegate these checks.
    from ge_api.services.jobs import (
        JobSubmissionRefused,
        _litellm_byok_intent,
        _readmit_self_hosted_route,
        _retry_gateway_route,
        estimate_task_job_usd,
    )

    trial_id = trial.trial_id
    refreshed = await session.get(Trial, trial_id, populate_existing=True)
    if refreshed is None:
        raise TrialAnalysisRefused("source trial is no longer recorded")
    trial = refreshed
    if trial.job_id is not None:
        await session.execute(
            sa.select(JobSubmission)
            .where(JobSubmission.job_id == trial.job_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        refreshed = await session.get(Trial, trial_id, populate_existing=True)
        if refreshed is None:
            raise TrialAnalysisRefused("source trial is no longer recorded")
        trial = refreshed
    if trial.finished_at is None:
        raise TrialAnalysisRefused("only completed trials can be analyzed")
    source_job = await _source_job(session, trial)
    if (
        source_job is None
        or source_job.purged_at is not None
        or source_job.output_dir is None
    ):
        raise TrialAnalysisRefused(
            "source trial artifacts are not retained", code=BLOCKED_ARTIFACT_UNAVAILABLE
        )
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"trial-analysis:{trial.trial_id}"},
    )
    active = await session.scalar(
        sa.select(TrialAnalysis)
        .join(JobSubmission, JobSubmission.job_id == TrialAnalysis.job_id)
        .where(
            TrialAnalysis.source_trial_id == trial.trial_id,
            JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
        )
        .order_by(TrialAnalysis.created_at.desc())
        .limit(1)
    )
    if active is not None:
        if agent is not None or model is not None or credential_id is not None:
            if (agent is not None and active.agent != agent) or (
                model is not None and active.model != model
            ):
                raise TrialAnalysisRefused(
                    f"active analysis {active.job_id} uses a different agent or model"
                )
            active_job = await _load_job(session, active.job_id)
            assert active_job is not None
            if active_job.gateway_route is not None:
                if (
                    credential_id is not None
                    and credential_id != active_job.gateway_route.credential_id
                ):
                    raise TrialAnalysisRefused(
                        f"active analysis {active.job_id} uses a different credential"
                    )
            else:
                retained_key = active_job.credential_for(CredentialRole.AGENT)
                if (
                    credential_id is None
                    and active_job.submitted_by == submitted_by
                    and retained_key is not None
                ):
                    try:
                        retained_credential = await read_credential(
                            session, credential_id=retained_key, user_id=submitted_by
                        )
                    except (CredentialForbidden, CredentialNotFound):
                        retained_credential = None
                    if (
                        retained_credential is not None
                        and credential_health(retained_credential) in RUNNABLE_HEALTH
                    ):
                        credential_id = retained_key
                resolved = await _resolve_analysis_credential(
                    session,
                    agent=agent or active.agent,
                    trial=trial,
                    source_job=source_job,
                    credential_id=credential_id,
                    submitted_by=submitted_by,
                )
                if resolved != active_job.credential_for(CredentialRole.AGENT):
                    raise TrialAnalysisRefused(
                        f"active analysis {active.job_id} uses a different credential"
                    )
        return active
    retained_agent, retained_model, target_job = await _retained_analysis_target(
        session, trial, source_job, user_id=submitted_by
    )
    agent = agent or retained_agent
    model = model or retained_model
    if not model:
        raise TrialAnalysisRefused(
            "Choose a model for this analysis.", code=BLOCKED_MODEL_UNKNOWN
        )
    estimated_usd = estimate_task_job_usd(
        agents=[agent],
        models=[model],
        n_attempts=1,
        tokens_per_trial=estimated_tokens_per_trial,
        usd_per_million_tokens=blended_usd_per_million_tokens,
    )
    await enforce_ceiling(meter, user_id=submitted_by, estimated_usd=estimated_usd)
    organization_id = await admit_launch(session, user_id=submitted_by)
    job_id = uuid4()
    route = None
    channel = None
    launch_model = model
    source_route = target_job.gateway_route
    # Keep fresh route selection between spend admission and persistence here;
    # extracting this single branch would add a multi-value handoff, not reuse.
    if source_route is not None:
        if model != retained_model:
            raise TrialAnalysisRefused("A gateway analysis uses its retained model.")
        if gateway_lifecycle is None or registry is None:
            raise TrialAnalysisRefused(
                "The model gateway is unavailable.", code=BLOCKED_UNSUPPORTED_ROUTE
            )
        try:
            if source_route.is_byok:
                if catalogs is None:
                    raise TrialAnalysisRefused("Model catalog is unavailable.")
                selected_credential_id = credential_id or source_route.credential_id
                # A BYOK route always names a credential (`is_byok` is
                # `credential_id is not None`); a cast would hide a broken invariant.
                assert selected_credential_id is not None
                intent = await _litellm_byok_intent(
                    session,
                    gateway_lifecycle,
                    registry,
                    catalogs,
                    job_id=job_id,
                    submitted_by=submitted_by,
                    credential_id=selected_credential_id,
                    targets=(),
                    agents=[agent],
                    models=[source_route.model],
                    self_hosted={},
                    judge_selector=None,
                    judge_credential_id=None,
                )
                if intent is None:
                    raise TrialAnalysisRefused(
                        "The source credential cannot serve this model."
                    )
                route = intent.route_row(job_id=job_id)
                channel = intent.plan.channel
                launch_model = intent.plan.harbor_model
            else:
                route = await _retry_gateway_route(
                    session,
                    source_route,
                    gateway_lifecycle,
                    job_id,
                    user_id=submitted_by,
                    credential_override=credential_id is not None,
                    may_spend_owner_keys=may_spend_owner_keys,
                    agent_only=True,
                )
                assert route is not None
                proof = (
                    registry.self_hosted_plan(
                        (agent,), route.model, allow_legacy_alias=True
                    )
                    if names_self_hosted_model(route.model)
                    else registry.platform_litellm_plan((agent,), route.model)
                )
                if route.protocol != proof.protocol.value:
                    route.protocol = proof.protocol.value
                    await _readmit_self_hosted_route(
                        session, route, user_id=submitted_by, agent_only=True
                    )
                channel = proof.delivery()
                launch_model = proof.harbor_model
        except (
            JobSubmissionRefused,
            ValueError,
            CredentialForbidden,
            CredentialNotFound,
        ) as exc:
            raise TrialAnalysisRefused(
                str(exc), code=BLOCKED_UNSUPPORTED_ROUTE
            ) from exc
        resolved_credential_id = None
    else:
        resolved_credential_id = await _resolve_analysis_credential(
            session,
            agent=agent,
            trial=trial,
            source_job=target_job,
            credential_id=credential_id,
            submitted_by=submitted_by,
            source_agent=retained_agent,
        )

    credentials = (
        [JobCredential(role=CredentialRole.AGENT, credential_id=resolved_credential_id)]
        if resolved_credential_id is not None
        else []
    )
    wrapper = wrapper_reference(f"analysis-{job_id}")
    config = _config(wrapper, agent=agent, model=launch_model)
    from ge_api.services.visibility import private_job

    if trial.owner_only or (target_job is not None and private_job(target_job)):
        config["owner_only"] = True
    if channel is not None:
        config["gateway_channel"] = channel.as_mapping()
    job = JobSubmission(
        job_id=job_id,
        gateway_route=route,
        credentials=credentials,
        kind=TRIAL_ANALYZE_KIND,
        submitted_by=submitted_by,
        organization_id=organization_id,
        status=RunStatus.PENDING,
        environment=environment,
        harbor_job_config=config,
        estimated_usd=estimated_usd,
        max_attempts=3,
    )
    analysis = TrialAnalysis(
        job_id=job_id,
        source_trial_id=trial.trial_id,
        agent=agent,
        model=model,
    )
    session.add(job)
    await session.flush()
    session.add(analysis)
    await session.flush()
    return analysis


@dataclass(frozen=True)
class AnalysisReadiness:
    """Whether one principal can launch analysis of one trial, and with what.

    Separate from `TrialRead.can_analyze`, which proves only artifact retention.
    """

    artifact_available: bool
    agent: str
    model: str
    credential_required: bool
    runnable: bool
    blocked_code: BlockedCode | None
    blocked_reason: str | None
    credential_options: list[UserCredential] = field(default_factory=list)
    preselected_credential_id: UUID | None = None


def _credential_required(agent: str, source_job: JobSubmission | None) -> bool:
    """Whether `enqueue_trial_analysis` funds *agent* from a stored credential: not
    `nop`, and not a platform gateway route."""
    route = source_job.gateway_route if source_job is not None else None
    return not _is_zero_cost(agent) and (route is None or route.is_byok)


async def trial_analysis_readiness(
    session: AsyncSession,
    trial: Trial,
    *,
    user_id: str,
    gateway_available: bool = True,
    may_spend_owner_keys: bool = False,
) -> AnalysisReadiness:
    """Server-owned readiness (ticket 170); guidance, not authorization.

    `enqueue_trial_analysis` re-checks everything fresh under its own lock.
    """
    agent = trial.agent_name
    # The resolved model (191) is what the CLI actually ran; inherit it over
    # the requested alias so a re-analysis launches the same concrete model.
    model = trial.resolved_model_name or trial.model_name or ""
    source_job = await _source_job(session, trial)
    if not _artifact_available(trial, source_job):
        # Reports the trial's own agent and source job, not the retained target: this
        # check runs first, and enqueue refuses here before it chooses a credential.
        return AnalysisReadiness(
            artifact_available=False,
            agent=agent,
            model=model,
            credential_required=_credential_required(agent, source_job),
            runnable=False,
            blocked_code=BLOCKED_ARTIFACT_UNAVAILABLE,
            blocked_reason="the retained trial trajectory is unavailable",
        )
    assert source_job is not None
    agent, inherited_model, source_job = await _retained_analysis_target(
        session, trial, source_job, user_id=user_id
    )
    model = inherited_model or ""
    if not model:
        return AnalysisReadiness(
            artifact_available=True,
            agent=agent,
            model=model,
            credential_required=_credential_required(agent, source_job),
            runnable=False,
            blocked_code=BLOCKED_MODEL_UNKNOWN,
            blocked_reason=(
                "the retained trial has no recorded model; analysis cannot "
                "name an exact model to launch"
            ),
        )
    if _is_zero_cost(agent):
        return AnalysisReadiness(
            artifact_available=True,
            agent=agent,
            model=model,
            credential_required=_credential_required(agent, source_job),
            runnable=True,
            blocked_code=None,
            blocked_reason=None,
        )
    if source_job is not None and source_job.gateway_route is not None:
        route = source_job.gateway_route
        if not gateway_available:
            return AnalysisReadiness(
                artifact_available=True,
                agent=agent,
                model=model,
                credential_required=_credential_required(agent, source_job),
                runnable=False,
                blocked_code=BLOCKED_UNSUPPORTED_ROUTE,
                blocked_reason="The model gateway is unavailable.",
            )
        if not route.is_byok:
            from ge_api.services.owner_key_spend import (
                OWNER_KEYS_SPEND_REFUSAL,
                spends_owner_keys,
            )

            if not may_spend_owner_keys and spends_owner_keys(
                route.is_byok, route.entry_model, None
            ):
                return AnalysisReadiness(
                    artifact_available=True,
                    agent=agent,
                    model=model,
                    credential_required=_credential_required(agent, source_job),
                    runnable=False,
                    blocked_code=BLOCKED_UNSUPPORTED_ROUTE,
                    blocked_reason=OWNER_KEYS_SPEND_REFUSAL,
                )
            return AnalysisReadiness(
                artifact_available=True,
                agent=agent,
                model=model,
                credential_required=_credential_required(agent, source_job),
                runnable=True,
                blocked_code=None,
                blocked_reason=None,
            )
        candidates = [
            credential
            for credential in await list_credentials(
                session, user_id=user_id, include_revoked=True
            )
            if credential.provider == route.provider
            and credential.kind in GATEWAY_KINDS
        ]
        runnable_candidates = [
            c for c in candidates if credential_health(c) in RUNNABLE_HEALTH
        ]
        retained = next(
            (c for c in runnable_candidates if c.credential_id == route.credential_id),
            None,
        )
        gateway_preselected = retained or (
            runnable_candidates[0] if len(runnable_candidates) == 1 else None
        )
        return AnalysisReadiness(
            artifact_available=True,
            agent=agent,
            model=model,
            credential_required=_credential_required(agent, source_job),
            runnable=bool(runnable_candidates),
            blocked_code=None if runnable_candidates else BLOCKED_NO_CREDENTIAL,
            blocked_reason=None
            if runnable_candidates
            else "Register a runnable API key for this model's provider.",
            credential_options=runnable_candidates,
            preselected_credential_id=gateway_preselected.credential_id
            if gateway_preselected
            else None,
        )
    try:
        requirement, candidates = await candidate_credentials_for_agent(
            session, user_id=user_id, agent=agent, include_revoked=True
        )
    except CredentialUnusable as exc:
        return AnalysisReadiness(
            artifact_available=True,
            agent=agent,
            model=model,
            credential_required=_credential_required(agent, source_job),
            runnable=False,
            blocked_code=BLOCKED_UNSUPPORTED_ROUTE,
            blocked_reason=str(exc),
        )
    if requirement is None and agent not in SPENDLESS_AGENTS:
        return AnalysisReadiness(
            artifact_available=True,
            agent=agent,
            model=model,
            credential_required=_credential_required(agent, source_job),
            runnable=False,
            blocked_code=BLOCKED_UNSUPPORTED_ROUTE,
            blocked_reason=f"no credential can run agent {agent}",
        )
    runnable_candidates = [
        c for c in candidates if credential_health(c) in RUNNABLE_HEALTH
    ]
    if not runnable_candidates:
        if not candidates:
            reason = (
                "analysis requires one exact runnable credential; register"
                + (
                    f" a {requirement[0].value} credential"
                    if requirement is not None
                    else " a credential"
                )
                + " to continue"
            )
            code = BLOCKED_NO_CREDENTIAL
        else:
            newest = max(candidates, key=lambda c: c.created_at)
            health = credential_health(newest)
            reason = unusable_reason(newest, health)
            code = (
                BLOCKED_CREDENTIAL_EXPIRED
                if health in (CredentialHealth.EXPIRED, CredentialHealth.REVOKED)
                else BLOCKED_NO_CREDENTIAL
            )
        return AnalysisReadiness(
            artifact_available=True,
            agent=agent,
            model=model,
            credential_required=_credential_required(agent, source_job),
            runnable=False,
            blocked_code=code,
            blocked_reason=reason,
        )
    preselected: UUID | None = None
    source_credential_id = source_job.credential_for(CredentialRole.AGENT)
    if source_credential_id is not None and any(
        c.credential_id == source_credential_id for c in runnable_candidates
    ):
        preselected = source_credential_id
    elif len(runnable_candidates) == 1:
        preselected = runnable_candidates[0].credential_id
    return AnalysisReadiness(
        artifact_available=True,
        agent=agent,
        model=model,
        credential_required=_credential_required(agent, source_job),
        runnable=True,
        blocked_code=None,
        blocked_reason=None,
        credential_options=runnable_candidates,
        preselected_credential_id=preselected,
    )


async def prepare_trial_analysis(
    session: AsyncSession,
    job: JobSubmission,
    *,
    bundle_root: Path,
    task_bundle_root: Path | None = None,
    storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    before_recovery: Callable[[], Awaitable[None]] | None = None,
) -> Path | None:
    """Publish a scrubbed wrapper; only local execution keeps a materialized path."""
    import tempfile

    analysis_job_id = job.job_id
    analysis = await session.get(TrialAnalysis, analysis_job_id)
    if analysis is None:
        raise TrialAnalysisRefused("analysis job lost its source association")
    trial = await session.get(Trial, analysis.source_trial_id)
    if trial is None or trial.job_id is None:
        raise TrialAnalysisRefused("analysis source trial is unavailable")
    source_job = await _load_job(session, trial.job_id)
    if source_job is None or source_job.output_dir is None:
        raise TrialAnalysisRefused("analysis source job is unavailable")
    from ge_api.services.visibility import private_job

    if trial.owner_only or private_job(source_job):
        job.harbor_job_config = {**job.harbor_job_config, "owner_only": True}
    wrapper = resolve_task_path(
        wrapper_reference(f"analysis-{analysis_job_id}"), bundle_root
    )
    materialised_root = task_bundle_root or bundle_root
    if analysis.bundle_digest and storage is not None:
        job.harbor_job_config = {
            **job.harbor_job_config,
            "tasks": [{"path": task_reference(analysis.bundle_digest)}],
        }
        if job.environment not in REMOTE_PHASE_LANES:
            await materialise_bundle(storage, analysis.bundle_digest, materialised_root)
        return None if job.environment in REMOTE_PHASE_LANES else wrapper
    trial_id = trial.trial_id
    trial_name = trial.trial_name
    agent_name = trial.agent_name
    # What a start printed is the task author's to read, never an analyst's input.
    harbor_payload = {
        key: value
        for key, value in trial.harbor_payload.items()
        if key != START_REPORT_KEY
    }
    resolved = await resolve_job_trial(
        session,
        source_job,
        trial_id=trial_id,
        trial_name=trial_name,
        agent_name=agent_name,
        storage=storage,
        lane_output_storage=lane_output_storage,
        before_io=before_recovery,
    )
    if resolved is None:
        raise TrialAnalysisRefused("source trial artifacts are unavailable")
    names = ("agent/trajectory.json", "verifier/reward-details.json")

    def read_sources() -> dict[str, TrialArtifactContent | None] | None:
        """The analysis sources, read from the trial's tree. Blocking."""
        if not trial_present(resolved):
            return None
        return {name: read_artifact(resolved, name) for name in names}

    try:
        if resolved.tree is None and before_recovery is not None:
            await before_recovery()
        sources = await run_in_projection_slot(read_sources)
    finally:
        await resolved.aclose()
    if sources is None:
        raise TrialAnalysisRefused("source trial artifacts are unavailable")
    remote = job.environment in REMOTE_PHASE_LANES
    if remote and storage is None:
        raise TrialAnalysisRefused("remote analysis requires artifact storage")
    with ExitStack() as staging:
        if remote:
            bundle_root.mkdir(parents=True, exist_ok=True)
            scratch = staging.enter_context(
                tempfile.TemporaryDirectory(prefix="analysis-", dir=bundle_root)
            )
            wrapper = resolve_task_path(
                wrapper_reference(f"analysis-{analysis_job_id}"), Path(scratch)
            )

        def build_wrapper() -> str:
            """Scrub retained evidence, assemble the Harbor task, and hash its files."""
            snapshot = wrapper.parent / f"analysis-source-{analysis_job_id}"
            snapshot.mkdir(parents=True, exist_ok=True)
            (snapshot / "trial.log").write_text("retained scrubbed trial snapshot\n")
            (snapshot / "result.json").write_text(
                scrub(json.dumps(harbor_payload, ensure_ascii=False, indent=2))
            )
            for name, artifact in sources.items():
                if artifact is None:
                    continue
                target = snapshot / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(scrub(artifact.text))

            from harbor.analyze.analyzer import (
                DEFAULT_RUBRIC_PATH,
                PROMPTS_DIR,
                assemble_analyze_task,
            )
            from harbor.analyze.models import (
                build_analyze_response_model,
                load_rubric,
            )

            rubric = load_rubric(DEFAULT_RUBRIC_PATH)
            assemble_analyze_task(
                trial_dir=snapshot,
                task_dir=None,
                rubric=rubric,
                template=(PROMPTS_DIR / "analyze.txt").read_text(),
                output_schema=build_analyze_response_model(rubric).model_json_schema(),
                dest=wrapper,
            )
            return harbor_content_digest(wrapper)

        building = asyncio.create_task(asyncio.to_thread(build_wrapper))
        try:
            digest = await asyncio.shield(building)
        except asyncio.CancelledError as cancelled:
            while not building.done():
                try:
                    await asyncio.shield(building)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break
            with suppress(BaseException):
                building.result()
            raise cancelled
        analysis = await session.get(TrialAnalysis, analysis_job_id)
        if analysis is None:
            raise TrialAnalysisRefused("analysis job lost its source association")
        if analysis.wrapper_digest is None:
            analysis.wrapper_digest = digest
        elif analysis.wrapper_digest != digest:
            raise TrialAnalysisRefused(
                "analysis wrapper changed between launch attempts"
            )
        if storage is not None:
            stored = await storage.put_dir_layered(wrapper)
            analysis.bundle_digest = stored.digest
            job.harbor_job_config = {
                **job.harbor_job_config,
                "tasks": [{"path": task_reference(stored.digest)}],
            }
            if job.environment not in REMOTE_PHASE_LANES:
                await materialise_bundle(storage, stored.digest, materialised_root)
        await session.flush()
        return None if remote else wrapper


async def record_trial_analysis(
    session: AsyncSession,
    job_id: UUID,
    *,
    run_status: RunStatus,
    run_error: str | None,
    storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
) -> None:
    """Record an analysis job's result for its trial."""
    analysis = await session.get(TrialAnalysis, job_id)
    if analysis is None or analysis.result_recorded_at is not None:
        return
    if run_status is not RunStatus.SUCCEEDED:
        analysis.error = run_error or f"analysis job {run_status.value}"
        analysis.result_recorded_at = datetime.now(UTC)
        await session.flush()
        return
    trials = list(await session.scalars(sa.select(Trial).where(Trial.job_id == job_id)))
    if len(trials) != 1:
        analysis.error = (
            f"analysis result invalid: expected exactly one trial, got {len(trials)}"
        )
        analysis.result_recorded_at = datetime.now(UTC)
        await session.flush()
        return
    result_trial = trials[0]
    result_job = await _load_job(session, job_id)
    if result_job is None or result_job.output_dir is None:
        raise TrialAnalysisRefused("analysis job disappeared")
    resolved = await resolve_job_trial(
        session,
        result_job,
        trial_id=result_trial.trial_id,
        trial_name=result_trial.trial_name,
        agent_name=result_trial.agent_name,
        storage=storage,
        lane_output_storage=lane_output_storage,
    )
    if resolved is None:
        raise TrialAnalysisRefused("Analysis result storage is unavailable.")
    try:
        artifact = None
        for name in ("artifacts/analysis.json", "analysis.json"):
            artifact = await asyncio.to_thread(read_artifact, resolved, name)
            if artifact is not None:
                break
        report, error = parse_trial_analysis_report(artifact.text if artifact else None)
    finally:
        await resolved.aclose()
    if error is not None:
        analysis.error = error
        analysis.result_recorded_at = datetime.now(UTC)
        await session.flush()
        return
    analysis.analysis_trial_id = result_trial.trial_id
    analysis.report = report
    analysis.result_recorded_at = datetime.now(UTC)
    if storage is not None:
        try:
            analysis.report_digest = await _publish_analysis_markdown(analysis, storage)
        except Exception:  # noqa: BLE001 -- JSON is durable; report GET retries publication
            logger.exception("Markdown publication deferred for analysis %s", job_id)
    await session.flush()


def parse_trial_analysis_report(text: str | None) -> tuple[dict | None, str | None]:
    """Validate and scrub a report read from any execution lane."""
    if text is None:
        return None, "analysis result invalid: result artifact is missing"
    try:
        value = json.loads(scrub(text))
    except json.JSONDecodeError as exc:
        return None, f"analysis result invalid: malformed JSON: {exc.msg}"
    if not isinstance(value, dict):
        return None, "analysis result invalid: result is not an object"
    return value, None


def analysis_markdown(analysis: TrialAnalysis) -> str:
    """Render the retained public report without inventing analysis findings."""
    report = analysis.report or {}
    recorded = (
        analysis.result_recorded_at.isoformat()
        if analysis.result_recorded_at
        else "unknown"
    )
    lines = [
        "# Harbor analysis",
        "",
        f"- Trial: {analysis.source_trial_id}",
        f"- Analysis: {analysis.job_id}",
        f"- Started: {analysis.created_at.isoformat()}",
        f"- Recorded: {recorded}",
        f"- Harness: {analysis.agent}",
        f"- Model: {analysis.model}",
        "",
    ]
    if isinstance(report.get("summary"), str):
        lines.extend([report["summary"], ""])
    checks = report.get("checks")
    if isinstance(checks, dict):
        for name, check in checks.items():
            lines.extend([f"## {name.replace('_', ' ')}", ""])
            if isinstance(check, dict):
                for key, value in check.items():
                    text = (
                        value
                        if isinstance(value, str)
                        else json.dumps(value, ensure_ascii=False)
                    )
                    lines.extend(
                        [
                            f"{key.replace('_', ' ')}: {text}",
                            "",
                        ]
                    )
    for key, value in report.items():
        if key not in ("summary", "checks"):
            lines.extend(
                [f"## {key}", "", json.dumps(value, ensure_ascii=False, indent=2), ""]
            )
    return scrub("\n".join(lines))


async def retain_analysis_markdown(
    session: AsyncSession, analysis: TrialAnalysis, storage: ObjectStorage
) -> str:
    """Publish once and retain the digest in this analysis lifecycle transaction.
    Report formatting and retention use the same TrialAnalysis lifecycle.
    """
    if analysis.report_digest is None:
        analysis.report_digest = await _publish_analysis_markdown(analysis, storage)
        await session.flush()
    return analysis.report_digest


async def _publish_analysis_markdown(
    analysis: TrialAnalysis, storage: ObjectStorage
) -> str:
    """Publish report bytes without changing the database transaction."""
    stored = await storage.put_bytes(
        analysis_markdown(analysis).encode(), content_type="text/markdown"
    )
    return stored.digest
