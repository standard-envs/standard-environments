"""The review pipeline rejects illegal transitions.

    draft -> validated -> submitted -> in_review -> changes_requested
                                                 -> accepted | rejected

Two levels are tested, and both matter.

The **service** level proves the state machine itself: every pair of states not
in `ge_core.models.review.ALLOWED_TRANSITIONS` is refused, exhaustively, rather
than by spot-checking three of them. Exhaustiveness is the point -- a state
machine tested at three edges is a state machine with untested edges.

The **HTTP** level proves the refusal survives the transport: an illegal
transition is a 409 carrying the legal alternatives, not a 500 and not a silent
success. rl-studio's per-world FlowConfig graphs made this untestable in
principle, because there was no single machine to test.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from ge_api.db.tables import (
    GateHistory,
    GateHistoryRung,
    GateHistoryTrial,
    Job,
    JobSubmission,
    Review,
    ReviewComment,
    Submission,
    Task,
    Trial,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.services.bundles import archive_dir, ingest_bundle
from ge_api.services.review import (
    AuthoredRunRequired,
    IllegalTransition,
    PrivateWorkNotReviewed,
    ReviewForbidden,
    claim,
    decide,
    open_submission,
    transition,
)
from ge_api.testing import as_user, write_bundle
from ge_core.models.market import CredentialSource
from ge_core.models.review import (
    ALLOWED_TRANSITIONS,
    ReviewDecision,
    ReviewState,
    SubmissionTarget,
    SubmissionTargetError,
)
from ge_core.models.task import GateOutcome, GateRung, TaskProvenance, TaskVisibility
from ge_core.ports.identity import Capability, Principal, Role
from ge_core.ports.runner import RunStatus

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
REVIEWER = Principal(
    user_id="dev-reviewer",
    role=Role.CONTRIBUTOR,
    capabilities=frozenset({Capability.CAN_REVIEW}),
)


async def _task(session, storage, tmp_path, name="acme/widget"):
    result = await ingest_bundle(
        session,
        storage,
        CONTRIBUTOR,
        write_bundle(tmp_path / name.replace("/", "-"), name=name),
    )
    return result.task


async def _submission(session, storage, tmp_path, pass_gate, name="acme/widget"):
    task = await _task(session, storage, tmp_path, name)
    await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.UNKNOWN,
        oracle_trial_source=CredentialSource.UNKNOWN,
    )
    return await open_submission(session, CONTRIBUTOR, task.task_id)


def _eligibility_api():
    """Import the wished-for public API without breaking unrelated collection."""
    try:
        from ge_api.services.submission_eligibility import (
            SubmissionEligibilityError,
            evaluate_submission_eligibility,
        )
    except ModuleNotFoundError:
        pytest.fail(
            "missing public ge_api.services.submission_eligibility API",
            pytrace=False,
        )
    return evaluate_submission_eligibility, SubmissionEligibilityError


async def _passing_history(
    session,
    task,
    *,
    nop_trial_source: CredentialSource,
    oracle_trial_source: CredentialSource,
    nop_job_source: CredentialSource | None = None,
    oracle_job_source: CredentialSource | None = None,
    nop_snapshot_source: CredentialSource | None = None,
    checked_at: datetime | None = None,
    include_author_run: bool = True,
) -> GateHistory:
    """Build one exact, passing two-rung history from real relational evidence."""
    checked_at = checked_at or datetime.now(UTC)
    await session.execute(
        sa.update(ValidityGateResult)
        .where(ValidityGateResult.task_id == task.task_id)
        .values(
            nop_reward=0.0,
            oracle_reward=1.0,
            nop_exceptions=0,
            oracle_exceptions=0,
            gate_error=None,
            gate_error_detail=None,
            canary_present=True,
            schema_valid=True,
            quality_check_passed=True,
            checked_at=checked_at,
        )
    )
    nop_job = JobSubmission(
        harbor_job_config={},
        credential_source=nop_job_source or nop_trial_source,
    )
    oracle_job = JobSubmission(
        harbor_job_config={},
        credential_source=oracle_job_source or oracle_trial_source,
    )
    session.add_all([nop_job, oracle_job])
    await session.flush()
    session.add_all(
        [
            ValidityGateRun(
                job_id=nop_job.job_id,
                task_id=task.task_id,
                digest=task.digest,
                rung=GateRung.NOP,
            ),
            ValidityGateRun(
                job_id=oracle_job.job_id,
                task_id=task.task_id,
                digest=task.digest,
                rung=GateRung.ORACLE,
                predecessor_job_id=nop_job.job_id,
            ),
            Job(job_id=nop_job.job_id, harbor_payload={}),
            Job(job_id=oracle_job.job_id, harbor_payload={}),
        ]
    )
    await session.flush()

    nop_trial = Trial(
        trial_id=uuid4(),
        job_id=nop_job.job_id,
        trial_name="eligibility-nop",
        task_id=task.task_id,
        task_name=f"{task.org}/{task.name}",
        task_digest=task.digest,
        agent_name="nop",
        credential_source=nop_trial_source,
        finished_at=checked_at,
        harbor_payload={},
    )
    oracle_trial = Trial(
        trial_id=uuid4(),
        job_id=oracle_job.job_id,
        trial_name="eligibility-oracle",
        task_id=task.task_id,
        task_name=f"{task.org}/{task.name}",
        task_digest=task.digest,
        agent_name="oracle",
        credential_source=oracle_trial_source,
        finished_at=checked_at,
        harbor_payload={},
    )
    history = GateHistory(
        digest=task.digest,
        task_id=task.task_id,
        checked_at=checked_at,
        outcome=GateOutcome.PASSING,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        n_rungs=2,
    )
    session.add_all([nop_trial, oracle_trial, history])
    await session.flush()

    nop_rung = GateHistoryRung(
        history_id=history.history_id,
        rung=GateRung.NOP,
        job_id=nop_job.job_id,
        job_credential_source=(
            nop_snapshot_source or nop_job_source or nop_trial_source
        ),
        trial_credential_source=nop_trial_source,
        reward=0.0,
        exceptions=0,
        n_trials=1,
    )
    oracle_rung = GateHistoryRung(
        history_id=history.history_id,
        rung=GateRung.ORACLE,
        job_id=oracle_job.job_id,
        job_credential_source=oracle_job_source or oracle_trial_source,
        trial_credential_source=oracle_trial_source,
        reward=1.0,
        exceptions=0,
        n_trials=1,
    )
    session.add_all([nop_rung, oracle_rung])
    await session.flush()
    session.add_all(
        [
            GateHistoryTrial(
                history_rung_id=nop_rung.history_rung_id,
                trial_id=nop_trial.trial_id,
            ),
            GateHistoryTrial(
                history_rung_id=oracle_rung.history_rung_id,
                trial_id=oracle_trial.trial_id,
            ),
        ]
    )
    await session.flush()
    await session.execute(
        sa.update(ValidityGateResult)
        .where(ValidityGateResult.task_id == task.task_id)
        .values(evidence_history_id=history.history_id)
    )
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(sa.text("SET CONSTRAINTS ALL DEFERRED"))
    if include_author_run:
        author_job = JobSubmission(
            kind="harbor_run",
            task_id=task.task_id,
            submitted_by=task.contributor_id,
            status=RunStatus.SUCCEEDED,
            harbor_job_config={},
        )
        session.add(author_job)
        await session.flush()
        session.add_all(
            [
                Job(job_id=author_job.job_id, harbor_payload={}),
                Trial(
                    trial_id=uuid4(),
                    job_id=author_job.job_id,
                    trial_name="author-smoke",
                    task_id=task.task_id,
                    task_name=f"{task.org}/{task.name}",
                    task_digest=task.digest,
                    agent_name="codex",
                    model_name="openai/gpt-5.6-terra",
                    submitted_by=task.contributor_id,
                    credential_source=CredentialSource.UNKNOWN,
                    finished_at=checked_at,
                    harbor_payload={},
                ),
            ]
        )
        await session.flush()
    return history


# --------------------------------------------------------------------------
# the state machine itself
# --------------------------------------------------------------------------










# --------------------------------------------------------------------------
# entry conditions
# --------------------------------------------------------------------------


























#: Collection-time ids must be deterministic: a `uuid4()` inside parametrize
#: makes every xdist worker collect DIFFERENT test ids, which aborts the
#: whole parallel suite with "Different tests were collected" (it took the
#: 2026-08-27 gate down). Any fixed UUID exercises the same behaviour.
_STRAY_RFQ_ID = UUID("00000000-0000-4000-8000-00000000c0de")




def test_submission_table_enforces_target_and_protects_rfq_history() -> None:
    constraints = {constraint.name for constraint in Submission.__table__.constraints}
    assert "ck_submissions_target_matches_rfq" in constraints
    rfq_fk = next(iter(Submission.__table__.c.rfq_id.foreign_keys))
    assert rfq_fk.ondelete == "RESTRICT"




















# --------------------------------------------------------------------------
# decisions
# --------------------------------------------------------------------------












# --------------------------------------------------------------------------
# over HTTP
# --------------------------------------------------------------------------


















