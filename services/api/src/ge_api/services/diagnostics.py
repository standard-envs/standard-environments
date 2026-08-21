"""Read and canonically export normalized diagnostics for one task digest."""

from __future__ import annotations

import json
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CalibrationPoint,
    CalibrationSummary,
    DiagnosticModelSet,
    DiagnosticModelSetMember,
    DiscriminationEvidence,
    DiscriminationResult,
    DiscriminationRun,
    FailureAttribution,
    FailureAttributionRun,
    GateHistory,
    GateHistoryRung,
    GateHistoryTrial,
    GtGrade,
    HintCurvePoint,
    HintCurvePointEvidence,
    HintCurveRun,
    HintCurveSummary,
    Model,
    Task,
    Trial,
)
from ge_api.diagnostic_schemas import (
    CalibrationPointRead,
    CalibrationSummaryRead,
    DiscriminationEvidenceRead,
    DiscriminationResultRead,
    DiscriminationRunRead,
    FailureAttributionRead,
    FailureAttributionRunRead,
    GateHistoryEntryRead,
    GateHistoryRungRead,
    HintCurvePointRead,
    HintCurveRunRead,
    HintCurveSummaryRead,
    MeasuredCalibration,
    MeasuredDiscrimination,
    MeasuredFailureAttribution,
    MeasuredGateHistory,
    MeasuredHintCurve,
    ModelSetMemberRead,
    ModelSetRead,
    NotMeasured,
    TaskDiagnosticsRead,
    TrialScoreRead,
)
from ge_api.gate_diagnostics import schema_diagnostics_from_notes


async def get_or_create_model(
    session: AsyncSession, *, provider: str, name: str
) -> Model:
    """Return the canonical provider/name row without an observation race."""
    statement = (
        insert(Model)
        .values(provider=provider, name=name)
        # Return the canonical row from the same statement even when another
        # transaction wins the provider/name race.  The no-op update is the
        # repository's established model interning pattern and avoids a
        # conflict followed by a separately timed lookup.
        .on_conflict_do_update(
            index_elements=[Model.name, Model.provider], set_={"name": name}
        )
        .returning(Model.model_id)
    )
    model_id = await session.scalar(statement)
    assert model_id is not None
    model = await session.get(Model, model_id)
    assert model is not None
    return model


async def _model_set(session: AsyncSession, model_set_id) -> ModelSetRead:
    model_set = await session.get(DiagnosticModelSet, model_set_id)
    assert model_set is not None
    rows = list(
        await session.execute(
            sa.select(DiagnosticModelSetMember, Model)
            .join(Model, Model.model_id == DiagnosticModelSetMember.model_id)
            .where(DiagnosticModelSetMember.model_set_id == model_set_id)
            .order_by(
                DiagnosticModelSetMember.ordinal,
                DiagnosticModelSetMember.member_id,
            )
        )
    )
    return ModelSetRead(
        model_set_id=model_set.model_set_id,
        name=model_set.name,
        version=model_set.version,
        members=[
            ModelSetMemberRead(
                member_id=member.member_id,
                model_id=model.model_id,
                ordinal=member.ordinal,
                provider=model.provider,
                model=model.name,
            )
            for member, model in rows
        ],
    )


async def _hint_curve(session: AsyncSession, digest: str):
    runs = list(
        await session.scalars(
            sa.select(HintCurveRun)
            .where(HintCurveRun.digest == digest)
            .order_by(HintCurveRun.completed_at, HintCurveRun.run_id)
        )
    )
    if not runs:
        return NotMeasured()
    output: list[HintCurveRunRead] = []
    for run in runs:
        points = list(
            await session.scalars(
                sa.select(HintCurvePoint)
                .where(HintCurvePoint.run_id == run.run_id)
                .order_by(
                    HintCurvePoint.rung,
                    HintCurvePoint.member_id,
                    HintCurvePoint.agent_name,
                    HintCurvePoint.point_id,
                )
            )
        )
        point_reads: list[HintCurvePointRead] = []
        for point in points:
            evidence = list(
                await session.scalars(
                    sa.select(HintCurvePointEvidence)
                    .where(HintCurvePointEvidence.point_id == point.point_id)
                    .order_by(HintCurvePointEvidence.trial_id)
                )
            )
            point_reads.append(
                HintCurvePointRead(
                    point_id=point.point_id,
                    member_id=point.member_id,
                    agent_name=point.agent_name,
                    rung=point.rung,
                    n_runs=point.n_runs,
                    aggregate_score=point.aggregate_score,
                    aggregation_method=point.aggregation_method,
                    evidence=[
                        TrialScoreRead(trial_id=item.trial_id, score=item.score)
                        for item in evidence
                    ],
                )
            )
        summaries = list(
            await session.scalars(
                sa.select(HintCurveSummary)
                .where(HintCurveSummary.run_id == run.run_id)
                .order_by(HintCurveSummary.member_id, HintCurveSummary.summary_id)
            )
        )
        output.append(
            HintCurveRunRead(
                run_id=run.run_id,
                completed_at=run.completed_at,
                model_set=await _model_set(session, run.model_set_id),
                points=point_reads,
                summaries=[
                    HintCurveSummaryRead(
                        summary_id=item.summary_id,
                        member_id=item.member_id,
                        curve_shape=item.curve_shape,
                        rung_at_first_pass=item.rung_at_first_pass,
                        cross_agent_variance_l2=item.cross_agent_variance_l2,
                    )
                    for item in summaries
                ],
            )
        )
    return MeasuredHintCurve(runs=output)


async def _failure_attribution(session: AsyncSession, digest: str):
    runs = list(
        await session.scalars(
            sa.select(FailureAttributionRun)
            .where(FailureAttributionRun.digest == digest)
            .order_by(FailureAttributionRun.completed_at, FailureAttributionRun.run_id)
        )
    )
    if not runs:
        return NotMeasured()
    output: list[FailureAttributionRunRead] = []
    for run in runs:
        rows = list(
            await session.scalars(
                sa.select(FailureAttribution)
                .where(FailureAttribution.run_id == run.run_id)
                .order_by(
                    FailureAttribution.trial_id,
                    FailureAttribution.attribution_id,
                )
            )
        )
        output.append(
            FailureAttributionRunRead(
                run_id=run.run_id,
                completed_at=run.completed_at,
                aggregation_method=run.aggregation_method,
                model_set=await _model_set(session, run.model_set_id),
                attributions=[
                    FailureAttributionRead(
                        attribution_id=item.attribution_id,
                        trial_id=item.trial_id,
                        bucket=item.bucket,
                        mode=item.mode,
                        reasoning=item.reasoning,
                        cross_model_agreement=item.cross_model_agreement,
                    )
                    for item in rows
                ],
            )
        )
    return MeasuredFailureAttribution(runs=output)


async def _calibration(session: AsyncSession, task_id, digest: str):
    point_rows = list(
        await session.scalars(
            sa.select(CalibrationPoint)
            .join(Trial, Trial.trial_id == CalibrationPoint.trial_id)
            .join(
                GtGrade,
                sa.and_(
                    GtGrade.grade_id == CalibrationPoint.gt_grade_id,
                    GtGrade.trial_id == CalibrationPoint.trial_id,
                    GtGrade.criterion_id == CalibrationPoint.criterion_id,
                    GtGrade.score == CalibrationPoint.gt_score,
                ),
            )
            .where(
                CalibrationPoint.task_id == task_id,
                CalibrationPoint.task_digest == digest,
                Trial.task_id == task_id,
                Trial.task_digest == digest,
            )
            .order_by(CalibrationPoint.observed_at, CalibrationPoint.point_id)
        )
    )
    stored_point_count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CalibrationPoint)
        .where(
            CalibrationPoint.task_id == task_id,
            CalibrationPoint.task_digest == digest,
        )
    )
    if stored_point_count != len(point_rows):
        raise ValueError("calibration evidence identity mismatch")
    points = point_rows
    summaries = list(
        await session.scalars(
            sa.select(CalibrationSummary)
            .where(
                CalibrationSummary.task_id == task_id,
                CalibrationSummary.task_digest == digest,
            )
            .order_by(CalibrationSummary.computed_at, CalibrationSummary.summary_id)
        )
    )
    stored_summary_count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CalibrationSummary)
        .where(
            CalibrationSummary.task_id == task_id,
            CalibrationSummary.task_digest == digest,
        )
    )
    if stored_summary_count != len(summaries):
        raise ValueError("calibration summary identity mismatch")
    if not points and not summaries:
        return NotMeasured()
    return MeasuredCalibration(
        points=[
            CalibrationPointRead(
                point_id=item.point_id,
                trial_id=item.trial_id,
                criterion_id=item.criterion_id,
                judge_score=item.judge_score,
                gt_score=item.gt_score,
                observed_at=item.observed_at,
            )
            for item in points
        ],
        summaries=[
            CalibrationSummaryRead(
                summary_id=item.summary_id,
                criterion_id=item.criterion_id,
                n_points=item.n_points,
                agreement_rate=item.agreement_rate,
                mean_absolute_error=item.mean_absolute_error,
                mean_bias=item.mean_bias,
                computed_at=item.computed_at,
            )
            for item in summaries
        ],
    )


async def _discrimination(session: AsyncSession, digest: str):
    runs = list(
        await session.scalars(
            sa.select(DiscriminationRun)
            .where(DiscriminationRun.digest == digest)
            .order_by(DiscriminationRun.completed_at, DiscriminationRun.run_id)
        )
    )
    if not runs:
        return NotMeasured()
    output: list[DiscriminationRunRead] = []
    for run in runs:
        result = await session.scalar(
            sa.select(DiscriminationResult).where(
                DiscriminationResult.run_id == run.run_id
            )
        )
        if result is None:
            raise ValueError("discrimination run is missing its result")
        evidence = list(
            await session.scalars(
                sa.select(DiscriminationEvidence)
                .where(DiscriminationEvidence.result_id == result.result_id)
                .order_by(
                    DiscriminationEvidence.member_id,
                    DiscriminationEvidence.trial_id,
                )
            )
        )
        output.append(
            DiscriminationRunRead(
                run_id=run.run_id,
                completed_at=run.completed_at,
                aggregation_method=run.aggregation_method,
                model_set=await _model_set(session, run.model_set_id),
                result=DiscriminationResultRead(
                    result_id=result.result_id,
                    status=result.status.value,
                    value=result.value,
                    reason=result.reason,
                    computed_at=result.computed_at,
                    evidence=[
                        DiscriminationEvidenceRead(
                            trial_id=item.trial_id,
                            member_id=item.member_id,
                            score=item.score,
                        )
                        for item in evidence
                    ],
                ),
            )
        )
    return MeasuredDiscrimination(runs=output)


async def _gate_history(session: AsyncSession, task_id: UUID, digest: str):
    entries = list(
        await session.scalars(
            sa.select(GateHistory)
            .where(GateHistory.task_id == task_id, GateHistory.digest == digest)
            .order_by(GateHistory.checked_at, GateHistory.history_id)
        )
    )
    if not entries:
        return NotMeasured()
    output: list[GateHistoryEntryRead] = []
    for entry in entries:
        rungs = list(
            await session.scalars(
                sa.select(GateHistoryRung)
                .where(GateHistoryRung.history_id == entry.history_id)
                .order_by(GateHistoryRung.rung, GateHistoryRung.history_rung_id)
            )
        )
        rung_reads: list[GateHistoryRungRead] = []
        for rung in rungs:
            trial_ids = list(
                await session.scalars(
                    sa.select(GateHistoryTrial.trial_id)
                    .where(GateHistoryTrial.history_rung_id == rung.history_rung_id)
                    .order_by(GateHistoryTrial.trial_id)
                )
            )
            rung_reads.append(
                GateHistoryRungRead(
                    history_rung_id=rung.history_rung_id,
                    rung=rung.rung,
                    job_id=rung.job_id,
                    reward=rung.reward,
                    exceptions=rung.exceptions,
                    gate_error=rung.gate_error,
                    trial_ids=trial_ids,
                )
            )
        output.append(
            GateHistoryEntryRead(
                history_id=entry.history_id,
                checked_at=entry.checked_at,
                outcome=entry.outcome,
                canary_present=entry.canary_present,
                schema_valid=entry.schema_valid,
                quality_check_passed=entry.quality_check_passed,
                schema_diagnostics=schema_diagnostics_from_notes(
                    entry.quality_check_notes or ""
                ),
                gate_error=entry.gate_error,
                rungs=rung_reads,
            )
        )
    return MeasuredGateHistory(entries=output)


async def read_diagnostics(session: AsyncSession, task: Task) -> TaskDiagnosticsRead:
    """Read only evidence for this exact immutable digest."""
    return TaskDiagnosticsRead(
        task_id=task.task_id,
        digest=task.digest,
        hint_curve=await _hint_curve(session, task.digest),
        failure_attribution=await _failure_attribution(session, task.digest),
        calibration=await _calibration(session, task.task_id, task.digest),
        discrimination=await _discrimination(session, task.digest),
        gate_history=await _gate_history(session, task.task_id, task.digest),
    )


def export_diagnostics_json(diagnostics: TaskDiagnosticsRead) -> bytes:
    """Canonical, versioned bytes for `diagnostics/<digest>.json`."""
    payload = diagnostics.model_dump(mode="json")
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
