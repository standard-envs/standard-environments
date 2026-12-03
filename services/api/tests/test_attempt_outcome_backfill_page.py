"""`backfill_attempt_outcomes`: which stored trials a pass fails, labels and reports."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from attempt_outcome_backfill_support import (
    NO_ANSWER_DETAILS,
    _refused,
    _resolved,
    _trial,
)
from session_reads_support import _db

from ge_api.db.tables import Job, JobSubmission, Trial
from ge_api.services import attempt_outcome_backfill
from ge_api.services.attempt_outcome_backfill import (
    AttemptOutcomeBackfillReport,
    _gateway_requests,
    backfill_attempt_outcomes,
)
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    GATEWAY_USAGE_KEY,
)
from ge_core.ports.identity import Role

#: An agent failure an earlier pass stored, as ingest writes it.
STORED_FAILURE = {
    ATTEMPT_OUTCOME_KEY: "failed",
    ATTEMPT_FAILURE_KEY: {
        "phase": "agent",
        "code": "agent_no_model_calls",
        "message": None,
        "retryable": True,
    },
}
#: Details the grader stored for a judged answer.
JUDGED_DETAILS = {"reward": {"score": 1.0, "criteria": [], "note": "answered"}}
RETRY = uuid4()


def _writers(
    monkeypatch: pytest.MonkeyPatch,
    *,
    dry_run: bool,
    own: int = 0,
    errored: int = 0,
    retries: Sequence[UUID] = (),
) -> None:
    """Stand in for the retry helpers: those of the path not taken raise if called.
    Failing a trial errors *own* rewards, failing its retries *errored*."""

    async def retries_only(
        session: Any, trial: Trial, failure: Any, *, replaced: list, jobs: set
    ) -> int:
        """Fail *trial*'s retries as apply does and return the rewards errored."""
        replaced.extend(retries)
        jobs.add(trial.job_id)
        return errored

    async def trial_and_retries(
        session: Any, trial: Trial, failure: Any, *, replaced: list, jobs: set
    ) -> int:
        """Fail *trial* and its retries, as apply does for one no pass has failed."""
        return own + await retries_only(
            session, trial, failure, replaced=replaced, jobs=jobs
        )

    async def preview(
        session: Any, trial: Trial, failure: Any, *, stamped: dict, cleared: Any
    ) -> list[UUID]:
        """The retries apply would fail, each added to `stamped` as the read does."""
        stamped[trial.trial_id] = failure
        stamped.update(dict.fromkeys(retries, failure))
        return list(retries)

    async def barred(*_args: Any, **_kwargs: Any) -> Any:
        """Raises: the pass calls this helper only on the path not taken."""
        raise AssertionError("this path must not make this call")

    monkeypatch.setattr(
        attempt_outcome_backfill,
        "fail_stored_attempt",
        barred if dry_run else trial_and_retries,
    )
    monkeypatch.setattr(
        attempt_outcome_backfill,
        "fail_replacements",
        barred if dry_run else retries_only,
    )
    monkeypatch.setattr(
        attempt_outcome_backfill,
        "replacements_failed_with",
        preview if dry_run else barred,
    )


async def _walk(
    trials: list[Trial],
    *,
    rows: list[tuple[UUID, bool]] | None = None,
    scalar: Any = None,
    get: dict[Any, Any] | None = None,
    **options: Any,
) -> tuple[AttemptOutcomeBackfillReport, Any]:
    """Run a pass over *trials*; `rows` is the page it selects (every trial unstamped
    by default), `scalar` the answer to the label's UPDATE or check."""
    page = rows if rows is not None else [(t.trial_id, True) for t in trials]
    session = _db(scalars={"trials": trials}, get=get, chain=page)
    # The SQL builders `_stored_refusal_clause` and `_stored_no_answer_clause` cannot be
    # pinned without a database test (CLAUDE.md Tests 5) or a SQL-text assert (STA-264
    # brief), both barred; `scalar` stands in.
    if scalar is not None:
        session.scalar = AsyncMock(return_value=scalar)
    return await backfill_attempt_outcomes(session, **options), session


async def _no_tree(trial_id: UUID) -> Any:
    """A tree lookup that raises, for walks that must open no tree."""
    raise AssertionError("this trial is labelled from its stored payload alone")


def _retained(monkeypatch: pytest.MonkeyPatch, details: dict | None) -> None:
    """Make every retained tree read as *details*."""

    def read(resolved: Any, *, validate: Any) -> dict | None:
        """The details of one retained tree."""
        return details

    monkeypatch.setattr(attempt_outcome_backfill, "read_retained_reward_details", read)


def _batch_trial() -> tuple[Trial, dict[Any, Any]]:
    """A batch-attested trial with tokens used, and the rows its reads find."""
    job_id = uuid4()
    trial = _trial(
        usage=5, job_id=job_id, extra={"_ge_evidence_authority": "batch_attested"}
    )
    rows = {
        JobSubmission: {job_id: JobSubmission(job_id=job_id, harbor_job_config={})},
        Job: {job_id: Job(job_id=job_id, harbor_job_id=uuid4())},
    }
    return trial, rows


@pytest.mark.parametrize(
    ("usage", "answered"),
    [
        ({"requests": 5, "failed_requests": 2}, 3),
        ({"requests": 2, "failed_requests": 5}, 0),
        ({"requests": 4}, 4),
        ({"requests": 4, "failed_requests": "2"}, None),
        ({"requests": 4, "failed_requests": True}, None),
        ({"failed_requests": 2}, None),
        ({"requests": "4"}, None),
        ({"requests": True}, None),
        ("not a dict", None),
    ],
)
def test_the_gateway_count_is_the_requests_a_model_answered(
    usage: Any, answered: int | None
) -> None:
    """A refused request is no evidence of a call, and a malformed count is no count."""
    assert _gateway_requests({GATEWAY_USAGE_KEY: usage}) == answered


def test_a_payload_without_gateway_usage_has_no_request_count() -> None:
    """A trial the gateway never metered has no count, not zero."""
    assert _gateway_requests({}) is None


async def test_an_apply_pass_fails_the_trial_whose_agent_made_no_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero usage fails the trial and its retries; a trial that used tokens is left."""
    _writers(monkeypatch, dry_run=False, own=2, errored=1, retries=[RETRY])
    empty, used = _trial(usage=0), _trial(usage=7)

    report, session = await _walk([empty, used])

    assert report.considered == 2
    assert report.reclassified == 1
    assert report.reclassified_trial_ids == [empty.trial_id]
    assert report.rewards_errored == 3
    assert report.replacement_trial_ids == [RETRY]
    assert report.failed_job_ids == [empty.job_id]
    assert session.flush.await_count == 1


async def test_the_rewards_errored_add_up_and_the_failed_jobs_are_sorted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each failed trial adds its errored rewards, and its job is named in id order."""
    _writers(monkeypatch, dry_run=False, own=1, errored=2)
    first, second = _trial(job_id=UUID(int=8)), _trial(job_id=UUID(int=1))

    report, _ = await _walk([first, second])

    assert report.rewards_errored == 6
    assert report.failed_job_ids == [UUID(int=1), UUID(int=8)]


async def test_a_dry_run_lists_what_it_would_fail_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dry run reads the retries apply would fail, errors no reward, never flushes."""
    _writers(monkeypatch, dry_run=True, retries=[RETRY])
    empty = _trial(usage=0)

    report, session = await _walk([empty], dry_run=True)

    assert report.reclassified_trial_ids == [empty.trial_id]
    assert report.replacement_trial_ids == [RETRY]
    assert report.rewards_errored == 0
    assert session.flush.await_count == 0


async def test_a_trial_a_dry_run_already_failed_as_a_retry_is_not_listed_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Apply fails a retry with its source, so a dry run lists it once, as a retry."""
    source, retry = _trial(usage=0), _trial(usage=0)
    _writers(monkeypatch, dry_run=True, retries=[retry.trial_id])

    report, _ = await _walk([source, retry], dry_run=True)

    assert report.reclassified_trial_ids == [source.trial_id]
    assert report.replacement_trial_ids == [retry.trial_id]


async def test_a_trial_that_gained_an_outcome_since_the_page_was_read_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trial another writer stamped between the page and the walk is left alone."""
    _writers(monkeypatch, dry_run=False, errored=1)
    stamped = _trial(usage=0, extra={ATTEMPT_OUTCOME_KEY: "succeeded"})

    report, _ = await _walk([stamped])

    assert report.reclassified == 0
    assert report.rewards_errored == 0


async def test_a_stored_failure_walks_only_its_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trial an earlier pass failed is not classified again, only its retries are."""
    _writers(monkeypatch, dry_run=False, own=4, errored=2, retries=[RETRY])
    stored = _trial(usage=0, extra=STORED_FAILURE)

    report, _ = await _walk(
        [stored], rows=[(stored.trial_id, False)], include_stored_failures=True
    )

    assert report.considered == 1
    assert report.reclassified_trial_ids == []
    assert report.rewards_errored == 2
    assert report.replacement_trial_ids == [RETRY]


async def test_a_dry_run_lists_the_retries_of_a_stored_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dry run previews the retries a stored failure would fail, without writing."""
    _writers(monkeypatch, dry_run=True, retries=[RETRY])
    stored = _trial(usage=0, extra=STORED_FAILURE)

    report, _ = await _walk(
        [stored],
        rows=[(stored.trial_id, False)],
        dry_run=True,
        include_stored_failures=True,
    )

    assert report.replacement_trial_ids == [RETRY]
    assert report.reclassified_trial_ids == []


async def test_a_walked_trial_with_no_stored_agent_failure_fails_no_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stamped trial that did not fail on the agent has no failure to pass on."""
    _writers(monkeypatch, dry_run=False, errored=2, retries=[RETRY])
    succeeded = _trial(usage=3, extra={ATTEMPT_OUTCOME_KEY: "succeeded"})

    report, _ = await _walk(
        [succeeded], rows=[(succeeded.trial_id, False)], include_stored_failures=True
    )

    assert report.rewards_errored == 0
    assert report.replacement_trial_ids == []


async def test_score_reasons_are_left_alone_unless_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the option a stored refusal stays unlabelled and no update is made."""
    _writers(monkeypatch, dry_run=False)

    report, _ = await _walk([_trial(usage=5, extra=_refused())])

    assert report.refusal_trial_ids == []
    assert report.score_reasons_backfilled == 0


async def test_a_stored_refusal_is_labelled_without_reading_its_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal's label rests on the stored payload, so no retained tree is opened."""
    _writers(monkeypatch, dry_run=False)
    refused = _trial(usage=5, extra=_refused())

    report, session = await _walk(
        [refused],
        scalar=refused.trial_id,
        include_score_reasons=True,
        resolve=_no_tree,
    )

    assert report.refusal_trial_ids == [refused.trial_id]
    assert report.score_reasons_backfilled == 1
    session.refresh.assert_awaited_once_with(refused, ["harbor_payload"])


async def test_a_refusal_whose_update_did_not_land_is_not_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The report names a refusal only when its UPDATE matched a row."""
    _writers(monkeypatch, dry_run=False)
    refused = _trial(usage=5, extra=_refused())
    session = _db(scalars={"trials": [refused]}, chain=[(refused.trial_id, True)])
    session.scalar = AsyncMock(return_value=None)

    report = await backfill_attempt_outcomes(
        session, include_score_reasons=True, resolve=_no_tree
    )

    assert report.refusal_trial_ids == []
    assert report.score_reasons_backfilled == 0


@pytest.mark.parametrize("holds", [True, False])
async def test_a_dry_run_names_a_refusal_only_when_the_label_check_holds(
    monkeypatch: pytest.MonkeyPatch, holds: bool
) -> None:
    """A dry run lists a refusal when the stored rewards pass the label's check."""
    _writers(monkeypatch, dry_run=True)
    refused = _trial(usage=5, extra=_refused())

    report, _ = await _walk(
        [refused],
        scalar=holds,
        dry_run=True,
        include_score_reasons=True,
        resolve=_no_tree,
    )

    assert report.refusal_trial_ids == ([refused.trial_id] if holds else [])


async def test_unjudged_retained_details_label_a_trial_no_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch-attested zero whose retained details say no judge ran is no answer."""
    _writers(monkeypatch, dry_run=False)
    trial, rows = _batch_trial()
    resolved = _resolved()
    _retained(monkeypatch, NO_ANSWER_DETAILS)

    async def resolve(trial_id: UUID) -> Any:
        """The trial's stored tree."""
        return resolved

    report, _ = await _walk(
        [trial],
        scalar=trial.trial_id,
        get=rows,
        include_score_reasons=True,
        resolve=resolve,
    )

    assert report.no_answer_trial_ids == [trial.trial_id]
    assert report.score_reasons_backfilled == 1
    assert resolved.reference is not None
    resolved.reference.close.assert_awaited_once()


async def test_judged_retained_details_leave_a_trial_unlabelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Details that show a judged answer are no evidence the judge never ran."""
    _writers(monkeypatch, dry_run=False)
    trial, rows = _batch_trial()
    _retained(monkeypatch, JUDGED_DETAILS)

    async def resolve(trial_id: UUID) -> Any:
        """The trial's stored tree."""
        return _resolved()

    report, _ = await _walk(
        [trial], get=rows, include_score_reasons=True, resolve=resolve
    )

    assert report.no_answer_trial_ids == []
    assert report.score_reasons_backfilled == 0


async def test_the_default_resolver_opens_each_tree_as_the_backfill_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no resolver handed in, trees open as an admin and with no secret store."""
    _writers(monkeypatch, dry_run=False)
    trial, rows = _batch_trial()
    _retained(monkeypatch, NO_ANSWER_DETAILS)

    async def resolve_trial_artifacts(
        session: Any, principal: Any, trial_id: UUID, *, secrets: Any
    ) -> Any:
        """The tree, only for an admin reading it unscrubbed."""
        return _resolved() if principal.role is Role.ADMIN and secrets is None else None

    monkeypatch.setattr(
        attempt_outcome_backfill, "resolve_trial_artifacts", resolve_trial_artifacts
    )

    report, _ = await _walk(
        [trial], scalar=trial.trial_id, get=rows, include_score_reasons=True
    )

    assert report.no_answer_trial_ids == [trial.trial_id]


@pytest.mark.parametrize(
    ("limit", "selected", "exhausted"),
    [(None, 2, True), (2, 2, False), (2, 1, True), (3, 0, True)],
)
async def test_the_page_names_its_last_trial_and_whether_more_remain(
    monkeypatch: pytest.MonkeyPatch, limit: int | None, selected: int, exhausted: bool
) -> None:
    """A page that filled its limit may have more; an empty one has no last trial."""
    # The query's `limit`, job and cursor clauses run here but stay unpinned: pinning
    # them needs a database test (CLAUDE.md Tests 5) or a SQL-text assert (STA-264
    # brief), both barred. The page-size logic is what is pinned.
    _writers(monkeypatch, dry_run=False)
    trials = [_trial(usage=5) for _ in range(selected)]

    report, _ = await _walk(trials, limit=limit, job_id=uuid4(), after=uuid4())

    assert report.last_trial_id == (trials[-1].trial_id if trials else None)
    assert report.page_exhausted is exhausted
