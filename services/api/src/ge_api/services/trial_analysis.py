"""Durable Harbor ``analyze`` runs over retained trial trajectories."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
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
    read_credential,
    select_credentials_for_job,
    unusable_reason,
)
from ge_api.services.run_outputs import LaneOutputStorage
from ge_api.services.trial_artifacts import (
    TrialArtifactContent,
    read_artifact,
    resolve_job_trial,
    trial_present,
)
from ge_core.bundle import resolve_task_path, wrapper_reference
from ge_core.lanes import REMOTE_PHASE_LANES
from ge_core.live_trajectory import safe_trial_directory
from ge_core.models.credential import RUNNABLE_HEALTH, CredentialHealth, CredentialRole
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import scrub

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


async def _resolve_analysis_credential(
    session: AsyncSession,
    *,
    agent: str,
    trial: Trial,
    source_job: JobSubmission,
    credential_id: UUID | None,
    submitted_by: str,
) -> UUID | None:
    """The one credential id this analysis will use (None for `nop`), resolved
    once before the duplicate check so launch and comparison cannot disagree."""
    if agent == "nop":
        return None
    if credential_id is None and agent == trial.agent_name:
        credential_id = source_job.credential_for(CredentialRole.AGENT)
    return await resolve_agent_credential(
        session, agent=agent, credential_id=credential_id, user_id=submitted_by
    )


async def resolve_agent_credential(
    session: AsyncSession, *, agent: str, credential_id: UUID | None, user_id: str
) -> UUID:
    """The one runnable credential *user_id* runs *agent* with, or a refusal carrying
    the blocked code a launch control shows; shared by every analysis launch."""
    try:
        selected = await select_credentials_for_job(
            session,
            user_id=user_id,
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
                    session, credential_id=credential_id, user_id=user_id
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


async def enqueue_trial_analysis(
    session: AsyncSession,
    trial: Trial,
    *,
    agent: str,
    model: str,
    credential_id: UUID | None,
    submitted_by: str,
    environment: str,
) -> TrialAnalysis:
    """Queue an analysis job for *trial* on *agent* and *model*."""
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
    # Resolved before the duplicate check: the implicit pick (source borrow or
    # the launch path's own default) must be what is actually compared below.
    resolved_credential_id = await _resolve_analysis_credential(
        session,
        agent=agent,
        trial=trial,
        source_job=source_job,
        credential_id=credential_id,
        submitted_by=submitted_by,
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
        if active.agent != agent or active.model != model:
            raise TrialAnalysisRefused(
                f"active analysis {active.job_id} uses a different agent or model"
            )
        active_job = await _load_job(session, active.job_id)
        active_credential_id = (
            active_job.credential_for(CredentialRole.AGENT)
            if active_job is not None
            else None
        )
        # `!=` alone: credentialless vs credentialed is a different target too,
        # not a case to skip because one side happens to be None.
        if resolved_credential_id != active_credential_id:
            raise TrialAnalysisRefused(
                f"active analysis {active.job_id} uses a different credential"
            )
        return active

    credentials = (
        [JobCredential(role=CredentialRole.AGENT, credential_id=resolved_credential_id)]
        if resolved_credential_id is not None
        else []
    )
    job_id = uuid4()
    wrapper = wrapper_reference(f"analysis-{job_id}")
    job = JobSubmission(
        job_id=job_id,
        credentials=credentials,
        kind=TRIAL_ANALYZE_KIND,
        submitted_by=submitted_by,
        status=RunStatus.PENDING,
        environment=environment,
        harbor_job_config=_config(wrapper, agent=agent, model=model),
        estimated_usd=None,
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


async def trial_analysis_readiness(
    session: AsyncSession, trial: Trial, *, user_id: str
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
        return AnalysisReadiness(
            artifact_available=False,
            agent=agent,
            model=model,
            credential_required=agent not in SPENDLESS_AGENTS and agent != "nop",
            runnable=False,
            blocked_code=BLOCKED_ARTIFACT_UNAVAILABLE,
            blocked_reason="the retained trial trajectory is unavailable",
        )
    if not model:
        return AnalysisReadiness(
            artifact_available=True,
            agent=agent,
            model=model,
            credential_required=agent not in SPENDLESS_AGENTS and agent != "nop",
            runnable=False,
            blocked_code=BLOCKED_MODEL_UNKNOWN,
            blocked_reason=(
                "the retained trial has no recorded model; analysis cannot "
                "name an exact model to launch"
            ),
        )
    if agent == "nop":
        return AnalysisReadiness(
            artifact_available=True,
            agent=agent,
            model=model,
            credential_required=False,
            runnable=True,
            blocked_code=None,
            blocked_reason=None,
        )
    if source_job is not None and source_job.gateway_route is not None:
        return AnalysisReadiness(
            artifact_available=True,
            agent=agent,
            model=model,
            credential_required=True,
            runnable=False,
            blocked_code=BLOCKED_UNSUPPORTED_ROUTE,
            blocked_reason=(
                "the source trial ran through the platform gateway route; "
                "completed-trial Analyze does not yet support re-analyzing "
                "a gateway-routed trial"
            ),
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
            credential_required=True,
            runnable=False,
            blocked_code=BLOCKED_UNSUPPORTED_ROUTE,
            blocked_reason=str(exc),
        )
    if requirement is None and agent not in SPENDLESS_AGENTS:
        return AnalysisReadiness(
            artifact_available=True,
            agent=agent,
            model=model,
            credential_required=True,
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
            credential_required=True,
            runnable=False,
            blocked_code=code,
            blocked_reason=reason,
        )
    preselected: UUID | None = None
    source_credential_id = (
        source_job.credential_for(CredentialRole.AGENT)
        if source_job is not None and agent == trial.agent_name
        else None
    )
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
        credential_required=True,
        runnable=True,
        blocked_code=None,
        blocked_reason=None,
        credential_options=runnable_candidates,
        preselected_credential_id=preselected,
    )


def _local_trial_dir(output_dir: Path, trial_name: str) -> Path:
    """The analysis job's own trial directory on this host, or a refusal."""
    try:
        trial_dir = safe_trial_directory(output_dir, trial_name)
    except ValueError as exc:
        raise TrialAnalysisRefused("source trial artifacts are unavailable") from exc
    if not trial_dir.is_dir():
        raise TrialAnalysisRefused("source trial artifacts are unavailable")
    return trial_dir


def read_trial_analysis_report(
    paths: Sequence[Path],
) -> tuple[dict | None, str | None]:
    """Read and scrub the first retained analysis report in authority order."""
    result_path = next((path for path in paths if path.is_file()), None)
    if result_path is None:
        return None, "analysis result invalid: result artifact is missing"
    try:
        value = json.loads(scrub(result_path.read_text()))
    except (OSError, json.JSONDecodeError) as exc:
        detail = exc.msg if isinstance(exc, json.JSONDecodeError) else "unreadable file"
        return None, f"analysis result invalid: malformed JSON: {detail}"
    if not isinstance(value, dict):
        return None, "analysis result invalid: result is not an object"
    return value, None


async def prepare_trial_analysis(
    session: AsyncSession,
    job: JobSubmission,
    *,
    bundle_root: Path,
    storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    before_recovery: Callable[[], Awaitable[None]] | None = None,
) -> Path:
    """Build Harbor's wrapper under this host's *bundle_root* from a bounded,
    scrubbed trial snapshot."""
    if job.environment in REMOTE_PHASE_LANES:
        raise TrialAnalysisRefused(
            f"trial analysis runs on a local lane, not {job.environment}"
        )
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
    wrapper = resolve_task_path(job.harbor_job_config["tasks"][0]["path"], bundle_root)
    trial_id = trial.trial_id
    trial_name = trial.trial_name
    agent_name = trial.agent_name
    harbor_payload = trial.harbor_payload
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
        sources = await asyncio.to_thread(read_sources)
    finally:
        await resolved.aclose()
    if sources is None:
        raise TrialAnalysisRefused("source trial artifacts are unavailable")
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
    digest = harbor_content_digest(wrapper)
    analysis = await session.get(TrialAnalysis, analysis_job_id)
    if analysis is None:
        raise TrialAnalysisRefused("analysis job lost its source association")
    if analysis.wrapper_digest is None:
        analysis.wrapper_digest = digest
    elif analysis.wrapper_digest != digest:
        raise TrialAnalysisRefused("analysis wrapper changed between launch attempts")
    await session.flush()
    return wrapper


async def record_trial_analysis(
    session: AsyncSession,
    job_id: UUID,
    *,
    run_status: RunStatus,
    run_error: str | None,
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
    try:
        trial_dir = _local_trial_dir(
            Path(result_job.output_dir), result_trial.trial_name
        )
    except TrialAnalysisRefused:
        analysis.error = "analysis result invalid: result artifact is missing"
        analysis.result_recorded_at = datetime.now(UTC)
        await session.flush()
        return
    candidates = (
        trial_dir / "artifacts" / "analysis.json",
        trial_dir / "analysis.json",
    )
    report, error = read_trial_analysis_report(candidates)
    if error is not None:
        analysis.error = error
        analysis.result_recorded_at = datetime.now(UTC)
        await session.flush()
        return
    analysis.analysis_trial_id = result_trial.trial_id
    analysis.report = report
    analysis.result_recorded_at = datetime.now(UTC)
    await session.flush()
