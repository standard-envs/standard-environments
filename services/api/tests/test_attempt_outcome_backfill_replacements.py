"""The attempt-outcome backfill failing the scored replacements graded from a trial
it fails, as ingest does once that failure is stored (#2524)."""

from __future__ import annotations

from uuid import UUID

import pytest
from test_attempt_outcome_backfill import FINISHED, _reward_rows, _trial

from ge_api.db.tables import Job, JobSubmission, Trial, TrialReward
from ge_api.services.attempt_outcome_backfill import (
    _replacements_failed_with,
    backfill_attempt_outcomes,
)
from ge_core.harbor.attempt_outcome import AGENT_NO_MODEL_CALLS, ATTEMPT_FAILURE_KEY
from ge_core.ports.runner import RunStatus


async def _batch_job(session, **fields) -> UUID:
    """A stored Batch job with its Job row, as sources and their replacements have."""
    job = JobSubmission(
        submitted_by="dev-admin",
        status=RunStatus.SUCCEEDED,
        environment="gcpbatch",
        harbor_job_config={"jobs": []},
        **fields,
    )
    session.add(job)
    await session.flush()
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    await session.flush()
    return job.job_id


async def _scored_in(session, trial: Trial, job_id: UUID) -> Trial:
    """Store *trial* in *job_id* with a scored reward."""
    trial.job_id = job_id
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id, dimension="reward", value=0.0, status="scored"
        )
    )
    await session.flush()
    return trial


UNNAMED = {"outcome": "unknown", "trial_id": None}


@pytest.mark.parametrize(("source_trials", "expected"), [(1, "errored"), (2, "scored")])
async def test_a_replacement_naming_no_trial_fails_only_with_a_one_trial_source(
    session, users, source_trials, expected
) -> None:
    """Ingest reads an unnamed source's trial only when its job ran one, so the backfill
    fails such a replacement with its source only then (#2524)."""
    source = await _batch_job(session)
    for usage in [0, 412][:source_trials]:
        await _scored_in(session, _trial(usage), source)
    replacement = await _batch_job(
        session, source_agent_job_id=source, source_agent_provenance=UNNAMED
    )
    graded = await _scored_in(session, _trial(412), replacement)

    await backfill_attempt_outcomes(session)

    assert {row[1] for row in await _reward_rows(session, graded.trial_id)} == {
        expected
    }


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "apply"])
async def test_a_replacement_failed_with_its_source_is_not_classified_again(
    session, users, dry_run
) -> None:
    """A replacement failed with its source earlier in the same page keeps the source's
    failure, as ingest stores it, and is not counted a second time."""
    source = await _batch_job(session)
    failed = await _scored_in(session, _trial(0, trial_id=UUID(int=1)), source)
    replacement = await _batch_job(
        session, source_agent_job_id=source, source_agent_provenance=UNNAMED
    )
    step = {
        "agent_execution": FINISHED,
        "agent_result": {"n_input_tokens": 412, "n_output_tokens": 30},
        "step_name": "tests",
        "exception_info": {
            "exception_type": "NonZeroAgentExitCodeError",
            "exception_message": "hooks.json: Permission denied",
        },
    }
    graded = await _scored_in(
        session,
        _trial(412, trial_id=UUID(int=2), payload_extra={"step_results": [step]}),
        replacement,
    )

    report = await backfill_attempt_outcomes(session, dry_run=dry_run)

    assert report.reclassified_trial_ids == [failed.trial_id]
    assert report.replacement_trial_ids == [graded.trial_id]
    if not dry_run:
        await session.refresh(graded)
        assert (
            graded.harbor_payload[ATTEMPT_FAILURE_KEY]["code"] == AGENT_NO_MODEL_CALLS
        )


async def test_a_dry_run_adds_each_replacement_it_finds_to_the_shared_set(
    session, users
) -> None:
    """A dry run keeps one set of the trials it would fail, so no failure copies it;
    copying it per failure took 22 s for 20,000 failures (2026-11-21)."""
    source = await _batch_job(session)
    trial = await _scored_in(session, _trial(0), source)
    replacement = await _batch_job(
        session, source_agent_job_id=source, source_agent_provenance=UNNAMED
    )
    graded = await _scored_in(session, _trial(412), replacement)
    done: set[UUID] = set()

    found = await _replacements_failed_with(session, trial, done=done)

    assert found == [graded.trial_id]
    assert done == {trial.trial_id, graded.trial_id}


async def test_a_failed_trial_with_no_job_leaves_other_jobs_scores(
    session, users
) -> None:
    """A failed trial stored without a job is no job's source, so an ordinary job that
    names no source keeps its scores."""
    orphan = _trial(0)
    session.add(orphan)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=orphan.trial_id, dimension="reward", value=0.0, status="scored"
        )
    )
    await session.flush()
    ordinary = await _scored_in(session, _trial(412), await _batch_job(session))

    report = await backfill_attempt_outcomes(session)

    assert report.reclassified_trial_ids == [orphan.trial_id]
    assert {row[1] for row in await _reward_rows(session, ordinary.trial_id)} == {
        "scored"
    }


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "apply"])
async def test_a_job_scoped_pass_reports_the_replacements_failed_with_its_source(
    session, users, dry_run
) -> None:
    """A pass scoped to the source's job names the replacement in another job that it
    fails with the source, and a dry run names the same one while writing nothing."""
    source = await _batch_job(session)
    await _scored_in(session, _trial(0), source)
    replacement = await _batch_job(
        session, source_agent_job_id=source, source_agent_provenance=UNNAMED
    )
    graded = await _scored_in(session, _trial(412), replacement)

    report = await backfill_attempt_outcomes(session, job_id=source, dry_run=dry_run)

    assert report.replacement_trial_ids == [graded.trial_id]
    assert {row[1] for row in await _reward_rows(session, graded.trial_id)} == {
        "scored" if dry_run else "errored"
    }


async def test_a_failed_trial_fails_its_retries_and_theirs_in_one_write(
    session, users
) -> None:
    """A retry of the failed trial and a retry of that retry, both scored before the
    backfill, are errored with it and named in the report."""
    source = await _batch_job(session)
    failed = await _scored_in(session, _trial(0), source)
    retry = await _scored_in(
        session,
        _trial(412),
        await _batch_job(session, retry_of_trial_id=failed.trial_id),
    )
    nested = await _scored_in(
        session,
        _trial(412),
        await _batch_job(session, retry_of_trial_id=retry.trial_id),
    )

    report = await backfill_attempt_outcomes(session)

    assert report.reclassified_trial_ids == [failed.trial_id]
    assert report.replacement_trial_ids == [retry.trial_id, nested.trial_id]
    for trial in (retry, nested):
        assert {row[1] for row in await _reward_rows(session, trial.trial_id)} == {
            "errored"
        }


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "apply"])
async def test_a_replacement_failed_before_its_source_is_not_listed_again(
    session, users, dry_run
) -> None:
    """A failed replacement that sorts before its source is failed on its own first,
    so neither a dry run nor apply lists it again under the source."""
    source = await _batch_job(session)
    failed = await _scored_in(session, _trial(0, trial_id=UUID(int=2)), source)
    replacement = await _scored_in(
        session,
        _trial(0, trial_id=UUID(int=1)),
        await _batch_job(session, retry_of_trial_id=failed.trial_id),
    )

    report = await backfill_attempt_outcomes(session, dry_run=dry_run)

    assert report.reclassified_trial_ids == [replacement.trial_id, failed.trial_id]
    assert report.replacement_trial_ids == []
