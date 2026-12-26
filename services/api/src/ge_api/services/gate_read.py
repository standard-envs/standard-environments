"""Read one validity gate as lifecycle facts plus retained quality evidence."""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    DraftQualityCheckRun,
    HarborCheckRun,
    JobSubmission,
    Trial,
    TrialCriterionResult,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.schemas import (
    GateRungStatus,
    GateStartRead,
    QualityCheckCriterionRead,
    QualityCheckOutcome,
    QualityCheckReportRead,
    ValidityGateRead,
    ValidityGateRungRead,
)
from ge_core.harbor.start_report import START_REPORT_KEY, facts_only
from ge_core.models.task import RUNG_TARGETS, GateRung
from ge_core.ports.identity import Principal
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
    rung: GateRung,
) -> GateRungStatus:
    """A recorded rung's verdict from the projection, or its job's state until then."""
    if run.result_recorded_at is None:
        return _active_status(job)
    # Review finding shown invalid: one subject's runs never write this projection out
    # of order. Both enqueues refuse while either kind is pending or running, and a
    # job reads running until its bookkeeping (and any rung it chains) commits.
    reward = gate.nop_reward if rung is GateRung.NOP else gate.oracle_reward
    exceptions = gate.nop_exceptions if rung is GateRung.NOP else gate.oracle_exceptions
    if reward is None or (exceptions or 0) > 0:
        return "void"
    return "pass" if reward == RUNG_TARGETS[rung] else "fail"


def _harbor_checks_rungs(
    run: ValidityGateRun,
    job: JobSubmission,
    checks: HarborCheckRun,
    gate: ValidityGateResult,
) -> list[ValidityGateRungRead]:
    """One Harbor checks job answers nop, oracle and check together."""
    rungs = [
        ValidityGateRungRead(
            rung=rung.value,
            status=_scored_rung_status(run, job, gate, rung),
            job_id=job.job_id,
            environment=job.environment,
            region=job.sandbox_region,
        )
        for rung in (GateRung.NOP, GateRung.ORACLE)
    ]
    # A cancelled run writes no check verdict, so the projection's is an earlier run's.
    check: GateRungStatus = (
        _active_status(job)
        if checks.recorded_at is None or job.status is RunStatus.CANCELLED
        else "pass"
        if gate.quality_check_passed
        else "fail"
    )
    rungs.append(
        ValidityGateRungRead(
            rung="check",
            status=check,
            job_id=job.job_id,
            environment=job.environment,
            region=job.sandbox_region,
        )
    )
    return rungs


def reads_start(principal: Principal, author: str) -> bool:
    """Whether *principal* reads a recorded start at all: the task's *author* or an
    admin."""
    return principal.is_admin or author == principal.user_id


def shown_start(
    principal: Principal, submitter: str | None, author: str, report: dict[str, Any]
) -> dict[str, Any] | None:
    """A run's recorded start as *principal* reads it: None unless the task's *author*
    or an admin, and facts alone unless they or the author submitted the run."""
    if not reads_start(principal, author):
        return None
    if submitter in (principal.user_id, author):
        return report
    # A task's containers can print the key that paid the run: facts only here.
    return facts_only(report)


async def read_gate_start(
    session: AsyncSession,
    subject: sa.ColumnElement[bool],
    principal: Principal,
    contributor_id: str,
) -> GateStartRead | None:
    """What *subject*'s newest nop or Harbor checks run recorded of its start; None
    while that run has no record, never an earlier run's."""
    if not reads_start(principal, contributor_id):
        return None
    run = (
        await session.execute(
            sa.select(ValidityGateRun.job_id, JobSubmission.submitted_by)
            .join(JobSubmission, JobSubmission.job_id == ValidityGateRun.job_id)
            .where(
                subject,
                sa.or_(
                    ValidityGateRun.rung == GateRung.NOP, ValidityGateRun.rung.is_(None)
                ),
            )
            .order_by(
                ValidityGateRun.requested_at.desc(), ValidityGateRun.job_id.desc()
            )
            .limit(1)
        )
    ).first()
    if run is None:
        return None
    job_id, runner = run
    report = await session.scalar(
        sa.select(Trial.harbor_payload[START_REPORT_KEY])
        .where(
            Trial.job_id == job_id,
            # A Harbor checks job holds the oracle's trial too, another start.
            Trial.agent_name == "nop",
            Trial.harbor_payload.has_key(START_REPORT_KEY),
        )
        .order_by(Trial.trial_id)
        .limit(1)
    )
    # Review finding shown invalid: gate runs come only from the platform (gate.py,
    # harbor_checks.py), never an upload, and task Compose cannot mount the trial
    # folder (compose_networks.py), so this report is our environment's own.
    if report is None:
        return None
    shown = shown_start(principal, runner, contributor_id, report)
    return None if shown is None else GateStartRead.model_validate(shown)


async def read_task_validity_gate(
    session: AsyncSession,
    task_id: UUID,
    *,
    principal: Principal | None = None,
    contributor_id: str = "",
) -> ValidityGateRead | None:
    """Return the task gate through the one public read interface.

    The projection row owns aggregate gate facts. Durable gate/check run rows
    own lifecycle and trial identity, so callers never infer "running" from
    nullable rewards or reconstruct a task quality report from private artifacts.
    """
    gate = await session.get(ValidityGateResult, task_id)
    if gate is None:
        return None
    read = ValidityGateRead.model_validate(gate)
    if principal is not None:
        read.start = await read_gate_start(
            session, ValidityGateRun.task_id == task_id, principal, contributor_id
        )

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
    nop_pair = next(
        ((run, job) for run, job in rung_rows if run.rung is GateRung.NOP),
        None,
    )
    checks_row = (
        await session.execute(
            sa.select(ValidityGateRun, JobSubmission, HarborCheckRun)
            .join(JobSubmission, JobSubmission.job_id == ValidityGateRun.job_id)
            .join(HarborCheckRun, HarborCheckRun.job_id == ValidityGateRun.job_id)
            .where(ValidityGateRun.task_id == task_id, ValidityGateRun.rung.is_(None))
            .order_by(
                ValidityGateRun.requested_at.desc(), ValidityGateRun.job_id.desc()
            )
            .limit(1)
        )
    ).one_or_none()
    # Both write the same projection, so the newer of the two names every rung.
    # Review finding shown invalid: only a nop's own terminal bookkeeping queues its
    # paired oracle, while that ladder still reads active, so no paired oracle postdates
    # a Harbor checks run newer than its nop; an unpaired oracle is no rung either way.
    # Review finding shown invalid: a tie cannot occur, as a ladder press and a Harbor
    # checks press on one task each refuse while the other runs (`_ladder_active`), and
    # a job_id tie-break would order random UUIDs, which say nothing of recency.
    if checks_row is not None and (
        nop_pair is None or checks_row[0].requested_at >= nop_pair[0].requested_at
    ):
        checks_run, checks_job, checks = checks_row
        read.rungs = _harbor_checks_rungs(checks_run, checks_job, checks, gate)
        return read
    if nop_pair is not None:
        latest[GateRung.NOP] = nop_pair
        nop_run, _ = nop_pair
        oracle_pair = next(
            (
                (run, job)
                for run, job in rung_rows
                if run.rung is GateRung.ORACLE
                and run.predecessor_job_id == nop_run.job_id
            ),
            None,
        )
        if oracle_pair is not None:
            latest[GateRung.ORACLE] = oracle_pair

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
                status=_scored_rung_status(run, job, gate, rung),
                job_id=job.job_id,
                environment=job.environment,
                region=job.sandbox_region,
            )
        )

    oracle_pair = latest.get(GateRung.ORACLE)
    quality_row = None
    if oracle_pair is not None:
        oracle_run, _ = oracle_pair
        quality_row = (
            await session.execute(
                sa.select(DraftQualityCheckRun, JobSubmission)
                .join(
                    JobSubmission,
                    JobSubmission.job_id == DraftQualityCheckRun.job_id,
                )
                .where(
                    DraftQualityCheckRun.task_id == task_id,
                    DraftQualityCheckRun.predecessor_oracle_job_id == oracle_run.job_id,
                )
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
            environment=quality_job.environment,
            region=quality_job.sandbox_region,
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
            row.raw in ("pass", "fail", "not_applicable") for row in criteria
        ):
            read.quality_report = QualityCheckReportRead(
                trial_id=quality.trial_id,
                agent=quality.agent,
                model=quality.model,
                criteria=[
                    QualityCheckCriterionRead(
                        id=row.criterion_id,
                        outcome=cast(QualityCheckOutcome, row.raw),
                        explanation=row.reasoning,
                    )
                    for row in criteria
                ],
            )
    return read
