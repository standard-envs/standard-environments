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

from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import Review, ReviewComment, Submission, Task
from ge_api.services.bundles import archive_dir, ingest_bundle
from ge_api.services.review import (
    IllegalTransition,
    ReviewForbidden,
    decide,
    open_submission,
    transition,
)
from ge_api.testing import as_user, write_bundle
from ge_core.models.review import (
    ALLOWED_TRANSITIONS,
    ReviewDecision,
    ReviewState,
    SubmissionTarget,
    SubmissionTargetError,
)
from ge_core.ports.identity import Capability, Principal, Role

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
    await pass_gate(task.task_id)
    return await open_submission(session, CONTRIBUTOR, task.task_id)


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
        (source, target)
        for source, targets in ALLOWED_TRANSITIONS.items()
        for target in targets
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


async def test_submission_defaults_to_review_only(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    task = await _task(session, bundle_storage, tmp_path)
    await pass_gate(task.task_id)

    submission = await open_submission(session, CONTRIBUTOR, task.task_id)

    assert submission.target is SubmissionTarget.REVIEW_ONLY
    stored = await session.get(Submission, submission.submission_id)
    assert stored is not None
    assert stored.target is SubmissionTarget.REVIEW_ONLY


async def test_submission_persists_declared_catalog_target(
    session, users, bundle_storage, tmp_path, pass_gate
) -> None:
    task = await _task(session, bundle_storage, tmp_path)
    await pass_gate(task.task_id)

    submission = await open_submission(
        session, CONTRIBUTOR, task.task_id, target=SubmissionTarget.CATALOG
    )

    assert submission.target is SubmissionTarget.CATALOG
    stored = await session.get(Submission, submission.submission_id)
    assert stored is not None
    assert stored.target is SubmissionTarget.CATALOG


@pytest.mark.parametrize(
    ("target", "rfq_id", "message"),
    [
        (SubmissionTarget.RFQ, None, "requires rfq_id"),
        (SubmissionTarget.REVIEW_ONLY, uuid4(), "does not accept rfq_id"),
        (SubmissionTarget.CATALOG, uuid4(), "does not accept rfq_id"),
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


@pytest.mark.parametrize(
    ("target", "rfq_id", "message"),
    [
        ("rfq", None, "requires rfq_id"),
        ("review_only", str(uuid4()), "does not accept rfq_id"),
        ("catalog", str(uuid4()), "does not accept rfq_id"),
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
    await pass_gate(task_id)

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
