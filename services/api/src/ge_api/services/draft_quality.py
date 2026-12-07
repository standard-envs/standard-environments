"""The check rung: Harbor's `analyze` phase (a), run as a gate child.

`harbor.analyze.checker` wraps the bundle under review in an ephemeral task,
points an agent at it, and validates a structured quality result against the
pinned rubric. `services/quality.py` owns that wrapper; this module owns the
bookkeeping around running it -- enqueue behind a clean oracle, prepare the
wrapper on disk, and record what came back.

**One machinery, two subjects** (ticket 135). It shipped for draft revisions
and the module name is historical: a draft revision and an immutable task are
both just a bundle to check, so the subject is resolved once (`_QualitySubject`)
and everything downstream is shared. Only the gate projection differs, because
`draft_revision_gate_results` carries a `quality_check_job_id` column and
`validity_gate_results` does not -- for a task the durable association lives
here, on the check run's own `task_id`.
"""

from __future__ import annotations

from dataclasses import dataclass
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
    Task,
    TaskDraft,
    Trial,
    TrialCriterionResult,
    TrialReward,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.services.bundles import harbor_content_digest, parse_bundle_off_loop
from ge_api.services.gate import (
    GATE_KIND,
    GateEnqueueResult,
    GateProjection,
    GateRunRefused,
    _locked_run_subject,
    _read_rungs,
    _record_passing_gate_history,
    materialise_bundle,
)
from ge_api.services.launch_organization import retry_organization
from ge_api.services.quality import assemble_quality_check_task, load_quality_definition
from ge_core.bundle import resolve_task_path, task_reference_digest, wrapper_reference
from ge_core.models.credential import CredentialRole
from ge_core.models.task import GateError, GateRung
from ge_core.ports.meter import CostMeter, enforce_ceiling
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

VALID_OUTCOMES = {"pass", "fail", "not_applicable"}


def _quality_job_config(wrapper: str, *, agent: str, model: str) -> dict[str, Any]:
    """The check's Harbor config; *wrapper* is a `local:` reference built at claim."""
    return {
        "n_attempts": 1,
        "agents": [{"name": agent, "model_name": model}],
        "tasks": [{"path": wrapper}],
    }


@dataclass(frozen=True, slots=True)
class _QualitySubject:
    """The one bundle a check run is aimed at, whichever kind it is."""

    task_id: UUID | None
    revision_id: UUID | None
    #: Where the bundle bytes live in the object store. A draft revision
    #: addresses them by manifest; a task by archive digest. Both are content
    #: addresses, so `materialise_bundle` needs nothing else.
    storage_digest: str
    org: str
    name: str


async def _quality_subject(
    session: AsyncSession, quality: DraftQualityCheckRun
) -> _QualitySubject:
    """Resolve and re-verify the subject a stored check run named."""
    if quality.task_id is not None:
        task = await session.get(Task, quality.task_id)
        if task is None or task.digest != quality.digest or not task.archive_digest:
            raise GateRunRefused("quality check task identity changed")
        # A fork Update may since have stored the task's modes onto another manifest;
        # the check reads the one its oracle rung pinned.
        oracle = await session.get(JobSubmission, quality.predecessor_oracle_job_id)
        pinned = oracle and task_reference_digest(
            oracle.harbor_job_config["tasks"][0]["path"]
        )
        return _QualitySubject(
            task_id=task.task_id,
            revision_id=None,
            storage_digest=pinned or task.archive_digest,
            org=task.org,
            name=task.name,
        )
    revision = await session.get(DraftRevision, quality.revision_id)
    if revision is None or revision.harbor_digest != quality.digest:
        raise GateRunRefused("quality check revision identity changed")
    draft = await session.get(TaskDraft, revision.draft_id)
    if draft is None:
        raise GateRunRefused("quality check revision lost its draft")
    return _QualitySubject(
        task_id=None,
        revision_id=revision.revision_id,
        storage_digest=revision.manifest_digest,
        org=draft.org,
        name=draft.name,
    )


async def enqueue_draft_quality_check(
    session: AsyncSession,
    oracle_run: ValidityGateRun,
    oracle_job: JobSubmission,
    *,
    meter: CostMeter,
) -> GateEnqueueResult:
    """Queue the check rung behind an oracle that scored a clean 1.0.

    Third rung, and the second paid one: `harbor.analyze.checker` runs a real
    agent against a copy of the bundle. It is therefore queued exactly where
    oracle is -- behind evidence that the rung before it answered cleanly --
    and it re-checks the ceiling against its own estimate, because minutes
    have passed since the ladder was priced.
    """
    if oracle_run.rung is not GateRung.ORACLE:
        raise GateRunRefused("quality checks require an exact oracle run")
    if (oracle_run.task_id is None) == (oracle_run.draft_revision_id is None):
        raise GateRunRefused("quality checks require exactly one gate subject")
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

    credential_id = oracle_run.quality_credential_id or oracle_job.credential_for(
        CredentialRole.AGENT
    )
    if credential_id is None or oracle_job.submitted_by is None:
        raise GateRunRefused("quality check has no verified agent credential")
    if oracle_run.quality_estimated_usd is None:
        raise GateRunRefused("legacy gate must be re-run for quality checking")
    quality_estimate = oracle_run.quality_estimated_usd
    await enforce_ceiling(
        meter,
        user_id=oracle_job.submitted_by,
        estimated_usd=quality_estimate,
    )
    definition = load_quality_definition()
    job_id = uuid4()
    wrapper = wrapper_reference(f"quality-{job_id}")
    job = JobSubmission(
        job_id=job_id,
        credentials=[
            JobCredential(role=CredentialRole.AGENT, credential_id=credential_id)
        ],
        kind=GATE_KIND,
        submitted_by=oracle_job.submitted_by,
        organization_id=await retry_organization(
            session, oracle_job, oracle_job.submitted_by
        ),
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
            task_id=oracle_run.task_id,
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
    session: AsyncSession,
    job: JobSubmission,
    *,
    storage: ObjectStorage,
    bundle_root: Path,
) -> Path:
    """Assemble the check's wrapper task under this host's *bundle_root* at claim
    and return it; refuses when the source or evaluator moved since enqueue."""
    quality = await session.get(DraftQualityCheckRun, job.job_id)
    if quality is None:
        raise GateRunRefused(f"job {job.job_id} has no quality association")
    subject = await _quality_subject(session, quality)

    wrapper = resolve_task_path(job.harbor_job_config["tasks"][0]["path"], bundle_root)
    source = await materialise_bundle(
        storage, subject.storage_digest, wrapper.parent / "revisions"
    )
    if harbor_content_digest(source) != quality.digest:
        raise GateRunRefused("quality check materialised digest changed")
    metadata = await parse_bundle_off_loop(source)
    if (metadata.org, metadata.name) != (subject.org, subject.name):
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
) -> GateProjection | None:
    """Write what the check rung proved, for a draft revision or a task.

    Returns None when the job is not a check run, which is how
    `record_gate_result` dispatches.
    """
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
        or subject.task_id != quality.task_id
        or subject.digest != quality.digest
    ):
        raise GateRunRefused("quality check no longer matches its oracle")
    gate: GateProjection | None = (
        await session.get(ValidityGateResult, quality.task_id)
        if quality.task_id is not None
        else await session.get(DraftRevisionGateResult, quality.revision_id)
    )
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

    # `draft_revision_gate_results` carries the association column and a check
    # constraint that a pass names its job; `validity_gate_results` does not,
    # so for a task the durable link is the check run's own `task_id` plus the
    # sealed history below.
    if isinstance(gate, DraftRevisionGateResult):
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
