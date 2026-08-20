"""Reusable delivery-target eligibility over exact validity-gate evidence."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    GateHistory,
    GateHistoryRung,
    GateHistoryTrial,
    JobSubmission,
    Task,
    Trial,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_core.models.market import CredentialSource, is_delivery_eligible
from ge_core.models.review import SubmissionTarget
from ge_core.models.task import GateOutcome, GateRung


class SubmissionEligibilityCode(StrEnum):
    GATE_MISSING = "submission_gate_missing"
    GATE_NOT_PASSING = "submission_gate_not_passing"
    EVIDENCE_INCOMPLETE = "submission_evidence_incomplete"
    EVIDENCE_MISMATCH = "submission_evidence_mismatch"
    EVIDENCE_NOT_PLATFORM = "submission_evidence_not_platform"


@dataclass(frozen=True, slots=True)
class SubmissionEligibility:
    """The immutable history a target is eligible to stand on."""

    target: SubmissionTarget
    evidence_history_id: UUID


class SubmissionEligibilityError(ValueError):
    """A task is valid or potentially valid, but lacks eligible evidence."""

    def __init__(
        self,
        code: SubmissionEligibilityCode,
        target: SubmissionTarget,
        *,
        rung: GateRung | None = None,
        gate_outcome: GateOutcome | None = None,
        observed_trial_source: CredentialSource | None = None,
        observed_job_source: CredentialSource | None = None,
    ) -> None:
        self.code = code
        self.target = target
        self.rung = rung
        self.gate_outcome = gate_outcome
        self.observed_trial_source = observed_trial_source
        self.observed_job_source = observed_job_source
        super().__init__(self._message())

    def _message(self) -> str:
        if self.code is SubmissionEligibilityCode.EVIDENCE_NOT_PLATFORM:
            observed = self.observed_trial_source or self.observed_job_source
            tier = observed.value if observed is not None else "missing provenance"
            return (
                f"{self.target.value} delivery requires platform-metered "
                f"nop and oracle trials; observed {tier}. Re-run the validity "
                "gate on the platform tier"
            )
        if self.code in {
            SubmissionEligibilityCode.EVIDENCE_INCOMPLETE,
            SubmissionEligibilityCode.EVIDENCE_MISMATCH,
        }:
            return (
                "the passing validity gate has no complete exact evidence; "
                "re-run the validity gate"
            )
        return "the task has not passed the validity gate"

    def detail(self) -> dict[str, str]:
        detail = {
            "code": self.code.value,
            "target": self.target.value,
            "message": str(self),
        }
        if self.rung is not None:
            detail["rung"] = self.rung.value
        if self.gate_outcome is not None:
            detail["gate_outcome"] = self.gate_outcome.value
        if self.observed_trial_source is not None:
            detail["observed_trial_source"] = self.observed_trial_source.value
        if self.observed_job_source is not None:
            detail["observed_job_source"] = self.observed_job_source.value
        return detail


async def evaluate_submission_eligibility(
    session: AsyncSession,
    task_id: UUID,
    target: SubmissionTarget,
) -> SubmissionEligibility:
    """Return exact evidence eligible for *target*, or fail closed.

    The task lock is the shared mutex with gate finalization. Once held, the
    mutable gate projection cannot move while this function resolves and pins
    its append-only history snapshot.
    """
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == task_id).with_for_update()
    )
    if task is None:
        raise LookupError(f"no task {task_id}")

    gate = await session.get(ValidityGateResult, task_id)
    if gate is None:
        raise SubmissionEligibilityError(SubmissionEligibilityCode.GATE_MISSING, target)
    await session.refresh(gate)
    if not gate.passed:
        raise SubmissionEligibilityError(
            SubmissionEligibilityCode.GATE_NOT_PASSING,
            target,
            gate_outcome=gate.outcome,
        )
    if gate.checked_at is None or gate.evidence_history_id is None:
        raise SubmissionEligibilityError(
            SubmissionEligibilityCode.EVIDENCE_INCOMPLETE, target
        )

    history = await session.get(GateHistory, gate.evidence_history_id)
    if (
        history is None
        or history.task_id != task_id
        or history.digest != task.digest
        or history.checked_at != gate.checked_at
        or history.outcome != GateOutcome.PASSING
    ):
        raise SubmissionEligibilityError(
            SubmissionEligibilityCode.EVIDENCE_INCOMPLETE, target
        )

    rows = (
        await session.execute(
            sa.select(
                GateHistoryRung,
                GateHistoryTrial,
                Trial,
                JobSubmission,
                ValidityGateRun,
            )
            .join(
                GateHistoryTrial,
                GateHistoryTrial.history_rung_id == GateHistoryRung.history_rung_id,
            )
            .join(Trial, Trial.trial_id == GateHistoryTrial.trial_id)
            .join(JobSubmission, JobSubmission.job_id == GateHistoryRung.job_id)
            .join(ValidityGateRun, ValidityGateRun.job_id == GateHistoryRung.job_id)
            .where(GateHistoryRung.history_id == history.history_id)
            .order_by(GateHistoryRung.rung, Trial.trial_id)
        )
    ).all()
    if len(rows) != 2:
        raise SubmissionEligibilityError(
            SubmissionEligibilityCode.EVIDENCE_INCOMPLETE, target
        )

    by_rung = {row.GateHistoryRung.rung: row for row in rows}
    if set(by_rung) != {GateRung.NOP, GateRung.ORACLE}:
        raise SubmissionEligibilityError(
            SubmissionEligibilityCode.EVIDENCE_INCOMPLETE, target
        )
    nop = by_rung[GateRung.NOP]
    oracle = by_rung[GateRung.ORACLE]
    if oracle.ValidityGateRun.predecessor_job_id != nop.GateHistoryRung.job_id:
        raise SubmissionEligibilityError(
            SubmissionEligibilityCode.EVIDENCE_MISMATCH,
            target,
            rung=GateRung.ORACLE,
        )

    for rung in GateRung:
        row = by_rung[rung]
        trial_source = row.GateHistoryRung.trial_credential_source
        job_source = row.GateHistoryRung.job_credential_source
        exact = (
            row.GateHistoryRung.n_trials == 1
            and row.ValidityGateRun.task_id == task_id
            and row.ValidityGateRun.digest == task.digest
            and row.ValidityGateRun.rung == rung
            and row.Trial.job_id == row.GateHistoryRung.job_id
            and row.Trial.task_id == task_id
            and row.Trial.task_digest == task.digest
            and row.Trial.agent_name == rung.value
        )
        if not exact:
            raise SubmissionEligibilityError(
                SubmissionEligibilityCode.EVIDENCE_MISMATCH,
                target,
                rung=rung,
                observed_trial_source=trial_source,
                observed_job_source=job_source,
            )
        if job_source is not None and job_source != trial_source:
            raise SubmissionEligibilityError(
                SubmissionEligibilityCode.EVIDENCE_MISMATCH,
                target,
                rung=rung,
                observed_trial_source=trial_source,
                observed_job_source=job_source,
            )
        if target is not SubmissionTarget.REVIEW_ONLY and job_source is None:
            raise SubmissionEligibilityError(
                SubmissionEligibilityCode.EVIDENCE_INCOMPLETE,
                target,
                rung=rung,
                observed_trial_source=trial_source,
            )
        if target is not SubmissionTarget.REVIEW_ONLY and (
            not is_delivery_eligible(trial_source)
            or not is_delivery_eligible(job_source)
        ):
            raise SubmissionEligibilityError(
                SubmissionEligibilityCode.EVIDENCE_NOT_PLATFORM,
                target,
                rung=rung,
                observed_trial_source=trial_source,
                observed_job_source=job_source,
            )

    return SubmissionEligibility(
        target=target,
        evidence_history_id=history.history_id,
    )
