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


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (source, target)
        for source in ReviewState
        for target in ReviewState
        if target not in ALLOWED_TRANSITIONS[source]
    ],
)
async def test_every_illegal_transition_is_refused(
    session, users, bundle_storage, tmp_path, pass_gate, source, target
) -> None:
    """All 39 illegal pairs, not a sample of them.

    Includes the self-transitions (`accepted -> accepted`) and, importantly,
    every escape from a terminal state: a rejected submission that can be
    quietly flipped to accepted is a hole in the audit trail.
    """
    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    submission.state = source
    await session.flush()

    with pytest.raises(IllegalTransition) as caught:
        await transition(session, submission, target)

    assert caught.value.source is source
    assert caught.value.target is target
    # The refusal names the alternatives, because a contributor reads it.
    assert caught.value.allowed == sorted(s.value for s in ALLOWED_TRANSITIONS[source])


@pytest.mark.parametrize(
    ("source", "target"),
    [
        # Sorted: the targets are a frozenset, and hash-order iteration
        # differs per process (PYTHONHASHSEED), so unsorted cases collect in
        # different orders across xdist workers and abort the parallel suite.
        (source, target)
        for source, targets in ALLOWED_TRANSITIONS.items()
        for target in sorted(targets, key=lambda state: state.value)
    ],
)
async def test_every_legal_transition_is_allowed(
    session, users, bundle_storage, tmp_path, pass_gate, source, target
) -> None:
    """The other half: nothing legal is accidentally blocked."""
    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    submission.state = source
    await session.flush()

    await transition(session, submission, target)
    assert submission.state is target


async def test_transition_keeps_the_task_in_step(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    """`tasks.state` and `submissions.state` describe one lifecycle.

    Letting them diverge would have the catalog and the review queue disagree
    about whether a task is accepted.
    """
    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    await transition(session, submission, ReviewState.IN_REVIEW)

    task = await session.get(Task, submission.task_id)
    assert task.state is ReviewState.IN_REVIEW


async def test_terminal_states_record_a_decision_time(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    await transition(session, submission, ReviewState.IN_REVIEW)
    assert submission.decided_at is None
    await transition(session, submission, ReviewState.ACCEPTED)
    assert submission.decided_at is not None


# --------------------------------------------------------------------------
# entry conditions
# --------------------------------------------------------------------------


async def test_submission_requires_a_passing_validity_gate(
    session, users, bundle_storage, tmp_path
) -> None:
    """`validated` is machine-earned (SPEC 3.4).

    Nothing reaches a human reviewer until a do-nothing agent has scored 0.0
    and the oracle has scored 1.0. This is the check rl-studio had no
    equivalent of, and it is why reviewers are not the ones discovering that a
    task measures nothing.
    """
    task = await _task(session, bundle_storage, tmp_path)
    with pytest.raises(IllegalTransition):
        await open_submission(session, CONTRIBUTOR, task.task_id)


async def test_submission_requires_the_author_to_complete_an_ordinary_run(
    session, users, bundle_storage, tmp_path
) -> None:
    task = await _task(session, bundle_storage, tmp_path)
    await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.UNKNOWN,
        oracle_trial_source=CredentialSource.UNKNOWN,
        include_author_run=False,
    )

    with pytest.raises(AuthoredRunRequired, match="run this authored task"):
        await open_submission(session, CONTRIBUTOR, task.task_id)


async def test_accepted_task_cannot_be_submitted_again(
    session, users, bundle_storage, tmp_path
) -> None:
    """An imported benchmark task is accepted; submitting it must not reopen it."""
    admin = Principal(user_id=users["admin"], role=Role.ADMIN)
    task = (
        await ingest_bundle(
            session,
            bundle_storage,
            admin,
            write_bundle(tmp_path / "benchmark", name="bench/widget"),
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
        )
    ).task
    assert task.state is ReviewState.ACCEPTED
    await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.UNKNOWN,
        oracle_trial_source=CredentialSource.UNKNOWN,
    )

    with pytest.raises(IllegalTransition, match="'accepted' to 'submitted'"):
        await open_submission(session, admin, task.task_id)

    await session.refresh(task)
    assert task.state is ReviewState.ACCEPTED
    assert await session.scalar(sa.select(sa.func.count()).select_from(Submission)) == 0


async def test_resubmitting_an_accepted_task_names_its_state_over_http(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """Review of the benchmark-acceptance PR: the 409 said the validity gate had
    not passed, which is not why an accepted task is refused."""
    admin = Principal(user_id=users["admin"], role=Role.ADMIN)
    task = (
        await ingest_bundle(
            session,
            bundle_storage,
            admin,
            write_bundle(tmp_path / "benchmark", name="bench/widget"),
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
        )
    ).task
    await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.UNKNOWN,
        oracle_trial_source=CredentialSource.UNKNOWN,
    )
    await session.commit()

    response = await client.post(
        "/review/submissions",
        json={"task_id": str(task.task_id), "target": "review_only"},
        headers=as_user("dev-admin"),
    )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "'accepted' to 'submitted'" in detail
    assert "validity gate" not in detail


async def test_a_contributor_cannot_submit_someone_elses_task(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    task = await _task(session, bundle_storage, tmp_path)
    await pass_gate(task.task_id)
    other = Principal(user_id="dev-lab", role=Role.LAB)
    with pytest.raises(ReviewForbidden):
        await open_submission(session, other, task.task_id)


async def test_one_submission_per_task_version(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    """A resubmission is a new digest, a new version, a new submission.

    That is what makes review history immutable without SCD-2 tables, and the
    unique constraint on `submissions.task_id` is what enforces it.
    """
    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    with pytest.raises(ReviewForbidden):
        await open_submission(session, CONTRIBUTOR, submission.task_id)


async def test_existing_submission_refusal_survives_incomplete_current_evidence(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    gate = await session.get(ValidityGateResult, submission.task_id)
    assert gate is not None
    gate.evidence_history_id = None
    await session.flush()
    await session.refresh(gate)

    with pytest.raises(ReviewForbidden, match="already has submission"):
        await open_submission(session, CONTRIBUTOR, submission.task_id)


async def test_nonpassing_gate_guard_still_precedes_existing_submission_refusal(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    gate = await session.get(ValidityGateResult, submission.task_id)
    assert gate is not None
    gate.quality_check_passed = False
    await session.flush()
    await session.refresh(gate)

    with pytest.raises(IllegalTransition):
        await open_submission(session, CONTRIBUTOR, submission.task_id)


async def test_submission_defaults_to_review_only(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    task = await _task(session, bundle_storage, tmp_path)
    await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.UNKNOWN,
        oracle_trial_source=CredentialSource.UNKNOWN,
    )

    submission = await open_submission(session, CONTRIBUTOR, task.task_id)

    assert submission.target is SubmissionTarget.REVIEW_ONLY
    stored = await session.get(Submission, submission.submission_id)
    assert stored is not None
    assert stored.target is SubmissionTarget.REVIEW_ONLY


async def test_submission_persists_declared_catalog_target(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    task = await _task(session, bundle_storage, tmp_path)
    await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.OWNER_KEYS,
        oracle_trial_source=CredentialSource.OWNER_KEYS,
    )

    submission = await open_submission(
        session, CONTRIBUTOR, task.task_id, target=SubmissionTarget.CATALOG
    )

    assert submission.target is SubmissionTarget.CATALOG
    stored = await session.get(Submission, submission.submission_id)
    assert stored is not None
    assert stored.target is SubmissionTarget.CATALOG


@pytest.mark.parametrize(
    "visibility",
    [TaskVisibility.PRIVATE, TaskVisibility.SHARED, TaskVisibility.COLLABORATIVE],
)
async def test_review_only_refuses_work_that_is_not_public(
    session, users, bundle_storage, tmp_path, pass_gate, visibility
) -> None:
    """#908: review is the way to public, so private, shared and collaborative work
    saves without it; the refusal comes before the gate is even read."""
    task = await _task(session, bundle_storage, tmp_path)
    task.visibility = visibility
    await session.flush()

    with pytest.raises(PrivateWorkNotReviewed, match="only a public task"):
        await open_submission(session, CONTRIBUTOR, task.task_id)


async def test_a_catalog_submission_of_private_work_is_not_refused_as_private(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    """#908: a catalog submission is the request to go public, so private work may
    make one; only review-only review of non-public work is refused."""
    task = await _task(session, bundle_storage, tmp_path)
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.OWNER_KEYS,
        oracle_trial_source=CredentialSource.OWNER_KEYS,
    )

    submission = await open_submission(
        session, CONTRIBUTOR, task.task_id, target=SubmissionTarget.CATALOG
    )

    assert submission.target is SubmissionTarget.CATALOG


#: Collection-time ids must be deterministic: a `uuid4()` inside parametrize
#: makes every xdist worker collect DIFFERENT test ids, which aborts the
#: whole parallel suite with "Different tests were collected" (it took the
#: 2026-08-27 gate down). Any fixed UUID exercises the same behaviour.
_STRAY_RFQ_ID = UUID("00000000-0000-4000-8000-00000000c0de")


@pytest.mark.parametrize(
    ("target", "rfq_id", "message"),
    [
        (SubmissionTarget.RFQ, None, "requires rfq_id"),
        (SubmissionTarget.REVIEW_ONLY, _STRAY_RFQ_ID, "does not accept rfq_id"),
        (SubmissionTarget.CATALOG, _STRAY_RFQ_ID, "does not accept rfq_id"),
    ],
)
async def test_service_refuses_an_incoherent_submission_target(
    session, users, target, rfq_id, message
) -> None:
    with pytest.raises(SubmissionTargetError, match=message):
        await open_submission(
            session,
            CONTRIBUTOR,
            uuid4(),
            target=target,
            rfq_id=rfq_id,
        )


def test_submission_table_enforces_target_and_protects_rfq_history() -> None:
    constraints = {constraint.name for constraint in Submission.__table__.constraints}
    assert "ck_submissions_target_matches_rfq" in constraints
    rfq_fk = next(iter(Submission.__table__.c.rfq_id.foreign_keys))
    assert rfq_fk.ondelete == "RESTRICT"


@pytest.mark.parametrize(
    "source", [CredentialSource.BYO_OAUTH, CredentialSource.UNKNOWN]
)
async def test_review_only_accepts_exact_nonplatform_gate_evidence(
    session, users, bundle_storage, tmp_path, source
) -> None:
    task = await _task(session, bundle_storage, tmp_path)
    history = await _passing_history(
        session,
        task,
        nop_trial_source=source,
        oracle_trial_source=source,
    )
    evaluate, _ = _eligibility_api()

    result = await evaluate(session, task.task_id, SubmissionTarget.REVIEW_ONLY)

    assert result.target is SubmissionTarget.REVIEW_ONLY
    assert result.evidence_history_id == history.history_id


@pytest.mark.parametrize("target", [SubmissionTarget.RFQ, SubmissionTarget.CATALOG])
async def test_delivery_targets_require_and_accept_exact_platform_evidence(
    session, users, bundle_storage, tmp_path, target
) -> None:
    task = await _task(session, bundle_storage, tmp_path)
    history = await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.OWNER_KEYS,
        oracle_trial_source=CredentialSource.OWNER_KEYS,
    )
    evaluate, _ = _eligibility_api()

    result = await evaluate(session, task.task_id, target)

    assert result.target is target
    assert result.evidence_history_id == history.history_id


async def test_submission_eligibility_fails_closed_without_exact_history(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    task = await _task(session, bundle_storage, tmp_path)
    await pass_gate(task.task_id)
    evaluate, eligibility_error = _eligibility_api()

    with pytest.raises(eligibility_error) as caught:
        await evaluate(session, task.task_id, SubmissionTarget.REVIEW_ONLY)

    assert caught.value.code == "submission_evidence_incomplete"


async def test_submission_eligibility_rejects_job_trial_source_mismatch(
    session, users, bundle_storage, tmp_path
) -> None:
    task = await _task(session, bundle_storage, tmp_path)
    await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.BYO_OAUTH,
        oracle_trial_source=CredentialSource.OWNER_KEYS,
        nop_job_source=CredentialSource.OWNER_KEYS,
    )
    evaluate, eligibility_error = _eligibility_api()

    with pytest.raises(eligibility_error) as caught:
        await evaluate(session, task.task_id, SubmissionTarget.CATALOG)

    assert caught.value.code == "submission_evidence_mismatch"
    assert caught.value.rung is GateRung.NOP


@pytest.mark.parametrize(
    "source", [CredentialSource.BYO_OAUTH, CredentialSource.BYO_API_KEY]
)
async def test_delivery_target_accepts_matching_byo_evidence(
    session, users, bundle_storage, tmp_path, source: CredentialSource
) -> None:
    """**The 2026-08-26 ruling, at the enforcement point.**

    A submission whose gate evidence ran on the contributor's own credential is
    eligible for delivery. This test asserted the opposite until the principal
    overturned it: "that is a bad gate because thats the whole purpose of this
    is to run against credentials and share the wealth combine resources."

    Both BYO tiers, because the old rule refused them as a pair and a fix that
    only widened one would leave half the product still refused.
    """
    task = await _task(session, bundle_storage, tmp_path)
    history = await _passing_history(
        session,
        task,
        nop_trial_source=source,
        oracle_trial_source=source,
    )
    evaluate, _ = _eligibility_api()

    eligibility = await evaluate(session, task.task_id, SubmissionTarget.RFQ)

    assert eligibility.evidence_history_id == history.history_id
    assert eligibility.target is SubmissionTarget.RFQ


async def test_delivery_target_still_rejects_unattributed_evidence(
    session, users, bundle_storage, tmp_path
) -> None:
    """What genuinely remains ineligible: a run nobody attributed.

    The ruling removed every objection about *which* credential paid. It did
    not remove the objection to evidence with no recorded provenance at all --
    that is a claim about the receipt chain, and `unknown` has none. Without
    this test the widening would be indistinguishable from deleting the gate.
    """
    task = await _task(session, bundle_storage, tmp_path)
    await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.UNKNOWN,
        oracle_trial_source=CredentialSource.UNKNOWN,
    )
    evaluate, eligibility_error = _eligibility_api()

    with pytest.raises(eligibility_error) as caught:
        await evaluate(session, task.task_id, SubmissionTarget.RFQ)

    assert caught.value.code == "submission_evidence_not_platform"
    assert caught.value.rung is GateRung.NOP
    assert CredentialSource.UNKNOWN.value in str(caught.value)


async def test_delivery_eligibility_uses_frozen_not_mutated_live_provenance(
    session, users, bundle_storage, tmp_path
) -> None:
    """Eligibility reads the append-only snapshot, never the live columns.

    The frozen source is `unknown` and the live ones are mutated to `platform`.
    That pairing is deliberate: after the 2026-08-26 widening a BYO frozen
    source is *eligible*, so the old fixture no longer discriminated -- frozen
    and live would both have passed and the test would have gone green while
    reading entirely the wrong row. `unknown` is the tier that is still
    refused, which is what makes the refusal below evidence that the snapshot
    was read.
    """
    task = await _task(session, bundle_storage, tmp_path)
    history = await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.UNKNOWN,
        oracle_trial_source=CredentialSource.UNKNOWN,
    )
    job_ids = sa.select(GateHistoryRung.job_id).where(
        GateHistoryRung.history_id == history.history_id
    )
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id.in_(job_ids))
        .values(credential_source=CredentialSource.OWNER_KEYS)
    )
    await session.execute(
        sa.update(Trial)
        .where(Trial.task_id == task.task_id)
        .values(credential_source=CredentialSource.OWNER_KEYS)
    )
    await session.flush()
    evaluate, eligibility_error = _eligibility_api()

    with pytest.raises(eligibility_error) as caught:
        await evaluate(session, task.task_id, SubmissionTarget.CATALOG)

    assert caught.value.code == "submission_evidence_not_platform"
    assert caught.value.observed_trial_source is CredentialSource.UNKNOWN
    assert caught.value.observed_job_source is CredentialSource.UNKNOWN


async def test_gate_history_refuses_forged_provenance_snapshot(
    session, users, bundle_storage, tmp_path
) -> None:
    task = await _task(session, bundle_storage, tmp_path)
    savepoint = await session.begin_nested()

    with pytest.raises(DBAPIError, match="credential provenance mismatch"):
        await _passing_history(
            session,
            task,
            nop_trial_source=CredentialSource.BYO_OAUTH,
            oracle_trial_source=CredentialSource.BYO_OAUTH,
            nop_snapshot_source=CredentialSource.OWNER_KEYS,
        )

    await savepoint.rollback()


async def test_open_submission_snapshots_evidence_without_later_retargeting(
    session, users, bundle_storage, tmp_path
) -> None:
    task = await _task(session, bundle_storage, tmp_path)
    first = await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.UNKNOWN,
        oracle_trial_source=CredentialSource.UNKNOWN,
    )

    submission = await open_submission(session, CONTRIBUTOR, task.task_id)
    assert submission.evidence_history_id == first.history_id

    await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.OWNER_KEYS,
        oracle_trial_source=CredentialSource.OWNER_KEYS,
        checked_at=first.checked_at + timedelta(seconds=1),
    )
    await session.refresh(submission)
    assert submission.evidence_history_id == first.history_id


# --------------------------------------------------------------------------
# decisions
# --------------------------------------------------------------------------


async def test_a_contributor_cannot_review_their_own_work(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    """A rule about the calibration signal as much as about fairness.

    Judge-vs-GT agreement is worthless if the ground truth came from the person
    being measured.
    """
    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    await transition(session, submission, ReviewState.IN_REVIEW)

    self_reviewer = Principal(
        user_id="dev-contributor",
        role=Role.CONTRIBUTOR,
        capabilities=frozenset({Capability.CAN_REVIEW}),
    )
    with pytest.raises(ReviewForbidden):
        await decide(session, submission, self_reviewer, ReviewDecision.APPROVE)


async def test_reviewing_requires_the_capability(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    """`can_review` is a capability, not a role (SPEC 6.2)."""
    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    await transition(session, submission, ReviewState.IN_REVIEW)
    plain = Principal(user_id="dev-lab", role=Role.LAB)
    with pytest.raises(ReviewForbidden):
        await decide(session, submission, plain, ReviewDecision.APPROVE)


async def test_a_taken_submission_names_its_reviewer_never_their_account_id(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    """The refusal a second reviewer gets names who holds it, by saved name."""
    from ge_api.db.tables.identity import User

    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    await claim(session, submission, REVIEWER)
    second = Principal(
        user_id="dev-lab",
        role=Role.LAB,
        capabilities=frozenset({Capability.CAN_REVIEW}),
    )
    with pytest.raises(ReviewForbidden) as named:
        await claim(session, submission, second)
    assert str(named.value) == "already assigned to Dev Reviewer"

    await session.execute(
        sa.update(User).where(User.user_id == "dev-reviewer").values(display_name=None)
    )
    with pytest.raises(ReviewForbidden) as unnamed:
        await claim(session, submission, second)
    assert str(unnamed.value) == "already assigned to Unnamed"


async def test_approval_moves_the_submission_and_credits_the_contributor(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    """Reputation is stored as its inputs, and acceptance is one of them."""
    from ge_api.db.tables import Contributor

    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    await transition(session, submission, ReviewState.IN_REVIEW)

    review = await decide(
        session,
        submission,
        REVIEWER,
        ReviewDecision.APPROVE,
        summary="Clean task, good rubric.",
        comments=[("tests/reward.toml", "Consider weighting the second criterion.")],
        time_spent_seconds=420,
    )

    assert submission.state is ReviewState.ACCEPTED
    assert review.reviewer_id == "dev-reviewer"

    comments = list(
        await session.scalars(
            sa.select(ReviewComment).where(ReviewComment.review_id == review.review_id)
        )
    )
    assert [c.anchor for c in comments] == ["tests/reward.toml"]

    contributor = await session.get(Contributor, "dev-contributor")
    assert contributor.accepted_task_count == 1


async def test_request_changes_routes_back_to_draft(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    await transition(session, submission, ReviewState.IN_REVIEW)
    await decide(session, submission, REVIEWER, ReviewDecision.REQUEST_CHANGES)
    assert submission.state is ReviewState.CHANGES_REQUESTED

    # changes_requested -> draft is the only way out, and it closes the thread
    # rather than reopening it: the fix is a new digest.
    await transition(session, submission, ReviewState.DRAFT)
    assert submission.state is ReviewState.DRAFT
    with pytest.raises(IllegalTransition):
        await transition(session, submission, ReviewState.SUBMITTED)


# --------------------------------------------------------------------------
# over HTTP
# --------------------------------------------------------------------------


async def test_http_returns_structured_eligibility_conflict(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """The 409 body a client branches on, for evidence that is still refused.

    `unknown` rather than `byo_oauth` since the 2026-08-26 ruling -- a BYO
    submission now returns 201, which is what
    `test_byo_evidence_submits_over_http` asserts.

    The wire `code` is deliberately unchanged. It reads as
    `submission_evidence_not_platform` and now means "provenance was not
    recorded"; renaming a published contract is a separate decision from
    widening a policy, and doing both at once would break every client for a
    reason unrelated to the ruling.
    """
    task = await _task(session, bundle_storage, tmp_path)
    await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.UNKNOWN,
        oracle_trial_source=CredentialSource.UNKNOWN,
    )

    response = await client.post(
        "/review/submissions",
        json={"task_id": str(task.task_id), "target": "catalog"},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "submission_evidence_not_platform"
    assert detail["target"] == "catalog"
    assert detail["rung"] == "nop"
    assert detail["observed_trial_source"] == "unknown"
    assert detail["observed_job_source"] == "unknown"


async def test_byo_evidence_submits_over_http(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """The ruling, end to end: a BYO-evidenced catalog submission is created.

    The service-level test proves the predicate; this proves nothing between
    it and the HTTP boundary re-imposes the old rule -- a route that had
    its own `== platform` check would pass every test above and fail here.
    """
    task = await _task(session, bundle_storage, tmp_path)
    await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.BYO_OAUTH,
        oracle_trial_source=CredentialSource.BYO_OAUTH,
    )

    response = await client.post(
        "/review/submissions",
        json={"task_id": str(task.task_id), "target": "catalog"},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 201, response.text


@pytest.mark.parametrize(
    ("target", "rfq_id", "message"),
    [
        ("rfq", None, "requires rfq_id"),
        ("review_only", str(_STRAY_RFQ_ID), "does not accept rfq_id"),
        ("catalog", str(_STRAY_RFQ_ID), "does not accept rfq_id"),
    ],
)
async def test_http_refuses_an_incoherent_submission_target(
    client, users, target, rfq_id, message
) -> None:
    body = {"task_id": str(uuid4()), "target": target}
    if rfq_id is not None:
        body["rfq_id"] = rfq_id

    response = await client.post(
        "/review/submissions",
        json=body,
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert message in response.json()["detail"]


async def test_illegal_transition_over_http_is_a_409_with_alternatives(
    client, session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    """409 Conflict, not 400 and not 500.

    The request is well-formed and the caller is authorized; the resource is
    simply not in a state where the action applies. The body names the legal
    transitions because a contributor reads it.
    """
    payload = archive_dir(write_bundle(tmp_path / "b"))
    created = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", payload, "application/gzip")},
        headers=as_user("dev-contributor"),
    )
    task_id = created.json()["task"]["task_id"]
    task = await session.get(Task, task_id)
    await _passing_history(
        session,
        task,
        nop_trial_source=CredentialSource.UNKNOWN,
        oracle_trial_source=CredentialSource.UNKNOWN,
    )

    submitted = await client.post(
        "/review/submissions",
        json={"task_id": task_id},
        headers=as_user("dev-contributor"),
    )
    assert submitted.status_code == 201, submitted.text
    assert submitted.json()["target"] == "review_only"
    submission_id = submitted.json()["submission_id"]

    # `submitted -> accepted` skips `in_review`, which the machine forbids.
    decision = await client.post(
        f"/review/submissions/{submission_id}/decision",
        json={"decision": "approve"},
        headers=as_user("dev-reviewer"),
    )
    assert decision.status_code == 409, decision.text
    detail = decision.json()["detail"]
    assert detail["from"] == "submitted"
    assert detail["to"] == "accepted"
    assert detail["allowed"] == ["in_review"]

    # The legal route works.
    claimed = await client.post(
        f"/review/submissions/{submission_id}/claim", headers=as_user("dev-reviewer")
    )
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["state"] == "in_review"
    assert claimed.json()["assigned_reviewer_id"] == "dev-reviewer"

    approved = await client.post(
        f"/review/submissions/{submission_id}/decision",
        json={"decision": "approve", "summary": "Good."},
        headers=as_user("dev-reviewer"),
    )
    assert approved.status_code == 201, approved.text


async def test_review_queue_requires_the_capability(client, users) -> None:
    forbidden = await client.get("/review/queue", headers=as_user("dev-contributor"))
    assert forbidden.status_code == 403

    allowed = await client.get("/review/queue", headers=as_user("dev-reviewer"))
    assert allowed.status_code == 200

    # Admins hold every capability implicitly (`Principal.has`).
    admin = await client.get("/review/queue", headers=as_user("dev-admin"))
    assert admin.status_code == 200


async def test_queue_is_oldest_first(
    client, session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    """A newest-first queue grows a permanent tail nobody reaches."""
    for index in range(3):
        submission = await _submission(
            session, bundle_storage, tmp_path, pass_gate, name=f"acme/task-{index}"
        )
        assert submission.state is ReviewState.SUBMITTED

    response = await client.get("/review/queue", headers=as_user("dev-reviewer"))
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 3
    timestamps = [item["submitted_at"] for item in items]
    assert timestamps == sorted(timestamps)


async def test_submissions_are_hidden_from_unrelated_users(
    client, session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    sid = submission.submission_id

    assert (
        await client.get(f"/review/submissions/{sid}", headers=as_user("dev-lab"))
    ).status_code == 404
    assert (
        await client.get(
            f"/review/submissions/{sid}", headers=as_user("dev-contributor")
        )
    ).status_code == 200
    assert (
        await client.get(f"/review/submissions/{sid}", headers=as_user("dev-reviewer"))
    ).status_code == 200


async def test_review_row_survives_a_second_round(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    """Two verdicts, two rows.

    A mutable "current decision" column would lose the reason the contributor
    was asked to change anything in the first place.
    """
    submission = await _submission(session, bundle_storage, tmp_path, pass_gate)
    await transition(session, submission, ReviewState.IN_REVIEW)
    await decide(session, submission, REVIEWER, ReviewDecision.REQUEST_CHANGES)
    await transition(session, submission, ReviewState.DRAFT)
    await transition(session, submission, ReviewState.VALIDATED)
    await transition(session, submission, ReviewState.SUBMITTED)
    await transition(session, submission, ReviewState.IN_REVIEW)
    await decide(session, submission, REVIEWER, ReviewDecision.APPROVE)

    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(Review)
        .where(Review.submission_id == submission.submission_id)
    )
    assert count == 2


async def test_submission_count_is_one_per_task(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    await _submission(session, bundle_storage, tmp_path, pass_gate)
    total = await session.scalar(sa.select(sa.func.count()).select_from(Submission))
    assert total == 1
