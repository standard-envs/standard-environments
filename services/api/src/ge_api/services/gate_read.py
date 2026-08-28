"""Read one validity gate as lifecycle facts plus retained analyze evidence."""

from __future__ import annotations

from typing import cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    DraftQualityCheckRun,
    JobSubmission,
    TrialCriterionResult,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.schemas import (
    AnalyzeCriterionRead,
    AnalyzeOutcome,
    AnalyzeReportRead,
    GateRungStatus,
    ValidityGateRead,
    ValidityGateRungRead,
)
from ge_core.models.task import RUNG_TARGETS, GateRung
from ge_core.ports.runner import RunStatus


def _active_status(job: JobSubmission) -> GateRungStatus:
    if job.status is RunStatus.PENDING:
        return "pending"
    if job.status is RunStatus.RUNNING:
        return "running"
    return "void"


def _scored_rung_status(
    run: ValidityGateRun,
    job: JobSubmission,
    gate: ValidityGateResult,
) -> GateRungStatus:
    if run.result_recorded_at is None:
        return _active_status(job)
    assert run.rung is not None
    reward = gate.nop_reward if run.rung is GateRung.NOP else gate.oracle_reward
    exceptions = (
        gate.nop_exceptions if run.rung is GateRung.NOP else gate.oracle_exceptions
    )
    if reward is None or (exceptions or 0) > 0:
        return "void"
    return "pass" if reward == RUNG_TARGETS[run.rung] else "fail"


async def read_task_validity_gate(
    session: AsyncSession, task_id: UUID
) -> ValidityGateRead | None:
    """Return the task gate through the one public read interface.

    The projection row owns aggregate gate facts. Durable gate/check run rows
    own lifecycle and trial identity, so callers never infer "running" from
    nullable rewards or reconstruct an Analyze report from private artifacts.
    """
    gate = await session.get(ValidityGateResult, task_id)
    if gate is None:
        return None
    read = ValidityGateRead.model_validate(gate)

    rung_rows = (
        await session.execute(
            sa.select(ValidityGateRun, JobSubmission)
            .join(JobSubmission, JobSubmission.job_id == ValidityGateRun.job_id)
            .where(
                ValidityGateRun.task_id == task_id,
                ValidityGateRun.rung.in_((GateRung.NOP, GateRung.ORACLE)),
            )
            .order_by(
                ValidityGateRun.requested_at.desc(),
                ValidityGateRun.job_id.desc(),
            )
        )
    ).all()
    latest: dict[GateRung, tuple[ValidityGateRun, JobSubmission]] = {}
    for run, job in rung_rows:
        if run.rung is not None:
            latest.setdefault(run.rung, (run, job))

    rungs: list[ValidityGateRungRead] = []
    for rung in (GateRung.NOP, GateRung.ORACLE):
        pair = latest.get(rung)
        if pair is None:
            rungs.append(
                ValidityGateRungRead(
                    rung="nop" if rung is GateRung.NOP else "oracle",
                    status="not_run",
                )
            )
            continue
        run, job = pair
        rungs.append(
            ValidityGateRungRead(
                rung="nop" if rung is GateRung.NOP else "oracle",
                status=_scored_rung_status(run, job, gate),
                job_id=job.job_id,
            )
        )

    quality_row = (
        await session.execute(
            sa.select(DraftQualityCheckRun, JobSubmission)
            .join(JobSubmission, JobSubmission.job_id == DraftQualityCheckRun.job_id)
            .where(DraftQualityCheckRun.task_id == task_id)
            .order_by(
                JobSubmission.submitted_at.desc(),
                JobSubmission.job_id.desc(),
            )
            .limit(1)
        )
    ).one_or_none()
    if quality_row is None:
        rungs.append(ValidityGateRungRead(rung="check", status="not_run"))
        read.rungs = rungs
        return read

    quality, quality_job = quality_row
    if quality.result_recorded_at is None:
        quality_status = _active_status(quality_job)
    elif quality.trial_id is None:
        quality_status = "void"
    else:
        quality_status = "pass" if gate.quality_check_passed else "fail"
    rungs.append(
        ValidityGateRungRead(
            rung="check",
            status=quality_status,
            job_id=quality.job_id,
            trial_id=quality.trial_id,
        )
    )
    read.rungs = rungs

    if quality.trial_id is not None and quality.result_recorded_at is not None:
        criteria = list(
            await session.scalars(
                sa.select(TrialCriterionResult)
                .where(
                    TrialCriterionResult.trial_id == quality.trial_id,
                    TrialCriterionResult.dimension == "quality",
                )
                .order_by(TrialCriterionResult.criterion_id)
            )
        )
        if criteria and all(
            row.raw in ("pass", "fail", "not_applicable")
            and row.reasoning is not None
            and bool(row.reasoning.strip())
            for row in criteria
        ):
            read.analyze_report = AnalyzeReportRead(
                trial_id=quality.trial_id,
                agent=quality.agent,
                model=quality.model,
                criteria=[
                    AnalyzeCriterionRead(
                        id=row.criterion_id,
                        outcome=cast(AnalyzeOutcome, row.raw),
                        explanation=cast(str, row.reasoning),
                    )
                    for row in criteria
                ],
            )
    return read
