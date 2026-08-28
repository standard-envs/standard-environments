"""Durable Harbor ``analyze`` runs over retained trial trajectories."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobCredential,
    JobSubmission,
    Trial,
    TrialAnalysis,
)
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
    select_credentials_for_job,
)
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    read_artifact,
)
from ge_core.models.credential import CredentialProvider, CredentialRole
from ge_core.ports.runner import RunStatus
from ge_core.scrubber import scrub

TRIAL_ANALYZE_KIND = "trial_analyze"


class TrialAnalysisRefused(RuntimeError):
    pass


def _config(wrapper: Path, *, agent: str, model: str) -> dict:
    return {
        "n_attempts": 1,
        "agents": [{"name": agent, "model_name": model}],
        "tasks": [{"path": str(wrapper)}],
    }


async def enqueue_trial_analysis(
    session: AsyncSession,
    trial: Trial,
    *,
    agent: str,
    model: str,
    credential_id: UUID | None,
    submitted_by: str,
    bundle_root: Path,
    environment: str,
) -> TrialAnalysis:
    if trial.finished_at is None:
        raise TrialAnalysisRefused("only completed trials can be analyzed")
    if trial.job_id is None:
        raise TrialAnalysisRefused("source trial artifacts are not retained")
    source_job = await session.get(JobSubmission, trial.job_id)
    if source_job is None or source_job.output_dir is None:
        raise TrialAnalysisRefused("source trial artifacts are not retained")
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
        if active.agent != agent or active.model != model:
            raise TrialAnalysisRefused(
                f"active analysis {active.job_id} uses a different agent or model"
            )
        return active

    credentials = []
    if agent != "nop":
        if credential_id is None and agent == trial.agent_name:
            credential_id = source_job.credential_for(CredentialRole.AGENT)
        try:
            selected = await select_credentials_for_job(
                session,
                user_id=submitted_by,
                agents=[agent],
                agent_credential_id=credential_id,
                judge_credential_id=None,
            )
        except (
            CredentialForbidden,
            CredentialNotFound,
            CredentialRolesConflict,
            CredentialSelectionAmbiguous,
            CredentialUnusable,
        ) as exc:
            raise TrialAnalysisRefused(str(exc)) from exc
        credential = selected.get(CredentialRole.AGENT)
        if credential is None:
            raise TrialAnalysisRefused(
                "analysis requires one exact runnable credential"
            )
        if credential.provider is CredentialProvider.OPENROUTER:
            raise TrialAnalysisRefused(
                "completed-trial Analyze does not yet support OpenRouter model routes"
            )
        credentials.append(
            JobCredential(
                role=CredentialRole.AGENT, credential_id=credential.credential_id
            )
        )
    job_id = uuid4()
    wrapper = bundle_root / f"analysis-{job_id}"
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


def _resolved_source(trial: Trial, source_job: JobSubmission) -> ResolvedTrialArtifacts:
    from ge_core.live_trajectory import safe_trial_directory

    if source_job.output_dir is None:
        raise TrialAnalysisRefused("source trial artifacts are not retained")
    trial_dir = safe_trial_directory(Path(source_job.output_dir), trial.trial_name)
    return ResolvedTrialArtifacts(
        trial_id=trial.trial_id,
        trial_dir=trial_dir,
        job_dir=Path(source_job.output_dir).resolve().parent.parent,
        agent_name=trial.agent_name,
    )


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


async def prepare_trial_analysis(session: AsyncSession, job: JobSubmission) -> Path:
    """Build Harbor's wrapper from a bounded, scrubbed trial snapshot."""
    analysis = await session.get(TrialAnalysis, job.job_id)
    if analysis is None:
        raise TrialAnalysisRefused("analysis job lost its source association")
    trial = await session.get(Trial, analysis.source_trial_id)
    if trial is None or trial.job_id is None:
        raise TrialAnalysisRefused("analysis source trial is unavailable")
    source_job = await session.get(JobSubmission, trial.job_id)
    if source_job is None:
        raise TrialAnalysisRefused("analysis source job is unavailable")
    resolved = _resolved_source(trial, source_job)

    wrapper = Path(job.harbor_job_config["tasks"][0]["path"])
    snapshot = wrapper.parent / f"analysis-source-{job.job_id}"
    snapshot.mkdir(parents=True, exist_ok=True)
    (snapshot / "trial.log").write_text("retained scrubbed trial snapshot\n")
    (snapshot / "result.json").write_text(
        scrub(json.dumps(trial.harbor_payload, ensure_ascii=False, indent=2))
    )
    for name in ("agent/trajectory.json", "verifier/reward-details.json"):
        artifact = read_artifact(resolved, name)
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
    result_job = await session.get(JobSubmission, job_id)
    if result_job is None:
        raise TrialAnalysisRefused("analysis job disappeared")
    trial_dir = _resolved_source(result_trial, result_job).trial_dir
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
