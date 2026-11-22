"""The attempt-outcome backfill failing the replacements graded from a trial it fails,
as ingest does once that failure is stored (#2524, #2563)."""

from __future__ import annotations

from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from test_attempt_outcome_backfill import (
    FINISHED,
    _failed_split_agent_job,
    _failed_split_agent_trial,
    _reward_rows,
    _trial,
)

from ge_api.db.tables import Job, JobSubmission, Trial, TrialReward
from ge_api.services.attempt_outcome_backfill import backfill_attempt_outcomes
from ge_api.services.regrade import recorded_source_failures
from ge_api.services.replacement_failure import (
    fail_stored_attempt,
    replacements_failed_with,
)
from ge_core.harbor.attempt_outcome import (
    AGENT_ENVIRONMENT_ERROR,
    AGENT_NO_MODEL_CALLS,
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    VERIFIER_NOT_SCORED,
    AttemptFailure,
)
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


async def _grader_errored_in(session, trial: Trial, job_id: UUID) -> Trial:
    """Store *trial* in *job_id* with only the errored reward a failed judge leaves."""
    trial.job_id = job_id
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=None,
            status="errored",
            error="judge unavailable",
            kind="llm",
        )
    )
    await session.flush()
    return trial


UNNAMED = {"outcome": "unknown", "trial_id": None}


def _stored(failure: AttemptFailure) -> dict[str, object]:
    """The payload keys an earlier pass leaves on a trial it failed with *failure*."""
    return {ATTEMPT_OUTCOME_KEY: "failed", ATTEMPT_FAILURE_KEY: failure.projection()}


def _proven(agent: Trial) -> dict[str, object]:
    """The links `retry_grading_job` stores on a Batch replacement whose provenance
    verified *agent*'s retained output."""
    return {
        "source_agent_job_id": agent.job_id,
        "source_agent_provenance": {
            "outcome": "succeeded",
            "trial_id": str(agent.trial_id),
        },
    }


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


async def test_a_replacement_naming_its_source_trial_fails_with_it(
    session, users
) -> None:
    """A replacement naming its source trial fails with it though the source's job ran
    two trials; one naming the job's other trial stays scored."""
    source = await _batch_job(session)
    failed = await _scored_in(session, _trial(0), source)
    sibling = await _scored_in(session, _trial(412), source)

    async def graded_from(named: Trial) -> Trial:
        """A scored source-only replacement whose provenance names *named*."""
        provenance = {"outcome": "unknown", "trial_id": str(named.trial_id)}
        job = await _batch_job(
            session, source_agent_job_id=source, source_agent_provenance=provenance
        )
        return await _scored_in(session, _trial(412), job)

    graded = await graded_from(failed)
    other = await graded_from(sibling)

    report = await backfill_attempt_outcomes(session)

    assert report.reclassified_trial_ids == [failed.trial_id]
    assert report.replacement_trial_ids == [graded.trial_id]
    assert {row[1] for row in await _reward_rows(session, graded.trial_id)} == {
        "errored"
    }
    assert {row[1] for row in await _reward_rows(session, other.trial_id)} == {"scored"}


async def test_a_verifier_failure_leaves_its_agents_replacements_scored(
    session, users
) -> None:
    """Only an agent failure fails the replacements graded from that agent, so failing
    a source on its grader, as the grader-refusal backfill does, leaves them scored."""
    source = await _batch_job(session)
    failed = await _scored_in(session, _trial(412), source)
    graded = await _scored_in(
        session,
        _trial(412),
        await _batch_job(session, retry_of_trial_id=failed.trial_id),
    )
    replaced: list[UUID] = []
    failure = AttemptFailure("verifier", VERIFIER_NOT_SCORED, "judge refused", True)

    await fail_stored_attempt(session, failed, failure, replaced=replaced)

    assert replaced == []
    assert {row[1] for row in await _reward_rows(session, failed.trial_id)} == {
        "errored"
    }
    assert {row[1] for row in await _reward_rows(session, graded.trial_id)} == {
        "scored"
    }


async def test_a_dry_run_adds_each_replacement_it_finds_to_the_shared_set(
    session, users
) -> None:
    """A dry run keeps one record of the trials it would fail, with the failure each
    would store, and adds the source and each replacement it finds to it."""
    source = await _batch_job(session)
    trial = await _scored_in(session, _trial(0), source)
    replacement = await _batch_job(
        session, source_agent_job_id=source, source_agent_provenance=UNNAMED
    )
    graded = await _scored_in(session, _trial(412), replacement)
    stamped: dict[UUID, AttemptFailure] = {}
    failure = AttemptFailure("agent", AGENT_NO_MODEL_CALLS, None, False)

    found = await replacements_failed_with(session, trial, failure, stamped=stamped)

    assert found == [graded.trial_id]
    assert stamped == {trial.trial_id: failure, graded.trial_id: failure}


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
async def test_a_retry_whose_grade_all_errored_passes_its_source_failure_on(
    session, users, dry_run
) -> None:
    """Ingest of a retry walks up through an earlier retry whatever its rewards, so a
    retry with no score still fails with the source and so does its scored retry."""
    failed = await _scored_in(
        session, _trial(0, trial_id=UUID(int=1)), await _batch_job(session)
    )
    errored = await _grader_errored_in(
        session,
        _trial(412, trial_id=UUID(int=2)),
        await _batch_job(session, retry_of_trial_id=failed.trial_id),
    )
    nested = await _scored_in(
        session,
        _trial(412, trial_id=UUID(int=3)),
        await _batch_job(session, retry_of_trial_id=errored.trial_id),
    )

    report = await backfill_attempt_outcomes(session, dry_run=dry_run)

    assert report.reclassified_trial_ids == [failed.trial_id]
    assert report.replacement_trial_ids == [errored.trial_id, nested.trial_id]
    assert {row[1] for row in await _reward_rows(session, nested.trial_id)} == {
        "scored" if dry_run else "errored"
    }
    if not dry_run:
        for trial in (errored, nested):
            await session.refresh(trial)
            failure = trial.harbor_payload[ATTEMPT_FAILURE_KEY]
            assert failure["code"] == AGENT_NO_MODEL_CALLS


@pytest.mark.parametrize(
    ("proven", "nested_code"),
    [(False, AGENT_ENVIRONMENT_ERROR), (True, AGENT_NO_MODEL_CALLS)],
    ids=["no-provenance", "provenance"],
)
async def test_a_retry_of_a_retry_failed_on_its_own_takes_the_failure_ingest_reads(
    session, users, proven, nested_code
) -> None:
    """Ingest reads a retry's own source's stored failure first, unless the retry's
    provenance verified an agent: then it reads that agent's failure (#2563)."""
    failed = await _scored_in(session, _trial(412), await _batch_job(session))
    own = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "sandbox lost", True)
    stamped = {ATTEMPT_OUTCOME_KEY: "failed", ATTEMPT_FAILURE_KEY: own.projection()}
    links = _proven(failed) if proven else {}
    earlier = await _grader_errored_in(
        session,
        _trial(412, payload_extra=stamped),
        await _batch_job(session, retry_of_trial_id=failed.trial_id, **links),
    )
    nested = await _scored_in(
        session,
        _trial(412),
        await _batch_job(session, retry_of_trial_id=earlier.trial_id, **links),
    )
    replaced: list[UUID] = []
    root = AttemptFailure("agent", AGENT_NO_MODEL_CALLS, "no model calls", False)

    await fail_stored_attempt(session, failed, root, replaced=replaced)

    await session.flush()

    assert replaced == [nested.trial_id]
    codes = []
    for trial in (earlier, nested):
        await session.refresh(trial)
        codes.append(trial.harbor_payload.get(ATTEMPT_FAILURE_KEY, {}).get("code"))
    assert codes == [AGENT_ENVIRONMENT_ERROR, nested_code]


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "apply"])
async def test_a_stored_grader_failure_leaves_a_retry_its_provenance_verified_scored(
    session, users, dry_run
) -> None:
    """A retry whose provenance verified an agent with no failure keeps its score, as
    ingest reads that agent, though the grader it retried stores a failure (#2563)."""
    agent = await _scored_in(session, _trial(412), await _batch_job(session))
    legacy = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "judge unavailable", True)
    stamped = {ATTEMPT_OUTCOME_KEY: "failed", ATTEMPT_FAILURE_KEY: legacy.projection()}
    grader = await _grader_errored_in(
        session,
        _trial(412, payload_extra=stamped),
        await _batch_job(session, **_proven(agent)),
    )
    retry = await _scored_in(
        session,
        _trial(412),
        await _batch_job(session, retry_of_trial_id=grader.trial_id, **_proven(agent)),
    )

    report = await backfill_attempt_outcomes(
        session, dry_run=dry_run, include_stored_failures=True
    )

    assert report.replacement_trial_ids == []
    assert {row[1] for row in await _reward_rows(session, retry.trial_id)} == {"scored"}


@pytest.mark.parametrize("proven", [True, False], ids=["provenance", "no-provenance"])
async def test_failing_an_agent_fails_a_retry_that_took_over_its_grader_s_trial(
    session, users, proven
) -> None:
    """A retry ingest wrote into its grader's trial names that trial as retried, which
    ingest reads as its own root, so the walk reaches it from the agent (#2563)."""
    agent = await _scored_in(session, _trial(412), await _batch_job(session))
    links = (
        _proven(agent)
        if proven
        else {"source_agent_job_id": agent.job_id, "source_agent_provenance": None}
    )
    grader = await _scored_in(session, _trial(412), await _batch_job(session, **links))
    retry_job = await _batch_job(session, retry_of_trial_id=grader.trial_id, **links)
    # Ingest upserts a retry's result into the row its trial id names.
    grader.job_id = retry_job
    await session.flush()
    replaced: list[UUID] = []
    root = AttemptFailure("agent", AGENT_NO_MODEL_CALLS, "no model calls", False)

    await fail_stored_attempt(session, agent, root, replaced=replaced)
    await session.flush()

    assert replaced == [grader.trial_id]
    await session.refresh(grader)
    assert grader.harbor_payload[ATTEMPT_FAILURE_KEY]["code"] == AGENT_NO_MODEL_CALLS


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "apply"])
async def test_stored_failures_skip_a_trial_the_timeout_pass_rescores(
    session, users, dry_run
) -> None:
    """A stored failure the graded-timeout pass rescores is neither walked nor
    classified again, so a dry run lists what apply changes (#2563)."""
    job_id = uuid4()
    await _failed_split_agent_job(session, job_id=job_id)
    trial_id = await _failed_split_agent_trial(session, job_id=job_id)
    retry = await _scored_in(
        session, _trial(412), await _batch_job(session, retry_of_trial_id=trial_id)
    )

    report = await backfill_attempt_outcomes(
        session,
        job_id=job_id,
        dry_run=dry_run,
        include_graded_timeouts=True,
        include_stored_failures=True,
    )

    assert report.rescored_agent_exit_trial_ids == [trial_id]
    assert report.reclassified_trial_ids == []
    assert report.replacement_trial_ids == []
    assert {row[1] for row in await _reward_rows(session, retry.trial_id)} == {"scored"}


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "apply"])
async def test_a_rescored_stored_failure_still_moves_the_page_cursor(
    session, users, dry_run
) -> None:
    """A full page whose last row the timeout pass rescores still names that row as the
    next cursor, so `--limit` reaches the trials after it (#2563)."""
    job_id = uuid4()
    await _failed_split_agent_job(session, job_id=job_id)
    trial_id = await _failed_split_agent_trial(session, job_id=job_id)

    report = await backfill_attempt_outcomes(
        session,
        job_id=job_id,
        limit=1,
        dry_run=dry_run,
        include_graded_timeouts=True,
        include_stored_failures=True,
    )

    assert report.rescored_agent_exit_trial_ids == [trial_id]
    assert (report.last_trial_id, report.page_exhausted) == (trial_id, False)


async def test_a_retry_of_a_retry_failed_on_its_grader_takes_the_root_s_failure(
    session, users
) -> None:
    """A retry left failed on its grader keeps that failure, and its scored retry takes
    the root's agent failure, as ingest falls back to the root for a non-agent one."""
    failed = await _scored_in(session, _trial(412), await _batch_job(session))
    grader = AttemptFailure("verifier", VERIFIER_NOT_SCORED, "judge refused", True)
    stamped = {ATTEMPT_OUTCOME_KEY: "failed", ATTEMPT_FAILURE_KEY: grader.projection()}
    earlier = await _grader_errored_in(
        session,
        _trial(412, payload_extra=stamped),
        await _batch_job(session, retry_of_trial_id=failed.trial_id),
    )
    nested = await _scored_in(
        session,
        _trial(412),
        await _batch_job(session, retry_of_trial_id=earlier.trial_id),
    )
    replaced: list[UUID] = []
    root = AttemptFailure("agent", AGENT_NO_MODEL_CALLS, "no model calls", False)

    await fail_stored_attempt(session, failed, root, replaced=replaced)
    await session.flush()

    assert replaced == [nested.trial_id]
    codes = []
    for trial in (earlier, nested):
        await session.refresh(trial)
        codes.append(trial.harbor_payload[ATTEMPT_FAILURE_KEY]["code"])
    assert codes == [VERIFIER_NOT_SCORED, AGENT_NO_MODEL_CALLS]


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "apply"])
async def test_a_dry_run_walks_through_a_retry_failed_earlier_in_the_run(
    session, users, dry_run
) -> None:
    """A retry whose id sorts before its source's fails on its own grader first; apply
    walks through it to its scored retry, so a dry run lists that retry too (#2563)."""
    failed = await _scored_in(
        session, _trial(0, trial_id=UUID(int=2)), await _batch_job(session)
    )
    step = {
        "agent_execution": FINISHED,
        "step_name": "tests",
        "exception_info": {
            "exception_type": "VerifierTimeoutError",
            "exception_message": "verifier timed out",
        },
    }
    errored = await _grader_errored_in(
        session,
        _trial(412, trial_id=UUID(int=1), payload_extra={"step_results": [step]}),
        await _batch_job(session, retry_of_trial_id=failed.trial_id),
    )
    nested = await _scored_in(
        session,
        _trial(412, trial_id=UUID(int=3)),
        await _batch_job(session, retry_of_trial_id=errored.trial_id),
    )

    report = await backfill_attempt_outcomes(session, dry_run=dry_run)

    assert report.reclassified_trial_ids == [errored.trial_id, failed.trial_id]
    assert report.replacement_trial_ids == [nested.trial_id]


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "apply"])
@pytest.mark.parametrize("include", [True, False], ids=["included", "default"])
async def test_stored_failures_walk_replacements_an_earlier_pass_left_scored(
    session, users, dry_run, include
) -> None:
    """A trial an earlier pass failed is skipped by default; with stored failures
    included its walk fails the scored retry that pass left (#2563)."""
    root = AttemptFailure("agent", AGENT_NO_MODEL_CALLS, "no model calls", False)
    stamped = {ATTEMPT_OUTCOME_KEY: "failed", ATTEMPT_FAILURE_KEY: root.projection()}
    failed = await _grader_errored_in(
        session, _trial(0, payload_extra=stamped), await _batch_job(session)
    )
    retry = await _scored_in(
        session,
        _trial(412),
        await _batch_job(session, retry_of_trial_id=failed.trial_id),
    )

    report = await backfill_attempt_outcomes(
        session, dry_run=dry_run, include_stored_failures=include
    )

    assert report.reclassified_trial_ids == []
    assert report.replacement_trial_ids == ([retry.trial_id] if include else [])
    errored = include and not dry_run
    assert {row[1] for row in await _reward_rows(session, retry.trial_id)} == {
        "errored" if errored else "scored"
    }
    if errored:
        await session.refresh(retry)
        assert retry.harbor_payload[ATTEMPT_FAILURE_KEY]["code"] == AGENT_NO_MODEL_CALLS


async def test_failing_a_trial_errors_a_retry_chain_longer_than_the_recursion_limit(
    monkeypatch,
) -> None:
    """A retry chain has no depth limit, so failing its first trial errors every link
    of a chain longer than Python's recursion limit allows nested calls for."""
    import sys
    from types import SimpleNamespace

    from ge_api.services import replacement_failure as backfill

    links = [_trial(412) for _ in range(sys.getrecursionlimit() + 10)]
    following = {
        link.trial_id: [after] for link, after in zip(links, links[1:], strict=False)
    }

    by_id = {link.trial_id: link for link in links}

    class Session:
        """Stands in for the database: each update errors one scored reward."""

        sync_session = SimpleNamespace(info={})
        bind = SimpleNamespace(engine=None)

        async def execute(self, _statement):
            """One row for each update or delete."""
            return SimpleNamespace(rowcount=1)

        async def scalar(self, statement):
            """The payload a one-trial `||` UPDATE stores, read off its parameters."""
            # Review finding shown invalid: this test pins chain depth, so the fake
            # applies every update; the guard's compare-and-set runs on Postgres in
            # test_replacement_writer.py.
            params = statement.compile().params
            held = by_id[params["trial_id_1"]].harbor_payload
            return {**held, **params["harbor_payload_1"]}

    async def graded(_session, trial):
        """The next link, the one scored replacement graded from *trial*'s agent, with
        no provenance decision."""
        return [
            (after, True, False, None) for after in following.get(trial.trial_id, [])
        ]

    monkeypatch.setattr(backfill, "_graded_replacements", graded)
    replaced: list[UUID] = []
    failure = AttemptFailure("agent", AGENT_NO_MODEL_CALLS, None, False)

    rewritten = await backfill.fail_stored_attempt(
        cast(AsyncSession, Session()), links[0], failure, replaced=replaced
    )

    assert replaced == [link.trial_id for link in links[1:]]
    assert rewritten == len(links)
    assert all(link.harbor_payload[ATTEMPT_FAILURE_KEY] for link in links)


async def test_the_backfill_command_names_each_replacement_it_would_fail(
    session, users, monkeypatch, capsys
) -> None:
    """The command's dry run prints a `replacement:` line for each trial in another job
    that it would fail with the source, so the operator sees that rewrite first."""
    import contextlib
    from argparse import Namespace

    from ge_api import cli

    source = await _batch_job(session)
    await _scored_in(session, _trial(0), source)
    replacement = await _batch_job(
        session, source_agent_job_id=source, source_agent_provenance=UNNAMED
    )
    graded = await _scored_in(session, _trial(412), replacement)

    @contextlib.asynccontextmanager
    async def session_scope():
        """The test's own session, which a dry run leaves unwritten."""
        yield session

    monkeypatch.setattr(cli, "session_scope", session_scope)
    args = Namespace(
        limit=None,
        job_id=source,
        dry_run=True,
        after=None,
        include_score_reasons=False,
        include_graded_timeouts=False,
        include_grader_refusals=False,
        include_soft_refusals=False,
        include_stored_failures=False,
    )

    assert await cli._run_attempt_outcome_backfill(args) == 0
    assert f"  replacement: {graded.trial_id}" in capsys.readouterr().out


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


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "apply"])
async def test_a_rewalk_scoped_to_a_regrade_fails_its_retry_from_the_verified_agent(
    session, users, dry_run
) -> None:
    """A retry names its regrade's verified agent, so a rewalk scoped to the regrade's
    job fails it with that agent's stored failure, as ingest reads it (#2601)."""
    root = AttemptFailure("agent", AGENT_NO_MODEL_CALLS, "no model calls", False)
    legacy = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "judge unavailable", True)
    agent = await _grader_errored_in(
        session,
        _trial(412, payload_extra=_stored(root)),
        await _batch_job(session),
    )
    regrade_job = await _batch_job(session, **_proven(agent))
    regrade = await _grader_errored_in(
        session, _trial(412, payload_extra=_stored(legacy)), regrade_job
    )
    retry = await _scored_in(
        session,
        _trial(412),
        await _batch_job(session, retry_of_trial_id=regrade.trial_id, **_proven(agent)),
    )

    report = await backfill_attempt_outcomes(
        session, job_id=regrade_job, dry_run=dry_run, include_stored_failures=True
    )

    assert report.replacement_trial_ids == [retry.trial_id]
    if not dry_run:
        await session.refresh(retry)
        assert retry.harbor_payload[ATTEMPT_FAILURE_KEY]["code"] == AGENT_NO_MODEL_CALLS


class _CountedIds(list):
    """A trial id list that counts how often it is iterated."""

    def __init__(self, ids: list[UUID]) -> None:
        """Hold *ids* with no iteration counted yet."""
        super().__init__(ids)
        self.iterations = 0

    def __iter__(self):
        """Count one pass, then iterate as a list."""
        self.iterations += 1
        return super().__iter__()


async def test_the_rescored_ids_are_read_once_however_many_trials_are_rewalked(
    session, users, monkeypatch
) -> None:
    """The stored-failure filter reads the rescored ids once, not once per rewalked
    trial, so a large backfill stays linear (#2601)."""
    from ge_api.services import attempt_outcome_backfill

    rescored = _CountedIds([uuid4()])

    async def rescore(session, *, job_id, dry_run):
        """Stand in for the graded-timeout pass, rescoring one unrelated trial."""
        return rescored, []

    monkeypatch.setattr(
        attempt_outcome_backfill, "_rescore_failed_graded_agent_errors", rescore
    )
    legacy = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "judge unavailable", True)
    job_id = await _batch_job(session)
    for _ in range(3):
        await _grader_errored_in(
            session, _trial(412, payload_extra=_stored(legacy)), job_id
        )

    await backfill_attempt_outcomes(
        session,
        job_id=job_id,
        dry_run=True,
        include_graded_timeouts=True,
        include_stored_failures=True,
    )

    assert rescored.iterations == 1


@pytest.mark.parametrize("linked", [False, True], ids=["agent", "linked-grader"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "apply"])
async def test_a_preview_reads_a_rescored_agent_as_apply_leaves_it(
    session, users, dry_run, linked
) -> None:
    """An agent rescored on its own trial or its linked Batch grader holds no failure
    for a later walk, so a dry run leaves its retry scored, as apply does (#2601)."""
    agent_job = uuid4()
    source = uuid4()
    await _failed_split_agent_job(session, job_id=agent_job)
    # The linked grader holds the failure under its own id and names the agent.
    agent_id = await _failed_split_agent_trial(
        session,
        job_id=agent_job,
        stored={"config": {"source_trial": {"trial_id": str(source)}}}
        if linked
        else None,
    )
    agent = await session.get(Trial, agent_id)
    assert agent is not None
    proven = _proven(agent)
    if linked:
        proven["source_agent_provenance"] = {
            "outcome": "succeeded",
            "trial_id": str(source),
        }
    legacy = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "judge unavailable", True)
    regrade = await _grader_errored_in(
        session,
        _trial(412, payload_extra=_stored(legacy)),
        await _batch_job(session, **proven),
    )
    retry = await _scored_in(
        session,
        _trial(412),
        await _batch_job(session, retry_of_trial_id=regrade.trial_id, **proven),
    )

    report = await backfill_attempt_outcomes(
        session,
        dry_run=dry_run,
        include_graded_timeouts=True,
        include_stored_failures=True,
    )

    assert report.rescored_agent_exit_trial_ids == [agent_id]
    assert report.replacement_trial_ids == []
    assert {row[1] for row in await _reward_rows(session, retry.trial_id)} == {"scored"}


@pytest.mark.parametrize("linked", [False, True], ids=["agent", "linked-grader"])
async def test_a_walk_below_a_verified_agent_keeps_its_submitters_text(
    session, users, linked
) -> None:
    """A retry its agent's own submitter owns keeps the failure text, whether the
    verified id is the agent's trial or only the link its Batch grader trial carries."""
    agent_job, source = uuid4(), uuid4()
    await _failed_split_agent_job(session, job_id=agent_job)
    text = "RuntimeError: refused by 10.0.0.5"
    agent_id = await _failed_split_agent_trial(
        session,
        job_id=agent_job,
        message=text,
        stored={"config": {"source_trial": {"trial_id": str(source)}}}
        if linked
        else None,
    )
    agent = await session.get(Trial, agent_id)
    assert agent is not None
    proven = _proven(agent)
    if linked:
        proven["source_agent_provenance"] = {
            "outcome": "succeeded",
            "trial_id": str(source),
        }
    legacy = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "judge unavailable", True)
    regrade = await _grader_errored_in(
        session,
        _trial(412, payload_extra=_stored(legacy)),
        await _batch_job(session, **proven),
    )
    retry = await _scored_in(
        session,
        _trial(412),
        await _batch_job(session, retry_of_trial_id=regrade.trial_id, **proven),
    )

    # Scoped to the regrade's job, so the walk starts below the agent whichever of the
    # two random ids sorts first, and its submitter comes from the lookup under test.
    await backfill_attempt_outcomes(
        session, job_id=regrade.job_id, include_stored_failures=True
    )

    stored = await session.get(Trial, retry.trial_id, populate_existing=True)
    assert stored is not None
    assert stored.harbor_payload[ATTEMPT_FAILURE_KEY]["message"] == text


async def test_the_source_lookup_skips_any_number_of_rescored_trials(
    session, users
) -> None:
    """A rescore pass is not paged by `--limit`, so the lookup takes its trials as one
    array bind past asyncpg's 32767 and drops exactly the failures that array clears."""
    job = uuid4()
    await _failed_split_agent_job(session, job_id=job)
    failed = await _failed_split_agent_trial(session, job_id=job)
    cleared = [uuid4() for _ in range(32_768)]

    failures = await recorded_source_failures(session, [(job, failed)], cleared=cleared)

    assert set(failures) == {(job, failed)}
    # The failed trial among many others is still cleared, as `!= ANY` would not do.
    among = [*cleared[:2], failed, *cleared[2:]]
    assert not await recorded_source_failures(session, [(job, failed)], cleared=among)


async def test_a_walk_reads_no_agent_for_a_retry_it_cannot_fail(
    session, users, monkeypatch
) -> None:
    """A retry an earlier pass already failed keeps its failure, so a walk started
    below its verified agent does not read that agent for it (#2601)."""
    from ge_api.services import replacement_failure

    reads: list[list[tuple[UUID, UUID]]] = []
    lookup = replacement_failure.recorded_source_failures

    async def counted(session, identities, **options):
        """Record which agents are read, then read them."""
        reads.append(list(identities))
        return await lookup(session, identities, **options)

    monkeypatch.setattr(replacement_failure, "recorded_source_failures", counted)
    root = AttemptFailure("agent", AGENT_NO_MODEL_CALLS, "no model calls", False)
    legacy = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "judge unavailable", True)
    agent = await _grader_errored_in(
        session, _trial(412, payload_extra=_stored(root)), await _batch_job(session)
    )
    regrade_job = await _batch_job(session, **_proven(agent))
    regrade = await _grader_errored_in(
        session, _trial(412, payload_extra=_stored(legacy)), regrade_job
    )
    await _grader_errored_in(
        session,
        _trial(412, payload_extra=_stored(root)),
        await _batch_job(session, retry_of_trial_id=regrade.trial_id, **_proven(agent)),
    )

    report = await backfill_attempt_outcomes(
        session, job_id=regrade_job, dry_run=True, include_stored_failures=True
    )

    assert report.replacement_trial_ids == []
    assert reads == []


@pytest.mark.parametrize("regrade", [False, True], ids=["ordinary", "regrade"])
async def test_a_walk_resolves_a_lineage_root_only_below_a_regrade(
    session, users, monkeypatch, regrade
) -> None:
    """A failed trial no job regrades starts its walk with no root lookup, which would
    cost several queries on every failure a backfill page reads."""
    from ge_api.services import replacement_failure

    calls: list[int] = []
    resolve = replacement_failure.resolve_regrade_roots

    async def counted(session, trials, **options):
        """Record each lookup, then make it."""
        calls.append(len(trials))
        return await resolve(session, trials, **options)

    monkeypatch.setattr(replacement_failure, "resolve_regrade_roots", counted)
    agent_job = uuid4()
    await _failed_split_agent_job(session, job_id=agent_job)
    agent_id = await _failed_split_agent_trial(session, job_id=agent_job)
    scope = agent_job
    if regrade:
        agent = await session.get(Trial, agent_id)
        assert agent is not None
        legacy = AttemptFailure(
            "agent", AGENT_ENVIRONMENT_ERROR, "judge unavailable", True
        )
        scope = await _batch_job(session, **_proven(agent))
        await _grader_errored_in(
            session, _trial(412, payload_extra=_stored(legacy)), scope
        )

    await backfill_attempt_outcomes(
        session, job_id=scope, dry_run=True, include_stored_failures=True
    )

    assert bool(calls) is regrade


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "apply"])
async def test_an_agent_failed_in_the_run_fails_its_verified_retry_before_a_rewalk(
    session, users, dry_run
) -> None:
    """The agent's own walk reaches a retry that verified it, so a later rewalk below
    the agent finds it already failed, in a dry run as in apply (#2563)."""
    agent = await _scored_in(
        session, _trial(0, trial_id=UUID(int=1)), await _batch_job(session)
    )
    legacy = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "judge unavailable", True)
    regrade = await _grader_errored_in(
        session,
        _trial(412, trial_id=UUID(int=2), payload_extra=_stored(legacy)),
        await _batch_job(session, **_proven(agent)),
    )
    retry = await _scored_in(
        session,
        _trial(412, trial_id=UUID(int=3)),
        await _batch_job(session, retry_of_trial_id=regrade.trial_id, **_proven(agent)),
    )

    report = await backfill_attempt_outcomes(
        session, dry_run=dry_run, include_stored_failures=True
    )

    assert report.reclassified_trial_ids == [agent.trial_id]
    assert report.replacement_trial_ids == [retry.trial_id]
    if not dry_run:
        await session.refresh(retry)
        assert retry.harbor_payload[ATTEMPT_FAILURE_KEY]["code"] == AGENT_NO_MODEL_CALLS
