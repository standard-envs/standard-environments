"""A replacement's source failure and the replacement's score, committed by two
transactions that cannot see each other, still meet (#2534)."""

from __future__ import annotations

from functools import partial
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_attempt_outcome_backfill import FINISHED, _reward_rows, _trial
from test_attempt_outcome_backfill_replacements import _batch_job, _scored_in

from ge_api.db.tables import JobSubmission, Trial, User
from ge_api.services import replacement_failure, results
from ge_api.services.replacement_failure import ask_demotion, fail_stored_attempt
from ge_api.services.replacement_recheck import ask_recheck, start_rechecks
from ge_api.services.results import _TrialEvidence, ingest_trial_result
from ge_core.harbor.attempt_outcome import (
    AGENT_ENVIRONMENT_ERROR,
    AGENT_NO_MODEL_CALLS,
    AttemptFailure,
    recorded_agent_failure,
)
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus

FAILURE = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "failed", False)
SHAPES = ("retry", "verified", "source-job")


@pytest.fixture
def held(monkeypatch):
    """The background work a commit asks for, held so a test runs it in its order."""
    work: list = []
    monkeypatch.setattr("ge_api.db.background._beside", work.append)
    yield work
    for coroutine in work:
        coroutine.close()


async def _world(factory, shape: str, **job_fields) -> tuple[UUID, UUID]:
    """A committed source trial and a replacement job (with *job_fields*) that names it
    as *shape* says; returns the source trial id and the replacement's job id."""
    async with factory() as seed:
        seed.add(User(user_id="dev-admin", role=Role.ADMIN, display_name="Dev Admin"))
        await seed.flush()
        source_job = await _batch_job(seed)
        source = await _scored_in(seed, _trial(412), source_job)
        links: dict[str, object] = {
            "retry": {"retry_of_trial_id": source.trial_id},
            "verified": {
                "source_agent_job_id": source_job,
                "source_agent_provenance": {
                    "outcome": "succeeded",
                    "trial_id": str(source.trial_id),
                },
            },
            "source-job": {"source_agent_job_id": source_job},
        }
        replacement_job = await _batch_job(seed, **links[shape], **job_fields)
        await seed.commit()
        return source.trial_id, replacement_job


async def _ingest(
    factory, job_id: UUID, held: list, owner: str = "dev-admin"
) -> tuple[UUID, list]:
    """Ingest a scored grade of *owner*'s for a new replacement trial in *job_id*,
    commit, and return its id with the work that commit asked for."""
    trial_id = uuid4()
    before = len(held)
    async with factory() as session:
        await ingest_trial_result(
            session,
            {
                "id": str(trial_id),
                "trial_name": "replacement",
                "task_name": "apex-agents/world226-bs-01",
                **FINISHED,
                "agent_result": {"n_input_tokens": 412, "n_output_tokens": 412},
                "verifier_result": {"rewards": {"reward": 1.0}},
            },
            job_id=job_id,
            submitted_by=owner,
            _evidence=_TrialEvidence(),
        )
        await session.commit()
    return trial_id, held[before:]


async def _fail_source(factory, source_id: UUID, held: list) -> list:
    """Store *FAILURE* on the source as the backfill does and commit; return the work
    that commit asked for."""
    before = len(held)
    async with factory() as session:
        source = await session.get(Trial, source_id)
        await fail_stored_attempt(session, source, FAILURE)
        await session.commit()
    return held[before:]


async def _statuses(factory, trial_id: UUID) -> set[str]:
    """The status of each reward row the replacement holds."""
    async with factory() as session:
        return {status for _, status, _ in await _reward_rows(session, trial_id)}


async def _run(work: list) -> None:
    """Run each held recheck, as the process would after the commit."""
    for coroutine in work:
        await coroutine


async def _ingest_while_the_source_fails(
    factory,
    held: list,
    monkeypatch,
    source_id: UUID,
    job_id: UUID,
    owner: str = "dev-admin",
) -> tuple[UUID, list]:
    """Ingest a score whose source read misses the failure the backfill commits just
    after it; returns the trial id and only the work ingest's own commit asked for."""
    read = results._regrade_source_failure
    backfill_work: list = []

    async def read_then_fail_the_source(*args, **kwargs):
        """Read as ingest does; the first time, let the backfill commit the failure."""
        failure = await read(*args, **kwargs)
        if not backfill_work:
            backfill_work.extend(await _fail_source(factory, source_id, held))
        return failure

    monkeypatch.setattr(results, "_regrade_source_failure", read_then_fail_the_source)
    replacement_id, work = await _ingest(factory, job_id, held, owner)
    asked = [item for item in work if item not in backfill_work]
    assert backfill_work and len(asked) == 1
    return replacement_id, asked


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_source_failed_after_ingest_read_it_fails_the_replacement(
    isolated_engine, held, monkeypatch, shape
) -> None:
    """The backfill commits the source's failure between ingest's read and its write:
    ingest's own recheck, run alone, errors the score it wrote."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, job_id = await _world(factory, shape)
    replacement_id, asked = await _ingest_while_the_source_fails(
        factory, held, monkeypatch, source_id, job_id
    )
    assert await _statuses(factory, replacement_id) == {"scored"}

    await _run(asked)

    assert await _statuses(factory, replacement_id) == {"errored"}


async def _scored_in_the_backfill_window(
    factory, held: list, monkeypatch, shape: str, **job_fields
) -> tuple[UUID, list, list]:
    """Fail a source while ingest commits a replacement's score right after the
    backfill's search; returns the replacement's id and the work each side asked for."""
    source_id, job_id = await _world(factory, shape, **job_fields)
    search = replacement_failure._graded_replacements
    scored: list[tuple[UUID, list]] = []

    async def search_then_let_ingest_score(*args, **kwargs):
        """Search as the backfill does, then once let ingest commit a score it read
        before the failure was stored."""
        found = await search(*args, **kwargs)
        if not scored:
            scored.append(await _ingest(factory, job_id, held))
        return found

    monkeypatch.setattr(
        replacement_failure, "_graded_replacements", search_then_let_ingest_score
    )
    work = await _fail_source(factory, source_id, held)
    replacement_id, ingest_asked = scored[0]
    assert await _statuses(factory, replacement_id) == {"scored"}
    backfill_asked = [asked for asked in work if asked not in ingest_asked]
    assert len(backfill_asked) == 1
    return replacement_id, ingest_asked, backfill_asked


@pytest.mark.parametrize("side", ["ingest", "backfill"])
@pytest.mark.parametrize("shape", SHAPES)
async def test_a_score_committed_inside_the_backfill_s_window_fails_on_either_recheck(
    isolated_engine, held, monkeypatch, shape, side
) -> None:
    """Each transaction misses the other's commit, so either side's recheck alone
    errors the replacement."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    replacement_id, ingest_asked, backfill_asked = await _scored_in_the_backfill_window(
        factory, held, monkeypatch, shape
    )

    await _run(ingest_asked if side == "ingest" else backfill_asked)

    assert await _statuses(factory, replacement_id) == {"errored"}


async def test_a_recheck_that_fails_a_replacement_asks_once_more_in_its_own_task(
    isolated_engine, held, monkeypatch
) -> None:
    """The backfill's recheck errors the replacement it finds, so it asks again; the
    same task runs that second pass, which finds nothing left and asks nothing."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    passes: list[UUID] = []
    recheck = replacement_failure.recheck_replacements

    async def counted(session, *, trial_id: UUID) -> None:
        """Count each pass, then run it."""
        passes.append(trial_id)
        await recheck(session, trial_id=trial_id)

    monkeypatch.setattr(replacement_failure, "recheck_replacements", counted)
    _, _, backfill_asked = await _scored_in_the_backfill_window(
        factory, held, monkeypatch, "retry"
    )
    before = len(held)

    await _run(backfill_asked)

    assert len(passes) == 2 and len(set(passes)) == 1
    assert len(held) == before


async def _no_recheck(session) -> None:
    """A recheck that does nothing, for a test of when a commit starts it."""


async def test_a_released_savepoint_starts_nothing_until_the_outermost_commit(
    isolated_engine, held
) -> None:
    """A released savepoint also fires after_commit; the ask waits for the commit that
    ends the transaction."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        ask_recheck(session, _no_recheck)
        async with session.begin_nested():
            await session.execute(sa.text("select 1"))
        assert held == []

        await session.commit()

    assert len(held) == 1


async def test_a_rolled_back_savepoint_keeps_the_ask_made_before_it(
    isolated_engine, held
) -> None:
    """A savepoint that rolls back also fires after_rollback; the ask made before it
    still starts once, at the commit that ends the transaction."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        ask_recheck(session, _no_recheck)
        savepoint = await session.begin_nested()
        await session.execute(sa.text("select 1"))
        await savepoint.rollback()
        assert held == []

        await session.commit()

    assert len(held) == 1


async def test_a_rolled_back_transaction_starts_nothing(isolated_engine, held) -> None:
    """A transaction that rolls back wrote nothing to recheck, so a later commit on the
    same session starts no work for it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        await session.execute(sa.text("select 1"))
        ask_recheck(session, _no_recheck)
        await session.rollback()

        await session.commit()

    assert held == []


async def test_a_failing_recheck_leaves_the_rechecks_asked_after_it(
    isolated_engine, held, monkeypatch, caplog
) -> None:
    """One recheck raising is logged, and the one asked after it still runs and
    commits its repair."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, job_id = await _world(factory, "retry")
    replacement_id, _ = await _ingest_while_the_source_fails(
        factory, held, monkeypatch, source_id, job_id
    )

    async def breaks(session) -> None:
        """A recheck whose database connection drops."""
        raise ConnectionError("database restarting")

    before = len(held)
    repair = partial(replacement_failure.recheck_replacements, trial_id=source_id)
    start_rechecks((isolated_engine, [breaks, repair]))

    await _run(held[before:])

    assert await _statuses(factory, replacement_id) == {"errored"}
    assert "ConnectionError" in caplog.text
    assert "post-commit breaks failed" in caplog.text


async def test_a_failing_recheck_logs_its_error_class_and_no_bound_values(
    isolated_engine, held, caplog
) -> None:
    """A database error repeats the values bound to its statement, which can hold a
    trial's payload, so the warning names only the error's class."""

    async def breaks(session) -> None:
        """A recheck whose statement the database rejects, with a value bound to it."""
        await session.execute(
            sa.text("select cast(:payload as integer)"),
            {"payload": "trial-payload-marker"},
        )

    start_rechecks((isolated_engine, [breaks]))

    await _run(held)

    assert "post-commit breaks failed" in caplog.text
    assert "trial-payload-marker" not in caplog.text


@pytest.mark.parametrize(
    ("owner", "kept"), [("dev-b", None), ("dev-admin", FAILURE.message)]
)
@pytest.mark.parametrize("shape", SHAPES)
async def test_a_recheck_keeps_the_sources_text_only_for_the_agent_runs_submitter(
    isolated_engine, held, monkeypatch, shape, owner, kept
) -> None:
    """A replacement's own recheck stores the source's failure code and phase for any
    submitter, and its text only for the submitter of the source's agent run."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, job_id = await _world(factory, shape)
    async with factory() as seed:
        if await seed.get(User, owner) is None:
            seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name=owner))
        await seed.commit()
    replacement_id, asked = await _ingest_while_the_source_fails(
        factory, held, monkeypatch, source_id, job_id, owner
    )

    await _run(asked)

    async with factory() as session:
        replacement = await session.get(Trial, replacement_id)
        assert replacement is not None
        stored = recorded_agent_failure(replacement.harbor_payload or {})
    assert stored is not None and stored.code == AGENT_ENVIRONMENT_ERROR
    assert stored.message == kept


async def test_a_replacement_that_failed_on_its_own_keeps_that_failure(
    isolated_engine, held, monkeypatch
) -> None:
    """A replacement fails its own attempt after its source recheck was asked; the late
    recheck leaves that failure on it, not the source's."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, job_id = await _world(factory, "retry")
    replacement_id, asked = await _ingest_while_the_source_fails(
        factory, held, monkeypatch, source_id, job_id
    )
    own = AttemptFailure("agent", AGENT_NO_MODEL_CALLS, "no model calls", False)
    async with factory() as session:
        replacement = await session.get(Trial, replacement_id)
        assert replacement is not None
        await fail_stored_attempt(session, replacement, own)
        await session.commit()

    await _run(asked)

    async with factory() as session:
        replacement = await session.get(Trial, replacement_id)
        assert replacement is not None
        stored = recorded_agent_failure(replacement.harbor_payload or {})
    assert stored is not None and stored.code == AGENT_NO_MODEL_CALLS


@pytest.mark.parametrize("shape", SHAPES)
async def test_no_stored_failure_leaves_the_replacement_scored(
    isolated_engine, held, shape
) -> None:
    """The control: with no failure stored, each recheck leaves the score alone."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, job_id = await _world(factory, shape)
    replacement_id, asked = await _ingest(factory, job_id, held)

    await _run(asked)

    assert await _statuses(factory, replacement_id) == {"scored"}


async def test_a_retry_of_a_retry_scored_before_the_source_failure_is_failed(
    isolated_engine, held, monkeypatch
) -> None:
    """A retry of a retry reads its parent and its root; the root fails between that
    read and the write, and the parent was failed by the walk without it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, first_job = await _world(factory, "retry")
    first_id, _ = await _ingest(factory, first_job, held)
    async with factory() as seed:
        second_job = await _batch_job(seed, retry_of_trial_id=first_id)
        await seed.commit()
    second_id, asked = await _ingest_while_the_source_fails(
        factory, held, monkeypatch, source_id, second_job
    )
    assert await _statuses(factory, first_id) == {"errored"}
    assert await _statuses(factory, second_id) == {"scored"}

    await _run(asked)

    assert await _statuses(factory, second_id) == {"errored"}


async def test_a_recheck_that_fails_a_jobs_only_attempt_fails_the_job(
    isolated_engine, held, monkeypatch
) -> None:
    """The recheck errors the replacement that was the job's one attempt, so it asks for
    the job's demotion after its own commit and the job ends failed."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, job_id = await _world(factory, "retry", kind="harbor_run")
    _, asked = await _ingest_while_the_source_fails(
        factory, held, monkeypatch, source_id, job_id
    )

    await _run(asked)

    async with factory() as check:
        job = await check.get(JobSubmission, job_id)
        assert job is not None and job.status == RunStatus.FAILED


async def test_the_backfills_recheck_that_fails_a_jobs_only_attempt_fails_the_job(
    isolated_engine, held, monkeypatch
) -> None:
    """The backfill's recheck errors the replacement that was the job's one attempt, so
    the job ends failed once the recheck's commit and the demotion it asked for ran."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    replacement_id, _, backfill_asked = await _scored_in_the_backfill_window(
        factory, held, monkeypatch, "retry", kind="harbor_run"
    )

    await _run(backfill_asked)

    async with factory() as check:
        replacement = await check.get(Trial, replacement_id)
        assert replacement is not None
        stored = await check.scalar(
            sa.select(sa.func.count())
            .select_from(Trial)
            .where(Trial.job_id == replacement.job_id)
        )
        assert stored == 1
        job = await check.get(JobSubmission, replacement.job_id)
        assert job is not None and job.status == RunStatus.FAILED


async def test_a_demotion_asked_for_no_jobs_starts_nothing(
    isolated_engine, held
) -> None:
    """No job means nothing to demote, so the commit starts no background work."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        ask_demotion(session, [])
        await session.commit()

    assert held == []


async def test_a_failing_demotion_is_logged_as_a_demotion(
    isolated_engine, held, monkeypatch, caplog
) -> None:
    """A demotion that raises names itself in the log, not a replacement recheck."""

    async def breaks(session, job_ids) -> None:
        """A demotion whose database connection drops."""
        raise ConnectionError("database restarting")

    monkeypatch.setattr(replacement_failure, "demote_failed_jobs", breaks)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        ask_demotion(session, [uuid4()])
        await session.commit()

    await _run(held)

    assert "post-commit _demote_jobs failed: ConnectionError" in caplog.text
