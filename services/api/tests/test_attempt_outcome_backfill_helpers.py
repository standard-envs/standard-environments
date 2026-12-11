"""The attempt-outcome backfill's readers of stored payloads, rewards and evidence."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import pytest
from attempt_outcome_backfill_support import (
    NO_ANSWER_DETAILS,
    _refused,
    _resolved,
    _trial,
)
from session_reads_support import _db

from ge_api.db.tables import Job, JobSubmission, Trial, TrialReward
from ge_api.services import attempt_outcome_backfill
from ge_api.services.attempt_outcome_backfill import (
    _graded_failure_record,
    _repeats_failure,
    _retained_no_answer,
    _stored_failure_texts,
    _stored_refusal_zero,
    _stored_reward_errors,
    retained_evidence_validator,
    stored_failure,
)
from ge_cli_core.harbor.reward_errors import parse_reward_errors
from ge_core.harbor.attempt_outcome import (
    AGENT_ENVIRONMENT_ERROR,
    ATTEMPT_FAILURE_KEY,
    SCORE_REASON_KEY,
)
from ge_core.harbor.evidence import FilesystemEvidence
from ge_core.models.trial import RewardStatus

AUTHORITY = "_ge_evidence_authority"
TIMEOUT = "AgentTimeoutError"


def _job(job_id: UUID | None = None) -> Job:
    """The job row of *job_id*, its Harbor id set as ingest sets it."""
    return Job(job_id=job_id or uuid4(), harbor_job_id=uuid4())


def _inspectors(
    monkeypatch: pytest.MonkeyPatch, trial: Trial, job: Job, *, allowed: bool = True
) -> None:
    """Make each inspector answer with its own authority, and attest only the *trial*
    of *job* it is asked about, so a tree keeps its authority from the right one."""

    def batch(output: Any, *, expected_platform_job_id: Any, trial_ids: Any) -> dict:
        """The Batch grader's verdict on each trial."""
        bound = expected_platform_job_id == trial.job_id
        return {
            t: FilesystemEvidence(
                "batch_attested", None, allowed and bound and t == trial.trial_id
            )
            for t in trial_ids
        }

    def completed(
        output: Any,
        *,
        expected_platform_job_id: Any,
        expected_harbor_job_id: Any,
        trial_ids: Any,
    ) -> dict:
        """The host's verdict on each trial."""
        bound = (
            expected_platform_job_id == trial.job_id
            and expected_harbor_job_id == job.harbor_job_id
        )
        return {
            t: FilesystemEvidence(
                "host_attested", None, allowed and bound and t == trial.trial_id
            )
            for t in trial_ids
        }

    monkeypatch.setattr(attempt_outcome_backfill, "inspect_batch_runs", batch)
    monkeypatch.setattr(attempt_outcome_backfill, "inspect_completed_runs", completed)


@pytest.mark.parametrize(
    ("authority", "regrade", "attests"),
    [
        ("host_attested", False, True),
        ("batch_attested", False, True),
        ("legacy_unverified", False, False),
        ("absent", False, False),
        (None, False, False),
        ("absent", True, True),
        ("legacy_unverified", True, True),
        (None, True, True),
    ],
)
def test_a_stored_tree_attests_by_its_ingest_authority_or_a_scored_regrade(
    monkeypatch: pytest.MonkeyPatch,
    authority: str | None,
    regrade: bool,
    attests: bool,
) -> None:
    """A stored tree rests on the digest ingest recorded, so no inspector is asked."""

    def barred(*_args: Any, **_kwargs: Any) -> Any:
        """Raises: a stored tree is never re-inspected."""
        raise AssertionError("a stored tree must not be re-inspected")

    monkeypatch.setattr(attempt_outcome_backfill, "inspect_batch_runs", barred)
    monkeypatch.setattr(attempt_outcome_backfill, "inspect_completed_runs", barred)
    trial = _trial(extra={AUTHORITY: authority} if authority else {})

    validate = retained_evidence_validator(
        trial, _job(trial.job_id), _resolved(), regrade=regrade
    )

    assert validate() is attests


@pytest.mark.parametrize(
    ("authority", "regrade", "allowed", "keeps"),
    [
        ("batch_attested", False, True, True),
        ("host_attested", False, True, True),
        ("batch_attested", True, True, True),
        ("host_attested", True, True, False),
        ("batch_attested", False, False, False),
        ("host_attested", False, False, False),
    ],
)
def test_a_host_tree_is_re_inspected_under_the_authority_ingest_recorded(
    monkeypatch: pytest.MonkeyPatch,
    authority: str,
    regrade: bool,
    allowed: bool,
    keeps: bool,
) -> None:
    """A regrade is a Batch run whatever its row says; only that inspector reads it."""
    trial = _trial(extra={AUTHORITY: authority})
    job = _job(trial.job_id)
    _inspectors(monkeypatch, trial, job, allowed=allowed)

    validate = retained_evidence_validator(
        trial, job, _resolved(stored=False), regrade=regrade
    )

    assert validate() is keeps


@pytest.mark.parametrize(
    "payload",
    [
        {SCORE_REASON_KEY: "no_answer", AUTHORITY: "batch_attested"},
        _refused("batch_attested"),
        {AUTHORITY: "legacy_unverified"},
        {},
    ],
    ids=["has a reason", "scored refusal", "unattested", "no authority"],
)
async def test_a_trial_that_cannot_be_labelled_from_evidence_reads_no_tree(
    payload: dict,
) -> None:
    """A labelled, scored or unattested trial is left before any row or tree is read."""

    async def resolve(trial_id: UUID) -> Any:
        """A tree lookup the trial must not reach."""
        raise AssertionError("no tree is read for this trial")

    trial = _trial(usage=5, extra=payload)

    assert await _retained_no_answer(_db(), trial, resolve) is None


async def test_a_trial_of_a_protected_projection_has_no_public_score_reason() -> None:
    """The stored tree of a private original must not lend a public label."""
    trial = _trial(usage=5, extra={AUTHORITY: "host_attested"})
    submission = JobSubmission(
        job_id=trial.job_id,
        harbor_job_config={"_cli_evidence_projection": {"policy": "summary"}},
    )

    async def resolve(trial_id: UUID) -> Any:
        """A tree lookup the projection must not reach."""
        raise AssertionError("a protected projection reads no tree")

    session = _db(get={JobSubmission: {trial.job_id: submission}})

    assert await _retained_no_answer(session, trial, resolve) is None


async def test_a_trial_with_no_retained_tree_is_not_labelled() -> None:
    """Nothing resolved on this host or in the store means nothing to read."""
    trial = _trial(usage=5, extra={AUTHORITY: "batch_attested"})

    async def resolve(trial_id: UUID) -> None:
        """No tree is kept for the trial."""

    submission = JobSubmission(job_id=trial.job_id, harbor_job_config={})
    session = _db(get={JobSubmission: {trial.job_id: submission}})

    assert await _retained_no_answer(session, trial, resolve) is None


async def test_a_trial_whose_job_is_gone_is_not_labelled_and_its_tree_closed() -> None:
    """With no job row to re-attest against, the tree is closed and nothing is read."""
    trial = _trial(usage=5, extra={AUTHORITY: "batch_attested"})
    resolved = _resolved()

    async def resolve(trial_id: UUID) -> Any:
        """The trial's stored tree."""
        return resolved

    session = _db(get={JobSubmission: None, Job: None})

    assert await _retained_no_answer(session, trial, resolve) is None
    assert resolved.reference is not None
    resolved.reference.close.assert_awaited_once()


@pytest.mark.parametrize(
    ("details", "named"),
    [
        (NO_ANSWER_DETAILS, {"reward"}),
        (
            {**NO_ANSWER_DETAILS, "tool": NO_ANSWER_DETAILS["reward"]},
            {"reward", "tool"},
        ),
        (None, None),
        ({}, None),
        ({"reward": {"score": 1.0, "criteria": [], "note": "answered"}}, None),
    ],
    ids=["one dimension", "two dimensions", "unread", "empty", "judged"],
)
async def test_retained_details_name_the_dimensions_only_when_none_was_judged(
    monkeypatch: pytest.MonkeyPatch, details: dict | None, named: set | None
) -> None:
    """The dimensions the label will cover are exactly those details prove unjudged."""
    trial = _trial(usage=5, extra={AUTHORITY: "batch_attested"})

    def read(resolved: Any, *, validate: Any) -> dict | None:
        """The retained details of the trial's tree."""
        return details

    async def resolve(trial_id: UUID) -> Any:
        """The trial's stored tree."""
        return _resolved()

    monkeypatch.setattr(attempt_outcome_backfill, "read_retained_reward_details", read)
    session = _db(
        get={
            JobSubmission: {
                trial.job_id: JobSubmission(job_id=trial.job_id, harbor_job_config={})
            },
            Job: {trial.job_id: _job(trial.job_id)},
        }
    )

    assert await _retained_no_answer(session, trial, resolve) == named


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, True),
        ({SCORE_REASON_KEY: "no_answer"}, False),
        ({AUTHORITY: "absent"}, False),
        ({"exception_info": None, "finished_at": None}, False),
        ({"verifier_result": {"rewards": {"reward": 0.5}}}, False),
    ],
    ids=["refusal", "has a reason", "no evidence", "no refusal", "partial score"],
)
def test_only_a_stored_refusal_scored_zero_with_counted_evidence_is_labelled(
    changes: dict, expected: bool
) -> None:
    """The label ingest would write: no reason yet, counted evidence, a refusal at 0."""
    payload = {**_trial(usage=5, extra=_refused()).harbor_payload, **changes}

    assert _stored_refusal_zero(payload) is expected


def test_the_reward_error_sidecar_keeps_each_error_but_a_scored_agent_failure() -> None:
    """A score's `agent_failed` rewrite is no sidecar entry; any other error is one."""
    trial_id = uuid4()
    rows = [
        TrialReward(
            trial_id=trial_id,
            dimension="judge",
            status=RewardStatus.ERRORED,
            error="judge unavailable",
            attempts=3,
            kind="llm",
        ),
        TrialReward(
            trial_id=trial_id,
            dimension="reward",
            status=RewardStatus.ERRORED,
            error="aggregate of judge",
            attempts=0,
            kind="aggregate",
        ),
        TrialReward(
            trial_id=trial_id,
            dimension="tool",
            status=RewardStatus.ERRORED,
            error="the agent failed",
            attempts=0,
            kind="agent_failed",
        ),
        TrialReward(
            trial_id=trial_id, dimension="format", status=RewardStatus.SCORED, value=1.0
        ),
    ]

    sidecar = _stored_reward_errors(rows)

    assert sorted(parse_reward_errors(sidecar)) == ["judge", "reward"]
    assert {outcome["status"] for outcome in sidecar.values()} == {"errored"}


@pytest.mark.parametrize(
    ("failure", "kind", "rest"),
    [
        (
            {"message": f"{TIMEOUT}: agent timed out after 600s"},
            TIMEOUT,
            "agent timed out after 600s",
        ),
        ({"message": TIMEOUT}, TIMEOUT, ""),
        ({"message": f"{TIMEOUT}:   spaced   "}, TIMEOUT, "spaced"),
        ({"message": "Error: first: second"}, "Error", "first: second"),
        ({"message": None}, "", ""),
        ({}, "", ""),
        ("not an object", "", ""),
    ],
)
def test_a_stored_failure_splits_into_its_exception_type_and_message(
    failure: Any, kind: str, rest: str
) -> None:
    """`<type>: <message>` reads back as its two parts, empty when none was stored."""
    assert stored_failure({ATTEMPT_FAILURE_KEY: failure}) == (kind, rest)


def test_a_payload_with_no_stored_failure_has_no_type_or_message() -> None:
    """A trial that never failed reads back as empty strings."""
    assert stored_failure({}) == ("", "")


@pytest.mark.parametrize(
    "failure",
    [
        {"code": "oom", "message": f"{TIMEOUT}: timed out"},
        {"code": AGENT_ENVIRONMENT_ERROR, "message": "RuntimeError: boom"},
        {"code": AGENT_ENVIRONMENT_ERROR, "message": None},
        "not an object",
    ],
    ids=["other code", "uncounted type", "no message", "not an object"],
)
def test_a_stored_failure_that_harbor_does_not_count_is_not_rebuilt(
    failure: Any,
) -> None:
    """Only a counted exception under the environment-error code rebuilds a record."""
    assert _graded_failure_record({ATTEMPT_FAILURE_KEY: failure}) is None


def test_a_counted_stored_failure_rebuilds_the_agent_record_it_came_from() -> None:
    """The exception type GE wrote is read back as the record's exception."""
    payload = {
        ATTEMPT_FAILURE_KEY: {
            "code": AGENT_ENVIRONMENT_ERROR,
            "message": f"{TIMEOUT}: agent timed out after 600s",
        }
    }

    record = _graded_failure_record(payload)

    assert record is not None
    assert record["exception_info"] == {"exception_type": TIMEOUT}


async def test_the_failure_texts_of_a_job_are_its_attempts_messages_and_codes() -> None:
    """A job's texts are the non-empty messages and codes of all its failed attempts."""
    first, second = uuid4(), uuid4()
    rows = [
        (first, f"{TIMEOUT}: timed out", AGENT_ENVIRONMENT_ERROR),
        (first, None, "agent_no_model_calls"),
        (second, "", None),
    ]

    texts = await _stored_failure_texts(_db(chain=rows), [first, second])

    assert dict(texts) == {
        first: {
            f"{TIMEOUT}: timed out",
            AGENT_ENVIRONMENT_ERROR,
            "agent_no_model_calls",
        },
        second: set(),
    }


@pytest.mark.parametrize(
    ("error", "own", "repeats"),
    [
        pytest.param(None, {"anything"}, True, id="no-error"),
        pytest.param("", set(), True, id="empty-error"),
        pytest.param("boom", {"boom"}, True, id="a-message"),
        pytest.param("boom", {"other"}, False, id="another-message"),
        pytest.param("RuntimeError: boom", set(), False, id="another-type"),
        pytest.param(
            "RuntimeError: boom", {"RuntimeError"}, False, id="uncounted-type"
        ),
        pytest.param(TIMEOUT, {TIMEOUT}, True, id="the-type-equals-the-type"),
        pytest.param(f"{TIMEOUT}: timed out", {TIMEOUT}, True, id="own-holds-the-type"),
        pytest.param(
            TIMEOUT, {f"{TIMEOUT}: timed out"}, True, id="type-alone-in-a-message"
        ),
        pytest.param(
            TIMEOUT,
            {f"{TIMEOUT}: ran out", "runner lost its VM"},
            True,
            id="one-of-several",
        ),
        pytest.param(f"{TIMEOUT}: timed out", set(), False, id="nothing-repeats-it"),
        pytest.param(TIMEOUT, {f"{TIMEOUT}s: x"}, False, id="not-the-type"),
        pytest.param(
            TIMEOUT, {"OtherError: timed out"}, False, id="another-type-same-text"
        ),
        pytest.param(TIMEOUT, {"runner lost its VM"}, False, id="type-alone-unmatched"),
        pytest.param(
            f"{TIMEOUT}: timed out",
            {f"{TIMEOUT}: another"},
            False,
            id="another-message-of-the-type",
        ),
    ],
)
def test_a_job_error_repeats_an_attempts_failure_by_message_or_counted_type(
    error: str | None, own: set[str], repeats: bool
) -> None:
    """An empty error, its own message, or the counted type that opens it repeats."""
    assert _repeats_failure(error, own) is repeats


@pytest.mark.parametrize(
    ("exception_type", "detail", "retryable"),
    [
        ("JudgeCliStaleError", "judge_cli_stale: agy 0.1.0 is below 0.2.0", False),
        ("JudgeCliCheckFailedError", "judge_cli_check_failed: exit 1: boom", False),
        (
            "AddRewardkitDirError",
            "Failed to add the pinned rewardkit to environment.",
            True,
        ),
    ],
)
def test_single_step_verifier_exceptions_label_verifier_not_scored(
    exception_type: str, detail: str, retryable: bool
) -> None:
    """Single-step trials whose agent ran read as verifier_not_scored."""
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services.job_demotion import _trials_failure

    job = SimpleNamespace(
        job_id=uuid4(), retry_of_trial_id=None, source_agent_job_id=None
    )
    trial = SimpleNamespace(
        exception_type=exception_type,
        harbor_payload={
            "agent_result": {"n_input_tokens": 5},
            "agent_execution": {"finished_at": "2026-12-07T00:00:00Z"},
            "exception_info": {
                "exception_type": exception_type,
                "exception_message": detail,
            },
        },
    )

    failure = _trials_failure(job, [trial], reward_error=False)

    assert failure.stage == "grader"
    assert failure.reason == "verifier_not_scored"
    assert failure.retryable is retryable
    assert failure.error == f"{exception_type}: {detail}"
