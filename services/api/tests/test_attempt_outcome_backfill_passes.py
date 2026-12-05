"""The attempt-outcome backfill's transactional passes: job promotion, the rescore of
a failed graded agent error, and the repair of a graded timeout."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from attempt_outcome_backfill_support import FINISHED, _trial
from session_reads_support import _db

from ge_api.db.tables import JobSubmission, Trial, TrialReward
from ge_api.services import attempt_outcome_backfill
from ge_api.services.attempt_outcome_backfill import (
    _backfill_graded_agent_errors,
    _locked_submissions,
    _promote_graded_jobs,
    _rescore_failed_graded_agent_errors,
    backfill_attempt_outcomes,
)
from ge_core.harbor.attempt_outcome import (
    AGENT_ENVIRONMENT_ERROR,
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    SCORE_REASON_KEY,
    TIMEOUT_ZERO_KEY,
)
from ge_core.models.trial import RewardStatus
from ge_core.ports.runner import RunStatus

#: The agent timeout's text in a stored failure, as ingest writes it.
TIMED_OUT = "AgentTimeoutError: Agent execution timed out after 600.0 seconds"
#: The failure ingest stores on an attempt it failed for that timeout.
FAILURE: dict[str, Any] = {
    "phase": "agent",
    "code": AGENT_ENVIRONMENT_ERROR,
    "message": TIMED_OUT,
    "retryable": True,
}
#: The outcome and failure ingest stores on such an attempt.
FAILED_ATTEMPT = {ATTEMPT_OUTCOME_KEY: "failed", ATTEMPT_FAILURE_KEY: FAILURE}
#: When a graded trial finished, as the stored row and its payload both say.
FINISHED_AT = datetime(2026, 9, 3, 17, 33, 38, tzinfo=UTC)


def _patching(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `patch_payload` set and clear keys on the row, as the UPDATE does."""

    async def apply(
        session: Any, row: Any, keys: Any = None, *, clear: Any = (), guard: Any = ()
    ) -> bool:
        """Set *keys* and drop *clear* on the row's payload."""
        kept = {
            key: value
            for key, value in (row.harbor_payload or {}).items()
            if key not in clear
        }
        row.harbor_payload = {**kept, **(keys or {})}
        return True

    monkeypatch.setattr(attempt_outcome_backfill, "patch_payload", apply)


def _demoting(
    monkeypatch: pytest.MonkeyPatch, every_failed: Collection[UUID] = ()
) -> None:
    """Make the demotion rule find every attempt failed in the *every_failed* jobs."""

    async def jobs_failed(session: Any, job_ids: Sequence[UUID]) -> set[UUID]:
        """The *every_failed* jobs among *job_ids*."""
        return set(every_failed) & set(job_ids)

    monkeypatch.setattr(
        attempt_outcome_backfill, "jobs_with_every_attempt_failed", jobs_failed
    )


def _no_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every helper that fails a trial or its retries raise when called."""

    async def barred(*_args: Any, **_kwargs: Any) -> Any:
        """Raises: no trial in this walk has retries to fail."""
        raise AssertionError("this walk must not fail a trial or its retries")

    for name in (
        "fail_stored_attempt",
        "fail_replacements",
        "replacements_failed_with",
    ):
        monkeypatch.setattr(attempt_outcome_backfill, name, barred)


def _failed_job(
    *, error: str | None = TIMED_OUT, job_id: UUID | None = None, **changes: Any
) -> JobSubmission:
    """A `harbor_run` job that failed on its agent's error, *changes* applied last."""
    job = JobSubmission(
        job_id=job_id or uuid4(),
        kind="harbor_run",
        status=RunStatus.FAILED,
        terminal_status=RunStatus.FAILED,
        failure_stage="agent",
        failure_reason=AGENT_ENVIRONMENT_ERROR,
        failure_retryable=True,
        last_error=error,
        terminal_error=error,
        harbor_job_config={},
    )
    for name, value in changes.items():
        setattr(job, name, value)
    return job


async def _promoted(
    monkeypatch: pytest.MonkeyPatch,
    jobs: Sequence[JobSubmission],
    *,
    counted: Collection[UUID] | None,
    failures: dict[UUID, set[str]] | None = None,
    stored: Sequence[tuple[UUID, str | None, str | None]] = (),
    every_failed: Collection[UUID] = (),
) -> list[UUID]:
    """Promote *jobs*, each holding its trial's failure unless *failures* says
    otherwise; *counted* is read only for a job that passes the error check."""
    _demoting(monkeypatch, every_failed)
    own = failures if failures is not None else {j.job_id: {TIMED_OUT} for j in jobs}
    session = _db(
        scalars={} if counted is None else {"job_submissions.job_id": list(counted)},
        executes={"trials.job_id": list(stored)},
    )
    return await _promote_graded_jobs(session, {j.job_id: j for j in jobs}, own)


async def test_the_locked_submissions_are_keyed_by_job_id() -> None:
    """Each submission the lock query returns is found under its own job id."""
    first, second = _failed_job(), _failed_job()
    session = _db(scalars={"job_submissions": [first, second]})

    locked = await _locked_submissions(session, [uuid4()])

    assert locked == {first.job_id: first, second.job_id: second}


async def test_a_failed_job_with_a_counted_trial_is_promoted_with_its_errors_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The job succeeds and its failure stage, reason and error columns are emptied."""
    job = _failed_job()

    promoted = await _promoted(monkeypatch, [job], counted=[job.job_id])

    assert promoted == [job.job_id]
    assert (job.status, job.terminal_status) == (RunStatus.SUCCEEDED,) * 2
    assert (job.failure_stage, job.failure_reason, job.failure_retryable) == (None,) * 3
    assert (job.last_error, job.terminal_error) == (None, None)


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"kind": "batch_run"}, id="not-a-harbor-run"),
        pytest.param({"status": RunStatus.SUCCEEDED}, id="not-failed"),
        pytest.param({"last_error": "runner lost its VM"}, id="last-error-is-another"),
        pytest.param(
            {"terminal_error": "runner lost its VM"}, id="terminal-error-is-another"
        ),
    ],
)
async def test_a_job_that_is_not_a_failed_harbor_run_with_its_failure_is_kept(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]
) -> None:
    """Another kind or status, or an error no attempt repeats, leaves the job alone."""
    job = _failed_job(**changes)
    before = (job.status, job.kind, job.last_error, job.terminal_error)

    promoted = await _promoted(monkeypatch, [job], counted=None)

    assert promoted == []
    assert (job.status, job.kind, job.last_error, job.terminal_error) == before


async def test_a_job_whose_submission_was_not_locked_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job a trial names but the lock query did not return is not promoted."""
    promoted = await _promoted(
        monkeypatch, [], counted=None, failures={uuid4(): {TIMED_OUT}}
    )

    assert promoted == []


async def test_a_job_with_no_counted_trial_stays_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error that repeats the failure is not enough: a counted trial is needed."""
    job = _failed_job()

    promoted = await _promoted(monkeypatch, [job], counted=[])

    assert promoted == []
    assert (job.status, job.last_error) == (RunStatus.FAILED, TIMED_OUT)


async def test_a_job_whose_every_attempt_failed_stays_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job the demotion rule would fail again stays failed, counted trial or not."""
    job = _failed_job()

    promoted = await _promoted(
        monkeypatch, [job], counted=[job.job_id], every_failed=[job.job_id]
    )

    assert promoted == []
    assert job.status == RunStatus.FAILED


async def test_a_failure_stored_on_the_trials_lets_the_job_error_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job error that repeats a stored attempt failure, not a fresh one, lets the
    job promote."""
    job = _failed_job()
    stored = [(job.job_id, TIMED_OUT, AGENT_ENVIRONMENT_ERROR)]

    promoted = await _promoted(
        monkeypatch,
        [job],
        counted=[job.job_id],
        failures={job.job_id: set()},
        stored=stored,
    )

    assert promoted == [job.job_id]


async def test_a_job_error_that_is_a_stored_attempts_code_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored failure with no message still counts under its code."""
    job = _failed_job(error=AGENT_ENVIRONMENT_ERROR)

    promoted = await _promoted(
        monkeypatch,
        [job],
        counted=[job.job_id],
        failures={job.job_id: set()},
        stored=[(job.job_id, None, AGENT_ENVIRONMENT_ERROR)],
    )

    assert promoted == [job.job_id]


async def test_every_stored_attempt_of_a_job_counts_not_only_the_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job error repeating the first of two stored failures still passes."""
    job = _failed_job()
    stored = [
        (job.job_id, TIMED_OUT, AGENT_ENVIRONMENT_ERROR),
        (job.job_id, "runner lost its VM", "runner_error"),
    ]

    promoted = await _promoted(
        monkeypatch,
        [job],
        counted=[job.job_id],
        failures={job.job_id: set()},
        stored=stored,
    )

    assert promoted == [job.job_id]


async def test_a_failed_job_that_stored_no_error_is_promoted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job that failed only on a timeout scored 0 stores no error, so nothing
    blocks it."""
    job = _failed_job(error=None)

    promoted = await _promoted(
        monkeypatch, [job], counted=[job.job_id], failures={job.job_id: set()}
    )

    assert promoted == [job.job_id]


async def test_the_promoted_jobs_are_the_counted_ones_in_job_id_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of three jobs given unsorted, the two with a counted trial come back in job
    id order."""
    jobs = [_failed_job(job_id=UUID(int=n)) for n in (8, 5, 1)]

    promoted = await _promoted(monkeypatch, jobs, counted=[UUID(int=8), UUID(int=1)])

    assert promoted == [UUID(int=1), UUID(int=8)]


def _failed_graded(
    *,
    usage: int = 7,
    finished: bool = True,
    extra: dict[str, Any] | None = None,
    job_id: UUID | None = None,
) -> Trial:
    """A trial ingest failed on its agent's timeout though the grader scored it 0.8."""
    trial = _trial(
        usage=usage,
        job_id=job_id,
        extra={
            **FAILED_ATTEMPT,
            "finished_at": FINISHED["finished_at"],
            "_ge_evidence_authority": "host_attested",
            "verifier_result": {"rewards": {"reward": 0.8}},
            **(extra or {}),
        },
    )
    trial.job_id = job_id
    trial.finished_at = FINISHED_AT if finished else None
    return trial


def _failed_row(trial: Trial, dimension: str = "reward") -> TrialReward:
    """The reward row ingest rewrote to `agent_failed` when it failed the attempt."""
    return TrialReward(
        trial_id=trial.trial_id,
        dimension=dimension,
        value=None,
        status=RewardStatus.ERRORED,
        error="AgentTimeoutError",
        attempts=1,
        kind="agent_failed",
    )


def _rescoring(
    trials: Sequence[Trial],
    rows: Sequence[TrialReward] = (),
    jobs: Sequence[JobSubmission] = (),
    *,
    counted: Collection[UUID] = (),
) -> Any:
    """A session for the rescore pass: *trials* match its failure query, with their
    reward *rows*, the locked *jobs* and the *counted* ones; a rollback restores all."""
    return _db(
        tracked=[*trials, *rows, *jobs],
        scalars={
            "trials.trial_id": [trial.trial_id for trial in trials],
            "trials": list(trials),
            "trial_rewards": list(rows),
            "job_submissions": list(jobs),
            "job_submissions.job_id": list(counted),
        },
        executes={"trials.job_id": []},
    )


async def test_no_failed_graded_trial_rescores_nothing() -> None:
    """With no trial to rescore the pass stops, so its other reads are never made."""
    session = _db(scalars={"trials.trial_id": []})

    result = await _rescore_failed_graded_agent_errors(
        session, job_id=uuid4(), dry_run=False
    )

    assert result == ([], [])


async def test_a_trial_ingest_failed_on_a_graded_timeout_is_rescored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its stored failure clears and its `agent_failed` rows get the grade back."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    trial = _failed_graded()
    row = _failed_row(trial)

    result = await _rescore_failed_graded_agent_errors(
        _rescoring([trial], [row]), job_id=None, dry_run=False
    )

    assert result == ([trial.trial_id], [])
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert ATTEMPT_FAILURE_KEY not in trial.harbor_payload
    assert (row.value, row.status, row.error, row.kind) == (
        0.8,
        RewardStatus.SCORED,
        None,
        None,
    )


async def test_only_the_agent_failed_rows_the_grade_names_get_it_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row ingest did not rewrite, or one the grade lacks, stays as stored."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    trial = _failed_graded(
        extra={"verifier_result": {"rewards": {"reward": 0.8, "style": 0.9}}}
    )
    rewritten, unnamed = _failed_row(trial), _failed_row(trial, "quality")
    kept = TrialReward(
        trial_id=trial.trial_id,
        dimension="style",
        value=0.5,
        status=RewardStatus.SCORED,
        error=None,
        attempts=None,
        kind=None,
    )

    await _rescore_failed_graded_agent_errors(
        _rescoring([trial], [rewritten, unnamed, kept]), job_id=None, dry_run=False
    )

    assert (rewritten.value, rewritten.status) == (0.8, RewardStatus.SCORED)
    assert (unnamed.value, unnamed.status) == (None, RewardStatus.ERRORED)
    assert (kept.value, kept.status) == (0.5, RewardStatus.SCORED)


async def test_the_job_of_a_rescored_trial_is_promoted_when_its_error_is_the_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The job error repeats the rescored attempt's message, so the job succeeds."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    job = _failed_job()
    trial = _failed_graded(job_id=job.job_id)
    session = _rescoring([trial], [_failed_row(trial)], [job], counted=[job.job_id])

    result = await _rescore_failed_graded_agent_errors(
        session, job_id=None, dry_run=False
    )

    assert result == ([trial.trial_id], [job.job_id])
    assert job.status == RunStatus.SUCCEEDED


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(
            {
                "extra": {
                    ATTEMPT_FAILURE_KEY: {**FAILURE, "code": "agent_no_model_calls"}
                }
            },
            id="not-an-agent-environment-error",
        ),
        pytest.param(
            {
                "usage": 0,
                "extra": {
                    "exception_info": {"exception_type": "AgentTimeoutError"},
                    ATTEMPT_FAILURE_KEY: {**FAILURE, "code": "agent_no_model_calls"},
                },
            },
            id="failed-for-no-model-calls-with-the-timeout-in-the-payload",
        ),
        pytest.param(
            {
                "extra": {
                    ATTEMPT_FAILURE_KEY: {**FAILURE, "message": "RuntimeError: boom"}
                }
            },
            id="an-error-harbor-does-not-count",
        ),
        pytest.param({"finished": False}, id="unfinished"),
        pytest.param({"extra": {"_ge_evidence_authority": "absent"}}, id="no-evidence"),
        pytest.param(
            {"extra": {"_ge_evidence_reason": "batch_grader_incomplete"}},
            id="grader-attested-incomplete",
        ),
        pytest.param(
            {"extra": {"verifier_result": {"rewards": {}}}}, id="no-primary-reward"
        ),
        pytest.param({"usage": 0}, id="agent-made-no-model-call"),
    ],
)
async def test_a_failed_trial_whose_grade_does_not_count_keeps_its_failure(
    monkeypatch: pytest.MonkeyPatch, build: dict[str, Any]
) -> None:
    """Each reason the grade cannot count leaves the failure and its rows as stored."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    trial = _failed_graded(**build)
    row = _failed_row(trial)

    result = await _rescore_failed_graded_agent_errors(
        _rescoring([trial], [row]), job_id=None, dry_run=False
    )

    assert result == ([], [])
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    assert (row.status, row.kind) == (RewardStatus.ERRORED, "agent_failed")


async def test_a_rescored_trial_with_no_job_is_counted_beside_one_that_has_a_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trial with no job adds no failure entry, so the other trial's job is still
    promoted."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    job = _failed_job()
    loose, owned = _failed_graded(), _failed_graded(job_id=job.job_id)
    session = _rescoring(
        [loose, owned], [_failed_row(loose)], [job], counted=[job.job_id]
    )

    result = await _rescore_failed_graded_agent_errors(
        session, job_id=None, dry_run=False
    )

    assert result == ([loose.trial_id, owned.trial_id], [job.job_id])


@pytest.mark.parametrize("dry_run", [False, True])
async def test_a_dry_run_rolls_the_rescore_back_and_an_apply_keeps_it(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """Both name the rescored trial; a dry run's rollback leaves its payload and row as
    stored, an apply keeps the rescore."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    trial = _failed_graded()
    row = _failed_row(trial)
    session = _rescoring([trial], [row])

    rescored, _ = await _rescore_failed_graded_agent_errors(
        session, job_id=None, dry_run=dry_run
    )

    assert rescored == [trial.trial_id]
    assert [s.rollback.await_count for s in session.savepoints] == [int(dry_run)]
    assert (ATTEMPT_FAILURE_KEY in trial.harbor_payload, row.kind) == (
        (True, "agent_failed") if dry_run else (False, None)
    )


def _graded_timeout(
    *,
    usage: int = 7,
    finished: bool = True,
    extra: dict[str, Any] | None = None,
    job_id: UUID | None = None,
) -> Trial:
    """A finished trial whose agent timed out and whose grader still scored it 0.8."""
    trial = _trial(
        usage=usage,
        job_id=job_id,
        extra={
            "finished_at": FINISHED["finished_at"],
            "_ge_evidence_authority": "host_attested",
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "verifier_result": {"rewards": {"reward": 0.8}},
            SCORE_REASON_KEY: NO_ANSWER,
            **(extra or {}),
        },
    )
    trial.exception_type = "AgentTimeoutError"
    trial.job_id = job_id
    trial.finished_at = FINISHED_AT if finished else None
    return trial


def _scored_row(
    trial: Trial,
    dimension: str = "reward",
    value: float | None = 0.8,
    status: RewardStatus = RewardStatus.SCORED,
) -> TrialReward:
    """A reward row the grader stored for *trial*."""
    return TrialReward(
        trial_id=trial.trial_id,
        dimension=dimension,
        value=value,
        status=status,
        error=None,
        attempts=None,
        kind=None,
    )


def _repairing(
    trials: Sequence[Trial],
    rows: Sequence[TrialReward] = (),
    jobs: Sequence[JobSubmission] = (),
    *,
    counted: Collection[UUID] = (),
    stored: Sequence[tuple[UUID, str | None, str | None]] = (),
) -> Any:
    """A session for the timeout repair: *trials*, their reward *rows*, the locked
    *jobs*, *counted* ones and *stored* failures; a rollback restores the first 3."""
    return _db(
        tracked=[*trials, *rows, *jobs],
        scalars={
            "trials": list(trials),
            "trial_rewards": list(rows),
            "job_submissions": list(jobs),
            "job_submissions.job_id": list(counted),
        },
        executes={"trials.job_id": list(stored)},
    )


async def test_a_graded_timeout_whose_grade_was_stored_has_its_error_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its exception type and stale score reason clear; no reward row is added."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    trial = _graded_timeout()
    session = _repairing([trial], [_scored_row(trial)])

    result = await _backfill_graded_agent_errors(
        session, trial_ids=[trial.trial_id], dry_run=False
    )

    assert result == ([trial.trial_id], [])
    assert trial.exception_type is None
    assert SCORE_REASON_KEY not in trial.harbor_payload
    session.add.assert_not_called()


async def test_the_job_of_a_repaired_timeout_is_promoted_when_it_stored_no_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A graded timeout adds no failure message, so a job with no error succeeds."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    job = _failed_job(error=None)
    trial = _graded_timeout(job_id=job.job_id)
    session = _repairing([trial], [_scored_row(trial)], [job], counted=[job.job_id])

    result = await _backfill_graded_agent_errors(
        session, trial_ids=[trial.trial_id], dry_run=False
    )

    assert result == ([trial.trial_id], [job.job_id])
    assert job.status == RunStatus.SUCCEEDED


@pytest.mark.parametrize("repeated", [False, True])
async def test_a_job_error_blocks_a_repaired_timeout_unless_a_stored_attempt_repeats_it(
    monkeypatch: pytest.MonkeyPatch, repeated: bool
) -> None:
    """The job promotes only when a failure stored on its trials repeats its error."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    job = _failed_job()
    trial = _graded_timeout(job_id=job.job_id)
    stored = [(job.job_id, TIMED_OUT, AGENT_ENVIRONMENT_ERROR)] if repeated else []
    session = _repairing(
        [trial], [_scored_row(trial)], [job], counted=[job.job_id], stored=stored
    )

    _, jobs = await _backfill_graded_agent_errors(
        session, trial_ids=[trial.trial_id], dry_run=False
    )

    assert jobs == ([job.job_id] if repeated else [])


async def test_a_timeout_the_verifier_left_without_a_reward_is_scored_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The verifier started and wrote nothing, so a scored 0 `reward` row is added."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    trial = _graded_timeout(
        extra={
            "verifier_result": None,
            "verifier": {"started_at": FINISHED["started_at"]},
        }
    )
    session = _repairing([trial])

    repaired, _ = await _backfill_graded_agent_errors(
        session, trial_ids=[trial.trial_id], dry_run=False
    )

    added = session.add.call_args.args[0]
    assert repaired == [trial.trial_id]
    assert (added.trial_id, added.dimension, added.value, added.status) == (
        trial.trial_id,
        "reward",
        0.0,
        RewardStatus.SCORED,
    )
    assert trial.harbor_payload[TIMEOUT_ZERO_KEY] is True
    assert trial.exception_type is None


async def test_the_timeout_backfill_skips_a_historical_output_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new scoring policy does not enlarge the historical zero repair."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    kind = "OutputTokenExceededError"
    trial = _graded_timeout(
        extra={
            "exception_info": {"exception_type": kind},
            "verifier_result": None,
            "verifier": {"started_at": FINISHED["started_at"]},
        }
    )
    trial.exception_type = kind
    session = _repairing([trial])

    assert await _backfill_graded_agent_errors(
        session, trial_ids=[trial.trial_id], dry_run=False
    ) == ([], [])
    session.add.assert_not_called()
    assert trial.exception_type == kind


@pytest.mark.parametrize("stored_rows", [False, True])
async def test_a_zero_ingest_marked_is_trusted_and_adds_a_row_only_when_none_exist(
    monkeypatch: pytest.MonkeyPatch, stored_rows: bool
) -> None:
    """The mark alone makes the timeout score 0; its scored 0 row is added only if
    missing."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    trial = _graded_timeout(
        extra={"verifier_result": {"rewards": {}}, TIMEOUT_ZERO_KEY: True}
    )
    rows = [_scored_row(trial, value=0.0)] if stored_rows else []
    session = _repairing([trial], rows)

    repaired, _ = await _backfill_graded_agent_errors(
        session, trial_ids=[trial.trial_id], dry_run=False
    )

    assert repaired == [trial.trial_id]
    assert session.add.call_count == (0 if stored_rows else 1)


async def test_a_trial_with_no_exception_type_is_not_repaired_but_frees_its_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its zero row is added and its job promoted, but it is not counted repaired."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    job = _failed_job(error=None)
    trial = _graded_timeout(
        job_id=job.job_id,
        extra={
            "verifier_result": None,
            "verifier": {"started_at": FINISHED["started_at"]},
        },
    )
    trial.exception_type = None
    session = _repairing([trial], [], [job], counted=[job.job_id])

    result = await _backfill_graded_agent_errors(
        session, trial_ids=[trial.trial_id], dry_run=False
    )

    assert result == ([], [job.job_id])
    assert session.add.call_count == 1


async def test_a_repaired_timeout_with_no_job_is_counted_beside_one_that_has_a_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trial with no job adds no failure entry, so the other trial's job is still
    promoted."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    job = _failed_job(error=None)
    loose, owned = _graded_timeout(), _graded_timeout(job_id=job.job_id)
    session = _repairing(
        [loose, owned], [_scored_row(loose)], [job], counted=[job.job_id]
    )

    result = await _backfill_graded_agent_errors(
        session, trial_ids=[loose.trial_id, owned.trial_id], dry_run=False
    )

    assert result == ([loose.trial_id, owned.trial_id], [job.job_id])


@pytest.mark.parametrize(
    "build",
    [
        pytest.param({"finished": False}, id="unfinished"),
        pytest.param({"extra": {ATTEMPT_OUTCOME_KEY: "failed"}}, id="already-failed"),
        pytest.param({"extra": {"_ge_evidence_authority": "absent"}}, id="no-evidence"),
        pytest.param(
            {"extra": {"verifier_result": {"rewards": {}}}},
            id="no-reward-and-no-verifier-run",
        ),
        pytest.param(
            {"extra": {"verifier_result": None}}, id="no-result-and-no-verifier-run"
        ),
        pytest.param(
            {
                "extra": {
                    "verifier_result": {"rewards": {}},
                    "verifier": {"started_at": FINISHED["started_at"]},
                }
            },
            id="verifier-left-an-empty-result-not-a-null-one",
        ),
        pytest.param({"usage": 0}, id="agent-made-no-model-call"),
    ],
)
async def test_a_timeout_that_is_not_a_counted_grade_keeps_its_exception_type(
    monkeypatch: pytest.MonkeyPatch, build: dict[str, Any]
) -> None:
    """Each reason the timeout cannot be counted leaves the trial and its rows alone."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    trial = _graded_timeout(**build)
    session = _repairing([trial], [_scored_row(trial)])

    result = await _backfill_graded_agent_errors(
        session, trial_ids=[trial.trial_id], dry_run=False
    )

    assert result == ([], [])
    assert trial.exception_type == "AgentTimeoutError"
    session.add.assert_not_called()


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param([], id="no-rows"),
        pytest.param([("reward", None, RewardStatus.SCORED)], id="a-row-with-no-value"),
        pytest.param([("reward", 0.8, RewardStatus.ERRORED)], id="an-errored-row"),
        pytest.param([("style", 0.8, RewardStatus.SCORED)], id="no-primary-reward-row"),
        pytest.param(
            [
                ("reward", 0.8, RewardStatus.SCORED),
                ("style", 0.5, RewardStatus.ERRORED),
            ],
            id="one-errored-row-among-scored",
        ),
    ],
)
async def test_a_timeout_without_a_complete_stored_grade_is_left(
    monkeypatch: pytest.MonkeyPatch, rows: list[tuple[str, float | None, RewardStatus]]
) -> None:
    """Every stored row must be scored with a value, and one must be the primary
    `reward`; else the timeout is left."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    trial = _graded_timeout()
    stored = [_scored_row(trial, *row) for row in rows]

    result = await _backfill_graded_agent_errors(
        _repairing([trial], stored), trial_ids=[trial.trial_id], dry_run=False
    )

    assert result == ([], [])
    assert trial.exception_type == "AgentTimeoutError"


@pytest.mark.parametrize("dry_run", [False, True])
async def test_a_dry_run_rolls_the_repair_back_and_an_apply_keeps_it(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """Both name the repaired trial; a dry run's rollback leaves its timeout and score
    reason as stored, an apply keeps the repair."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    trial = _graded_timeout()
    session = _repairing([trial], [_scored_row(trial)])

    repaired, _ = await _backfill_graded_agent_errors(
        session, trial_ids=[trial.trial_id], dry_run=dry_run
    )

    assert repaired == [trial.trial_id]
    assert [s.rollback.await_count for s in session.savepoints] == [int(dry_run)]
    assert (trial.exception_type, SCORE_REASON_KEY in trial.harbor_payload) == (
        ("AgentTimeoutError", True) if dry_run else (None, False)
    )


async def test_an_error_inside_the_repair_reverts_its_rows_with_no_rollback_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flush that raises leaves the repaired trial as stored, as the session's own
    rollback would, and the pass never awaits its explicit rollback."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    trial = _graded_timeout()
    session = _repairing([trial], [_scored_row(trial)])
    session.flush.side_effect = RuntimeError("flush failed")

    with pytest.raises(RuntimeError, match="flush failed"):
        await _backfill_graded_agent_errors(
            session, trial_ids=[trial.trial_id], dry_run=False
        )

    assert [s.rollback.await_count for s in session.savepoints] == [0]
    assert (trial.exception_type, SCORE_REASON_KEY in trial.harbor_payload) == (
        "AgentTimeoutError",
        True,
    )


@pytest.mark.parametrize("dry_run", [False, True])
async def test_a_dry_run_drops_the_zero_row_it_added_and_an_apply_keeps_it(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """A timeout with no reward row is scored 0 in both runs; a dry run's rollback also
    drops that row and its mark, an apply keeps them."""
    _patching(monkeypatch)
    _demoting(monkeypatch)
    trial = _graded_timeout(
        extra={
            "verifier_result": None,
            "verifier": {"started_at": FINISHED["started_at"]},
        }
    )
    session = _repairing([trial])

    repaired, _ = await _backfill_graded_agent_errors(
        session, trial_ids=[trial.trial_id], dry_run=dry_run
    )

    assert repaired == [trial.trial_id]
    assert session.add.call_count == 1
    assert [row.dimension for row in session.added] == ([] if dry_run else ["reward"])
    assert (trial.exception_type, TIMEOUT_ZERO_KEY in trial.harbor_payload) == (
        ("AgentTimeoutError", False) if dry_run else (None, True)
    )


@pytest.mark.parametrize("dry_run", [False, True])
async def test_the_walk_reports_both_passes_and_spares_a_rescored_trials_retries(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """The repair pass's jobs come first; a rescored trial's retries are not walked."""
    # One `trials` list answers both passes' queries (the double cannot see where
    # clauses); each pass's own guards keep the other's trial out.
    _patching(monkeypatch)
    _demoting(monkeypatch)
    _no_retries(monkeypatch)
    repair_job = _failed_job(error=None, job_id=UUID(int=9))
    rescore_job = _failed_job(job_id=UUID(int=2))
    timed_out = _graded_timeout(job_id=repair_job.job_id)
    stored = _failed_graded(job_id=rescore_job.job_id)
    graded = _scored_row(timed_out)
    session = _db(
        tracked=[timed_out, stored, graded, repair_job, rescore_job],
        scalars={
            "trials": [timed_out, stored],
            "trials.trial_id": [stored.trial_id],
            "trial_rewards": [graded],
            "job_submissions": [repair_job, rescore_job],
            "job_submissions.job_id": [repair_job.job_id, rescore_job.job_id],
        },
        executes={
            "trials.trial_id": [(timed_out.trial_id, True), (stored.trial_id, False)],
            "trials.job_id": [],
        },
    )

    report = await backfill_attempt_outcomes(
        session,
        dry_run=dry_run,
        include_stored_failures=True,
        include_graded_timeouts=True,
    )

    assert report.graded_agent_error_trial_ids == [timed_out.trial_id]
    assert report.rescored_agent_exit_trial_ids == [stored.trial_id]
    assert report.repaired_job_ids == [repair_job.job_id, rescore_job.job_id]
    assert report.replacement_trial_ids == []
    # Each pass rolls its own savepoint back on a dry run.
    assert [s.rollback.await_count for s in session.savepoints] == [int(dry_run)] * 2
    assert (
        [job.status for job in (repair_job, rescore_job)],
        timed_out.exception_type,
        ATTEMPT_FAILURE_KEY in stored.harbor_payload,
    ) == (
        ([RunStatus.FAILED] * 2, "AgentTimeoutError", True)
        if dry_run
        else ([RunStatus.SUCCEEDED] * 2, None, False)
    )
