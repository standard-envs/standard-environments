"""Reusable delivery-target eligibility over exact validity-gate evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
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
from ge_api.schemas import (
    CredentialProvenanceRead,
    CredentialProvenanceRungRead,
)
from ge_core.models.market import CredentialSource, is_delivery_eligible
from ge_core.models.review import SubmissionTarget
from ge_core.models.task import GateOutcome, GateRung


class SubmissionEligibilityCode(StrEnum):
    GATE_MISSING = "submission_gate_missing"
    GATE_NOT_PASSING = "submission_gate_not_passing"
    EVIDENCE_INCOMPLETE = "submission_evidence_incomplete"
    EVIDENCE_MISMATCH = "submission_evidence_mismatch"
    #: Credential provenance was never recorded for a rung (`unknown`, or a
    #: value no writer has been taught to say).
    #:
    #: The name and the wire string are historical. Before 2026-08-26 this
    #: meant "not platform-metered"; the ruling made every *recorded* tier
    #: eligible, so what it now catches is un-attributed evidence. Both are
    #: kept because the string is a published API contract that clients branch
    #: on -- renaming it is a breaking change and a separate decision, not a
    #: side effect of a policy widening.
    EVIDENCE_NOT_OWNER_KEYS = "submission_evidence_not_platform"


@dataclass(frozen=True, slots=True)
class SubmissionEligibility:
    """The immutable history a target is eligible to stand on."""

    target: SubmissionTarget
    evidence_history_id: UUID


@dataclass(frozen=True, slots=True)
class FrozenGateRung:
    """One exact rung from an append-only gate-history snapshot."""

    rung: GateRung
    job_credential_source: CredentialSource | None
    trial_credential_source: CredentialSource | None


@dataclass(frozen=True, slots=True)
class FrozenGateEvidence:
    """Exact, structurally validated evidence from one GateHistory row."""

    history_id: UUID
    rungs: tuple[FrozenGateRung, ...]

    @property
    def commercial_delivery_eligible(self) -> bool:
        return all(
            is_delivery_eligible(rung.job_credential_source)
            and is_delivery_eligible(rung.trial_credential_source)
            for rung in self.rungs
        )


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
        if self.code is SubmissionEligibilityCode.EVIDENCE_NOT_OWNER_KEYS:
            observed = self.observed_trial_source or self.observed_job_source
            tier = observed.value if observed is not None else "missing provenance"
            # Since the 2026-08-26 ruling this branch is reachable only for
            # `unknown` or a tier no writer has been taught to record -- every
            # recorded tier is eligible. The old wording told a contributor to
            # "re-run on the platform tier", which is now advice to do
            # something the product does not ask of them.
            return (
                f"{self.target.value} delivery requires nop and oracle trials "
                f"whose credential provenance was recorded; observed {tier}. "
                "Re-run the validity gate so the run is attributed"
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


async def resolve_frozen_gate_evidence(
    session: AsyncSession,
    task: Task,
    evidence_history_id: UUID,
    *,
    target: SubmissionTarget = SubmissionTarget.REVIEW_ONLY,
    checked_at: datetime | None = None,
) -> FrozenGateEvidence:
    """Resolve one exact append-only gate snapshot, or fail closed.

    Mutable job and trial rows establish causal identity only. Credential
    provenance always comes from the frozen GateHistoryRung columns.
    """
    history = await session.get(GateHistory, evidence_history_id)
    promoted_draft = task.source_draft_revision_id is not None
    subject_matches = history is not None and (
        (
            promoted_draft
            and history.task_id == task.task_id
            and history.draft_revision_id == task.source_draft_revision_id
        )
        or (
            not promoted_draft
            and history.task_id == task.task_id
            and history.draft_revision_id is None
        )
    )
    if (
        history is None
        or not subject_matches
        or history.digest != task.digest
        or (checked_at is not None and history.checked_at != checked_at)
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
    # A Harbor-checks run proves both rungs in one job (`rung` NULL); the seal's
    # trigger admits that shape only for a job with a `harbor_check_runs` row. Review
    # finding shown invalid: no older history has it, as production held no sealed
    # gate history at all on 2026-11-12 (PR 1779).
    combined = (
        nop.GateHistoryRung.job_id == oracle.GateHistoryRung.job_id
        and oracle.ValidityGateRun.rung is None
    )
    if (
        not combined
        and oracle.ValidityGateRun.predecessor_job_id != nop.GateHistoryRung.job_id
    ):
        raise SubmissionEligibilityError(
            SubmissionEligibilityCode.EVIDENCE_MISMATCH,
            target,
            rung=GateRung.ORACLE,
        )

    frozen_rungs: list[FrozenGateRung] = []
    for rung in GateRung:
        row = by_rung[rung]
        trial_source = row.GateHistoryRung.trial_credential_source
        job_source = row.GateHistoryRung.job_credential_source
        exact = (
            row.GateHistoryRung.n_trials == 1
            and (
                (
                    promoted_draft
                    and row.ValidityGateRun.task_id is None
                    and row.ValidityGateRun.draft_revision_id
                    == task.source_draft_revision_id
                )
                or (
                    not promoted_draft
                    and row.ValidityGateRun.task_id == task.task_id
                    and row.ValidityGateRun.draft_revision_id is None
                )
            )
            and row.ValidityGateRun.digest == task.digest
            and (row.ValidityGateRun.rung == rung or combined)
            and row.Trial.job_id == row.GateHistoryRung.job_id
            and (
                row.Trial.task_id is None
                if promoted_draft
                else row.Trial.task_id == task.task_id
            )
            and row.Trial.task_digest == task.digest
            and row.Trial.agent_name == rung.value
        )
        if not exact or (job_source is not None and job_source != trial_source):
            raise SubmissionEligibilityError(
                SubmissionEligibilityCode.EVIDENCE_MISMATCH,
                target,
                rung=rung,
                observed_trial_source=trial_source,
                observed_job_source=job_source,
            )
        frozen_rungs.append(
            FrozenGateRung(
                rung=rung,
                job_credential_source=job_source,
                trial_credential_source=trial_source,
            )
        )
    return FrozenGateEvidence(history_id=history.history_id, rungs=tuple(frozen_rungs))


async def read_credential_provenance(
    session: AsyncSession,
    task: Task,
    evidence_history_id: UUID | None,
    *,
    checked_at: datetime | None = None,
) -> CredentialProvenanceRead:
    """Build the public fail-closed view of exact frozen gate evidence."""
    if evidence_history_id is None:
        return CredentialProvenanceRead()
    try:
        evidence = await resolve_frozen_gate_evidence(
            session, task, evidence_history_id, checked_at=checked_at
        )
    except SubmissionEligibilityError:
        return CredentialProvenanceRead()
    return CredentialProvenanceRead(
        status="recorded",
        evidence_history_id=evidence.history_id,
        commercial_delivery_eligible=evidence.commercial_delivery_eligible,
        rungs=[
            CredentialProvenanceRungRead(
                rung=rung.rung,
                job_credential_source=rung.job_credential_source,
                trial_credential_source=rung.trial_credential_source,
            )
            for rung in evidence.rungs
        ],
    )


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

    evidence = await resolve_frozen_gate_evidence(
        session,
        task,
        gate.evidence_history_id,
        target=target,
        checked_at=gate.checked_at,
    )
    if target is not SubmissionTarget.REVIEW_ONLY:
        for rung in evidence.rungs:
            if rung.job_credential_source is None:
                raise SubmissionEligibilityError(
                    SubmissionEligibilityCode.EVIDENCE_INCOMPLETE,
                    target,
                    rung=rung.rung,
                    observed_trial_source=rung.trial_credential_source,
                )
            if not is_delivery_eligible(
                rung.trial_credential_source
            ) or not is_delivery_eligible(rung.job_credential_source):
                raise SubmissionEligibilityError(
                    SubmissionEligibilityCode.EVIDENCE_NOT_OWNER_KEYS,
                    target,
                    rung=rung.rung,
                    observed_trial_source=rung.trial_credential_source,
                    observed_job_source=rung.job_credential_source,
                )

    return SubmissionEligibility(target=target, evidence_history_id=evidence.history_id)
