from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    DraftQualityCheckRun,
    DraftRevision,
    DraftRevisionGateResult,
    JobCredential,
    JobSubmission,
    TaskDraft,
    Trial,
    TrialCriterionResult,
    TrialReward,
    ValidityGateRun,
)
from ge_api.services.bundles import harbor_content_digest, parse_bundle
from ge_api.services.gate import (
    GATE_KIND,
    GateEnqueueResult,
    GateRunRefused,
    _locked_run_subject,
    _read_rungs,
    _record_passing_gate_history,
    materialise_bundle,
)
from ge_api.services.quality import assemble_quality_check_task, load_quality_definition
from ge_core.models.credential import CredentialRole
from ge_core.models.task import GateError, GateRung
from ge_core.ports.meter import CostMeter, enforce_ceiling
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

VALID_OUTCOMES = {"pass", "fail", "not_applicable"}


def _quality_job_config(wrapper: Path, *, agent: str, model: str) -> dict[str, Any]:
    return {
        "n_attempts": 1,
        "agents": [{"name": agent, "model_name": model}],
        "tasks": [{"path": str(wrapper)}],
    }


async def enqueue_draft_quality_check(
    session: AsyncSession,
    oracle_run: ValidityGateRun,
    oracle_job: JobSubmission,
    *,
    meter: CostMeter,
) -> GateEnqueueResult:
    if oracle_run.draft_revision_id is None or oracle_run.rung is not GateRung.ORACLE:
        raise GateRunRefused("quality checks require an exact draft oracle run")
    existing = await session.scalar(
        sa.select(DraftQualityCheckRun).where(
            DraftQualityCheckRun.predecessor_oracle_job_id == oracle_run.job_id
        )
    )
    if existing is not None:
        job = await session.get(JobSubmission, existing.job_id)
        if job is None:
            raise GateRunRefused("quality check lost its durable job")
        return GateEnqueueResult(job=job, created=False)

    credential_id = oracle_job.credential_for(CredentialRole.AGENT)
    if credential_id is None or oracle_job.submitted_by is None:
        raise GateRunRefused("draft quality check has no verified agent credential")
    if oracle_run.quality_estimated_usd is None:
        raise GateRunRefused("legacy draft gate must be re-run for quality checking")
    quality_estimate = oracle_run.quality_estimated_usd
    await enforce_ceiling(
        meter,
        user_id=oracle_job.submitted_by,
        estimated_usd=quality_estimate,
    )
    definition = load_quality_definition()
    job_id = uuid4()
    bundle_root = Path(oracle_job.harbor_job_config["tasks"][0]["path"]).parent
    wrapper = bundle_root / f"quality-{job_id}"
    job = JobSubmission(
        job_id=job_id,
        credentials=[
            JobCredential(role=CredentialRole.AGENT, credential_id=credential_id)
        ],
        kind=GATE_KIND,
        submitted_by=oracle_job.submitted_by,
        status=RunStatus.PENDING,
        environment=oracle_job.environment,
        harbor_job_config=_quality_job_config(
            wrapper, agent=definition.agent, model=definition.model
        ),
        estimated_usd=quality_estimate,
        max_attempts=oracle_job.max_attempts,
    )
    session.add(job)
    await session.flush()
    session.add(
        DraftQualityCheckRun(
            job_id=job_id,
            revision_id=oracle_run.draft_revision_id,
            digest=oracle_run.digest,
            predecessor_oracle_job_id=oracle_run.job_id,
            harbor_version=definition.harbor_version,
            agent=definition.agent,
            model=definition.model,
            rubric_digest=definition.rubric_digest,
            prompt_digest=definition.prompt_digest,
            output_digest=definition.output_digest,
        )
    )
    await session.flush()
    return GateEnqueueResult(job=job, created=True)


async def prepare_draft_quality_check(
    session: AsyncSession, job: JobSubmission, *, storage: ObjectStorage
) -> Path:
    quality = await session.get(DraftQualityCheckRun, job.job_id)
    if quality is None:
        raise GateRunRefused(f"job {job.job_id} has no quality association")
    revision = await session.get(DraftRevision, quality.revision_id)
    if revision is None or revision.harbor_digest != quality.digest:
        raise GateRunRefused("quality check revision identity changed")
    draft = await session.get(TaskDraft, revision.draft_id)
    if draft is None:
        raise GateRunRefused("quality check revision lost its draft")

    wrapper = Path(job.harbor_job_config["tasks"][0]["path"])
    source = await materialise_bundle(
        storage, revision.manifest_digest, wrapper.parent / "revisions"
    )
    if harbor_content_digest(source) != quality.digest:
        raise GateRunRefused("quality check materialised digest changed")
    metadata = parse_bundle(source)
    if (metadata.org, metadata.name) != (draft.org, draft.name):
        raise GateRunRefused("quality check materialised task identity changed")
    definition = assemble_quality_check_task(source, wrapper)
    if (
        definition.harbor_version != quality.harbor_version
        or definition.agent != quality.agent
        or definition.model != quality.model
        or definition.rubric_digest != quality.rubric_digest
        or definition.prompt_digest != quality.prompt_digest
        or definition.output_digest != quality.output_digest
    ):
        raise GateRunRefused("quality evaluator definition changed after enqueue")
    wrapper_digest = harbor_content_digest(wrapper)
    if quality.wrapper_digest is None:
        quality.wrapper_digest = wrapper_digest
    elif quality.wrapper_digest != wrapper_digest:
        raise GateRunRefused("quality wrapper changed between launch attempts")
    await session.flush()
    return wrapper


async def _quality_evidence(
    session: AsyncSession, quality: DraftQualityCheckRun
) -> tuple[Trial, bool]:
    trials = list(
        await session.scalars(sa.select(Trial).where(Trial.job_id == quality.job_id))
    )
    if len(trials) != 1:
        raise GateRunRefused("quality check must produce exactly one trial")
    trial = trials[0]
    if (
        quality.wrapper_digest is None
        or trial.task_digest != quality.wrapper_digest
        or trial.agent_name != quality.agent
        or trial.model_name != quality.model
        or trial.exception_type is not None
    ):
        raise GateRunRefused("quality trial identity or outcome is invalid")
    rewards = {
        row.dimension: row
        for row in await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
        )
    }
    if set(rewards) != {"reward", "quality"}:
        raise GateRunRefused("quality trial has an invalid reward set")
    structural, aggregate = rewards["reward"], rewards["quality"]
    if (
        structural.status != "scored"
        or structural.value != 1.0
        or aggregate.status != "scored"
        or aggregate.value not in (0.0, 1.0)
    ):
        raise GateRunRefused("quality trial did not produce valid numeric evidence")

    definition = load_quality_definition()
    rows = list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id,
                TrialCriterionResult.dimension == "quality",
            )
        )
    )
    if {row.criterion_id for row in rows} != set(definition.criteria) or len(
        rows
    ) != len(definition.criteria):
        raise GateRunRefused("quality trial has an invalid criterion set")
    failed = False
    for row in rows:
        if row.status != "scored" or row.raw not in VALID_OUTCOMES:
            raise GateRunRefused("quality criterion is not a scored Harbor outcome")
        expected = 0.0 if row.raw == "fail" else 1.0
        if row.score != expected or row.passed != (expected == 1.0):
            raise GateRunRefused("quality criterion score disagrees with its outcome")
        failed = failed or expected == 0.0
    if aggregate.value != (0.0 if failed else 1.0):
        raise GateRunRefused("quality aggregate disagrees with criterion evidence")
    return trial, not failed


async def record_draft_quality_result(
    session: AsyncSession,
    job_id: UUID,
    *,
    run_status: RunStatus,
    run_error: str | None = None,
) -> DraftRevisionGateResult | None:
    quality = await session.get(DraftQualityCheckRun, job_id)
    if quality is None:
        return None
    oracle_run = await session.get(ValidityGateRun, quality.predecessor_oracle_job_id)
    if oracle_run is None:
        raise GateRunRefused("quality check lost its oracle predecessor")
    subject = await _locked_run_subject(session, oracle_run)
    quality = await session.scalar(
        sa.select(DraftQualityCheckRun)
        .where(DraftQualityCheckRun.job_id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if quality is None:
        raise GateRunRefused("quality check lost its durable association")
    if (
        subject.draft_revision_id != quality.revision_id
        or subject.digest != quality.digest
    ):
        raise GateRunRefused("quality check no longer matches its draft oracle")
    gate = await session.get(DraftRevisionGateResult, quality.revision_id)
    if quality.result_recorded_at is not None:
        return gate
    if gate is None:
        raise GateRunRefused("quality check has no seeded gate projection")

    trial: Trial | None = None
    passed = False
    gate_error: GateError | None = None
    detail: str | None = None
    try:
        if run_status is not RunStatus.SUCCEEDED:
            raise GateRunRefused(run_error or f"quality job {run_status.value}")
        trial, passed = await _quality_evidence(session, quality)
    except GateRunRefused as exc:
        gate_error = GateError.HARNESS_ERROR
        detail = f"quality check invalid: {exc}"[:2000]

    gate.quality_check_job_id = quality.job_id
    gate.quality_check_passed = passed
    gate.gate_error = gate_error
    gate.gate_error_detail = detail
    gate.evidence_history_id = None
    gate.checked_at = (
        trial.finished_at
        if trial is not None and trial.finished_at is not None
        else datetime.now(UTC)
    )
    await session.flush()
    await session.refresh(gate)
    if passed:
        oracle_rungs, _ = await _read_rungs(session, oracle_run.job_id)
        history_id = await _record_passing_gate_history(
            session, gate, oracle_run, oracle_rungs
        )
        if history_id is None:
            raise GateRunRefused("passing quality result did not seal gate history")
        gate.evidence_history_id = history_id
        quality.evidence_history_id = history_id
    quality.trial_id = trial.trial_id if trial is not None else None
    quality.result_recorded_at = datetime.now(UTC)
    await session.flush()
    return gate
