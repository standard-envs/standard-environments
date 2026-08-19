"""Versioned wire shape for normalized task diagnostics."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from ge_api.gate_diagnostics import GateSchemaDiagnostic
from ge_core.models.diagnostics import (
    FailureAttributionBucket,
    HintCurveShape,
    HintRung,
)
from ge_core.models.task import GateError, GateOutcome, GateRung

FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]


class NotMeasured(BaseModel):
    status: Literal["not_measured"] = "not_measured"


class ModelSetMemberRead(BaseModel):
    member_id: UUID
    model_id: UUID
    ordinal: int
    provider: str
    model: str


class ModelSetRead(BaseModel):
    model_set_id: UUID
    name: str
    version: int
    members: list[ModelSetMemberRead]


class TrialScoreRead(BaseModel):
    trial_id: UUID
    score: FiniteFloat


class HintCurvePointRead(BaseModel):
    point_id: UUID
    member_id: UUID
    agent_name: str
    rung: HintRung
    n_runs: int
    aggregate_score: FiniteFloat
    aggregation_method: str
    evidence: list[TrialScoreRead]


class HintCurveSummaryRead(BaseModel):
    summary_id: UUID
    member_id: UUID
    curve_shape: HintCurveShape
    rung_at_first_pass: HintRung | None
    cross_agent_variance_l2: FiniteFloat | None


class HintCurveRunRead(BaseModel):
    run_id: UUID
    completed_at: datetime
    model_set: ModelSetRead
    points: list[HintCurvePointRead]
    summaries: list[HintCurveSummaryRead]


class MeasuredHintCurve(BaseModel):
    status: Literal["measured"] = "measured"
    runs: list[HintCurveRunRead]


class FailureAttributionRead(BaseModel):
    attribution_id: UUID
    trial_id: UUID
    bucket: FailureAttributionBucket
    mode: str
    reasoning: str
    cross_model_agreement: FiniteFloat


class FailureAttributionRunRead(BaseModel):
    run_id: UUID
    completed_at: datetime
    aggregation_method: str
    model_set: ModelSetRead
    attributions: list[FailureAttributionRead]


class MeasuredFailureAttribution(BaseModel):
    status: Literal["measured"] = "measured"
    runs: list[FailureAttributionRunRead]


class CalibrationPointRead(BaseModel):
    point_id: UUID
    trial_id: UUID
    criterion_id: str
    judge_score: FiniteFloat
    gt_score: FiniteFloat
    observed_at: datetime


class CalibrationSummaryRead(BaseModel):
    summary_id: UUID
    criterion_id: str
    n_points: int
    agreement_rate: FiniteFloat | None
    mean_absolute_error: FiniteFloat | None
    mean_bias: FiniteFloat | None
    computed_at: datetime


class MeasuredCalibration(BaseModel):
    status: Literal["measured"] = "measured"
    points: list[CalibrationPointRead]
    summaries: list[CalibrationSummaryRead]


class DiscriminationEvidenceRead(TrialScoreRead):
    member_id: UUID


class DiscriminationResultRead(BaseModel):
    result_id: UUID
    status: Literal["measured", "not_measured"]
    value: FiniteFloat | None
    reason: str | None
    computed_at: datetime
    evidence: list[DiscriminationEvidenceRead]


class DiscriminationRunRead(BaseModel):
    run_id: UUID
    completed_at: datetime
    aggregation_method: str
    model_set: ModelSetRead
    result: DiscriminationResultRead


class MeasuredDiscrimination(BaseModel):
    status: Literal["measured"] = "measured"
    runs: list[DiscriminationRunRead]


class GateHistoryRungRead(BaseModel):
    history_rung_id: UUID
    rung: GateRung
    job_id: UUID
    reward: FiniteFloat | None
    exceptions: int
    gate_error: GateError | None
    trial_ids: list[UUID]


class GateHistoryEntryRead(BaseModel):
    history_id: UUID
    checked_at: datetime
    outcome: GateOutcome
    canary_present: bool
    schema_valid: bool
    quality_check_passed: bool
    schema_diagnostics: list[GateSchemaDiagnostic]
    gate_error: GateError | None
    rungs: list[GateHistoryRungRead]


class MeasuredGateHistory(BaseModel):
    status: Literal["measured"] = "measured"
    entries: list[GateHistoryEntryRead]


HintCurveSection = Annotated[
    NotMeasured | MeasuredHintCurve, Field(discriminator="status")
]
FailureAttributionSection = Annotated[
    NotMeasured | MeasuredFailureAttribution, Field(discriminator="status")
]
CalibrationSection = Annotated[
    NotMeasured | MeasuredCalibration, Field(discriminator="status")
]
DiscriminationSection = Annotated[
    NotMeasured | MeasuredDiscrimination, Field(discriminator="status")
]
GateHistorySection = Annotated[
    NotMeasured | MeasuredGateHistory, Field(discriminator="status")
]


class TaskDiagnosticsRead(BaseModel):
    schema_version: Literal["diagnostics/v1"] = "diagnostics/v1"
    task_id: UUID
    digest: str
    hint_curve: HintCurveSection
    failure_attribution: FailureAttributionSection
    calibration: CalibrationSection
    discrimination: DiscriminationSection
    gate_history: GateHistorySection
