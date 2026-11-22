"""A job whose every attempt fails after it succeeded is failed as the terminal pass
would have failed it (166): one batched rule for every later failure path."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from test_attempt_outcome_backfill import _trial
from test_attempt_outcome_backfill_replacements import UNNAMED, _batch_job, _scored_in

from ge_api.db.tables import JobSubmission, Trial
from ge_api.services.attempt_outcome_backfill import (
    backfill_attempt_outcomes,
    fail_stored_attempt,
)
from ge_api.services.job_demotion import (
    demote_failed_jobs,
    jobs_with_stored_failures,
)
from ge_core.harbor.attempt_outcome import (
    AGENT_NO_MODEL_CALLS,
    ATTEMPT_FAILURE_KEY,
    AttemptFailure,
)
from ge_core.ports.runner import RunStatus

NO_CALLS = AttemptFailure("agent", AGENT_NO_MODEL_CALLS, "no model calls", False)


async def _job_with(session, n_trials: int, **fields) -> tuple[UUID, list[Trial]]:
    """A succeeded `harbor_run` job holding *n_trials* scored trials."""
    job_id = await _batch_job(session, kind="harbor_run", **fields)
    return job_id, [
        await _scored_in(session, _trial(412), job_id) for _ in range(n_trials)
    ]


async def _fail(session, trial: Trial) -> set[UUID]:
    """Fail *trial* as a backfill does, returning the jobs it collected."""
    jobs: set[UUID] = set()
    await fail_stored_attempt(session, trial, NO_CALLS, jobs=jobs)
    await session.flush()
    return jobs


async def test_a_job_whose_only_attempt_fails_later_is_failed_like_the_terminal_pass(
    session, users
) -> None:
    """The failure's stage, reason and retryability land on the job as 166 does."""
    job_id, (trial,) = await _job_with(session, 1)

    jobs = await _fail(session, trial)
    demoted = await demote_failed_jobs(session, jobs)

    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert demoted == [job_id]
    assert (job.status, job.terminal_status) == (RunStatus.FAILED, RunStatus.FAILED)
    assert (job.failure_stage, job.failure_reason, job.failure_retryable) == (
        "agent",
        AGENT_NO_MODEL_CALLS,
        False,
    )
    assert job.last_error == job.terminal_error == "no model calls"


async def test_a_job_keeps_succeeding_while_one_attempt_still_counts(
    session, users
) -> None:
    """Only a job whose every trial failed is demoted."""
    job_id, (failed, _kept) = await _job_with(session, 2)

    await demote_failed_jobs(session, await _fail(session, failed))

    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert job.status == RunStatus.SUCCEEDED


@pytest.mark.parametrize(
    "fields",
    [{"status": RunStatus.RUNNING}, {"status": RunStatus.FAILED}, {"kind": "analysis"}],
)
async def test_a_job_that_is_not_a_succeeded_harbor_run_is_left_alone(
    session, users, fields
) -> None:
    """A running job is demoted by its terminal pass; the others are not this rule's."""
    job_id = await _batch_job(session, kind=fields.get("kind", "harbor_run"))
    (await session.get(JobSubmission, job_id)).status = fields.get(
        "status", RunStatus.SUCCEEDED
    )
    trial = await _scored_in(session, _trial(412), job_id)

    demoted = await demote_failed_jobs(session, await _fail(session, trial))

    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert demoted == []
    assert job.status == fields.get("status", RunStatus.SUCCEEDED)
    assert job.failure_reason is None


async def test_a_failed_attempt_beside_a_harbor_exception_is_classified_by_the_trials(
    session, users
) -> None:
    """With an ordinary exception among the trials, the stored trials decide."""
    job_id, (agent, grader) = await _job_with(session, 2)
    grader.exception_type = "RewardFileNotFoundError"
    await session.flush()

    await demote_failed_jobs(session, await _fail(session, agent))

    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert job.status == RunStatus.FAILED
    assert (job.failure_stage, job.failure_reason) == ("agent", "agent_execution")


async def test_many_jobs_are_demoted_in_the_same_reads_as_one(session, users) -> None:
    """The rule's reads do not grow with the jobs handed to it."""

    async def selects_for(count: int) -> int:
        """The SELECTs one demotion of *count* failed jobs executes."""
        trials = [(await _job_with(session, 1))[1][0] for _ in range(count)]
        jobs = set().union(*[await _fail(session, trial) for trial in trials])
        seen: list[str] = []

        def record(_conn, _cursor, statement, *_rest) -> None:
            """Remember each statement the engine runs."""
            seen.append(statement)

        engine = session.bind.sync_engine
        event.listen(engine, "before_cursor_execute", record)
        try:
            await demote_failed_jobs(session, jobs)
        finally:
            event.remove(engine, "before_cursor_execute", record)
        return len([s for s in seen if s.lstrip().upper().startswith("SELECT")])

    assert await selects_for(1) == await selects_for(5)


async def test_the_failure_a_job_is_demoted_with_is_the_stored_attempts(
    session, users
) -> None:
    """The collector holds each failed trial's job, the failure only its own payload."""
    job_id, (trial,) = await _job_with(session, 1)

    assert await _fail(session, trial) == {job_id}
    stored = (
        await session.scalars(
            sa.select(Trial.harbor_payload[ATTEMPT_FAILURE_KEY]["code"].astext).where(
                Trial.trial_id == trial.trial_id
            )
        )
    ).one()
    assert stored == AGENT_NO_MODEL_CALLS


async def test_a_backfill_names_each_job_it_failed_a_trial_in_and_its_replacements(
    session, users
) -> None:
    """The jobs of a failed trial and of the replacement failed with it are reported,
    so the caller can demote them after its commit."""
    source = await _batch_job(session, kind="harbor_run")
    await _scored_in(session, _trial(0), source)
    replacement = await _batch_job(
        session,
        kind="harbor_run",
        source_agent_job_id=source,
        source_agent_provenance=UNNAMED,
    )
    await _scored_in(session, _trial(412), replacement)

    report = await backfill_attempt_outcomes(session)
    demoted = await demote_failed_jobs(session, report.failed_job_ids)

    assert set(report.failed_job_ids) == {source, replacement}
    assert set(demoted) == {source, replacement}


async def test_a_rerun_finds_the_jobs_an_interrupted_backfill_left_succeeded(
    session, users
) -> None:
    """A trial failed before the demotion ran is found again by its job's status."""
    stranded, (trial,) = await _job_with(session, 1)
    await _fail(session, trial)
    _, (healthy,) = await _job_with(session, 1)
    running, (late,) = await _job_with(session, 1)
    (await session.get(JobSubmission, running)).status = RunStatus.RUNNING
    await _fail(session, late)

    found = await jobs_with_stored_failures(session)
    demoted = await demote_failed_jobs(session, found)

    assert stranded in found and healthy.job_id not in found and running not in found
    assert stranded in demoted


async def test_replaying_a_stored_failure_names_its_source_job(session, users) -> None:
    """A stored failure replayed with no replacement still reports its own job."""
    job_id, (trial,) = await _job_with(session, 1)
    await _fail(session, trial)

    report = await backfill_attempt_outcomes(session, include_stored_failures=True)

    assert job_id in report.failed_job_ids


async def test_a_repair_that_commits_as_the_demotion_writes_gets_the_job_put_back(
    isolated_engine,
) -> None:
    """A soft-refusal repair holds the job row and restores the trial on its own
    connection; it commits as the demotion, which read the failure, writes."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_core.models.user import Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        setup.add(User(user_id="dev-admin", role=Role.ADMIN))
        await setup.flush()
        job_id, (trial,) = await _job_with(setup, 1)
        await _fail(setup, trial)
        trial_id = trial.trial_id
        await setup.commit()
        terminal_before = (await setup.get(JobSubmission, job_id)).terminal_status
    writing = asyncio.Event()

    def on_write(conn, cursor, statement, *_rest) -> None:
        """Signal when the demotion sends its job_submissions update."""
        # Review finding shown invalid: the hook runs inside the demotion's own task,
        # which writes the UPDATE to its socket before it yields, so the repair's
        # commit (a different task) is sent after it; no poll of pg_stat_activity.
        if statement.lstrip().startswith("UPDATE job_submissions"):
            writing.set()

    async def demote() -> list[UUID]:
        """The demotion, on its own connection."""
        async with factory() as session:
            demoted = await demote_failed_jobs(session, [job_id])
            await session.commit()
            return demoted

    event.listen(isolated_engine.sync_engine, "before_cursor_execute", on_write)
    try:
        async with factory() as repair:
            await repair.scalar(
                sa.select(JobSubmission.job_id)
                .where(JobSubmission.job_id == job_id)
                .with_for_update(key_share=True)
            )
            await repair.execute(
                sa.update(Trial)
                .where(Trial.trial_id == trial_id)
                .values(harbor_payload={}, exception_type=None)
            )
            racing = asyncio.create_task(demote())
            await asyncio.wait_for(writing.wait(), timeout=20)
            await repair.commit()
            demoted = await racing
    finally:
        event.remove(isolated_engine.sync_engine, "before_cursor_execute", on_write)

    async with factory() as check:
        job = await check.get(JobSubmission, job_id)
        assert demoted == []
        assert job.status == RunStatus.SUCCEEDED
        assert job.terminal_status == terminal_before
        assert job.failure_reason is None


async def _run_command(session, monkeypatch, *, scope=None, **overrides) -> int:
    """Run the real `attempt-outcome-backfill` command on the test's own session, or
    on the sessions *scope* opens."""
    import contextlib
    from argparse import Namespace

    from ge_api import cli

    @contextlib.asynccontextmanager
    async def own_session():
        """The test's own session."""
        yield session

    monkeypatch.setattr(cli, "session_scope", scope or own_session)
    args = Namespace(
        limit=None,
        job_id=None,
        dry_run=False,
        after=None,
        include_score_reasons=False,
        include_graded_timeouts=False,
        include_grader_refusals=False,
        include_soft_refusals=False,
        include_stored_failures=False,
    )
    for name, value in overrides.items():
        setattr(args, name, value)
    return await cli._run_attempt_outcome_backfill(args)


async def _status(session, job_id: UUID) -> RunStatus:
    """A job's status as the database holds it now."""
    return (await session.get(JobSubmission, job_id, populate_existing=True)).status


async def test_the_command_heals_interrupted_demotions_only_when_it_applies(
    session, users, monkeypatch
) -> None:
    """A dry run leaves a stranded job succeeded; an apply run fails it."""
    job_id, (trial,) = await _job_with(session, 1)
    await _fail(session, trial)

    await _run_command(session, monkeypatch, dry_run=True)
    assert await _status(session, job_id) == RunStatus.SUCCEEDED

    await _run_command(session, monkeypatch)
    assert await _status(session, job_id) == RunStatus.FAILED


async def test_a_command_scoped_to_one_job_leaves_another_jobs_stranded_failure_alone(
    session, users, monkeypatch
) -> None:
    """`--job-id A` repairs A alone; B waits for an unscoped run."""
    clean, _ = await _job_with(session, 1)
    stranded, (trial,) = await _job_with(session, 1)
    await _fail(session, trial)

    await _run_command(session, monkeypatch, job_id=clean)
    assert await _status(session, stranded) == RunStatus.SUCCEEDED

    await _run_command(session, monkeypatch, job_id=stranded)
    assert await _status(session, stranded) == RunStatus.FAILED


async def test_the_command_demotes_the_jobs_a_refusal_pass_failed_before_it_stops(
    session, users, monkeypatch
) -> None:
    """A refusal pass that stops the command still fails the jobs it named; the sweep
    scoped by `--job-id` misses the replacement's job, so only the ids name it."""
    from ge_api import cli
    from ge_api.services.verifier_details_backfill import GraderRefusalBackfillReport

    job_id, (trial,) = await _job_with(session, 1)
    replacement = await _batch_job(
        session,
        kind="harbor_run",
        source_agent_job_id=job_id,
        source_agent_provenance=UNNAMED,
    )
    await _scored_in(session, _trial(412), replacement)

    async def refusals(*_args, **_kwargs) -> GraderRefusalBackfillReport:
        """A pass that failed the job's trial and its replacement; one stays unread."""
        jobs = await _fail(session, trial)
        return GraderRefusalBackfillReport(
            failed_trial_ids=[trial.trial_id], failed_job_ids=sorted(jobs)
        )

    monkeypatch.setattr(cli, "backfill_grader_refusals", refusals)
    monkeypatch.setattr(cli, "_admin_trial_resolver", lambda *_a, **_k: None)
    monkeypatch.setattr(cli, "build_secret_store", lambda _settings: None)
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: None)
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(bundle_root=None))

    assert (
        await _run_command(
            session, monkeypatch, include_grader_refusals=True, job_id=job_id
        )
        == 1
    )
    assert await _status(session, job_id) == RunStatus.FAILED
    assert await _status(session, replacement) == RunStatus.FAILED


async def test_the_command_demotes_only_after_the_backfill_commits(
    isolated_engine, monkeypatch
) -> None:
    """The trial write commits before the job write, so a demotion run inside the
    backfill's transaction, even on its own session, would fail the order."""
    import contextlib

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_core.models.user import Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        setup.add(User(user_id="dev-admin", role=Role.ADMIN))
        await setup.flush()
        job_id = await _batch_job(setup, kind="harbor_run")
        await _scored_in(setup, _trial(0), job_id)
        await setup.commit()

    @contextlib.asynccontextmanager
    async def committing_scope():
        """A new session per scope, committed on exit as `session_scope` does."""
        async with factory() as scoped:
            yield scoped
            await scoped.commit()

    order: list[str] = []
    engine = isolated_engine.sync_engine

    def on_write(conn, cursor, statement, *_rest) -> None:
        """Note each trial and job write the command sends."""
        for table in ("trials", "job_submissions"):
            if statement.lstrip().startswith(f"UPDATE {table}"):
                order.append(table)

    def on_commit(conn) -> None:
        """Note each commit."""
        order.append("commit")

    event.listen(engine, "before_cursor_execute", on_write)
    event.listen(engine, "commit", on_commit)
    try:
        assert await _run_command(None, monkeypatch, scope=committing_scope) == 0
    finally:
        event.remove(engine, "before_cursor_execute", on_write)
        event.remove(engine, "commit", on_commit)

    trial_write = order.index("trials")
    assert "commit" in order[trial_write : order.index("job_submissions")]
    async with factory() as check:
        assert (await check.get(JobSubmission, job_id)).status == RunStatus.FAILED
