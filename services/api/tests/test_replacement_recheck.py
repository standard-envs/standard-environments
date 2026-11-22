"""A replacement's source failure and the replacement's score, committed by two
transactions that cannot see each other, still meet (#2534)."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_attempt_outcome_backfill import FINISHED, _reward_rows, _trial
from test_attempt_outcome_backfill_replacements import _batch_job, _scored_in

from ge_api.db.tables import Trial, User
from ge_api.services import attempt_outcome_backfill, results
from ge_api.services.attempt_outcome_backfill import fail_stored_attempt
from ge_api.services.results import _TrialEvidence, ingest_trial_result
from ge_core.harbor.attempt_outcome import (
    AGENT_ENVIRONMENT_ERROR,
    AttemptFailure,
)
from ge_core.ports.identity import Role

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


async def _world(factory, shape: str) -> tuple[UUID, UUID]:
    """A committed source trial and a replacement job that names it as *shape* says;
    returns the source trial id and the replacement's job id."""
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
        replacement_job = await _batch_job(seed, **links[shape])
        await seed.commit()
        return source.trial_id, replacement_job


async def _ingest(factory, job_id: UUID, held: list) -> tuple[UUID, list]:
    """Ingest a scored grade for a new replacement trial in *job_id*, commit, and return
    its id with the work that commit asked for."""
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
            submitted_by="dev-admin",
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


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_source_failed_after_ingest_read_it_fails_the_replacement(
    isolated_engine, held, monkeypatch, shape
) -> None:
    """The backfill commits the source's failure between ingest's read and its write:
    ingest's recheck after its own commit errors the score it wrote."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, job_id = await _world(factory, shape)
    read = results._regrade_source_failure

    async def read_then_fail_the_source(*args, **kwargs):
        """Read as ingest does, then let the backfill commit the failure."""
        failure = await read(*args, **kwargs)
        await _fail_source(factory, source_id, held)
        return failure

    monkeypatch.setattr(results, "_regrade_source_failure", read_then_fail_the_source)
    replacement_id, asked = await _ingest(factory, job_id, held)
    assert await _statuses(factory, replacement_id) == {"scored"}

    await _run(asked)

    assert await _statuses(factory, replacement_id) == {"errored"}


@pytest.mark.parametrize("side", ["ingest", "backfill"])
@pytest.mark.parametrize("shape", SHAPES)
async def test_a_score_committed_inside_the_backfill_s_window_fails_on_either_recheck(
    isolated_engine, held, monkeypatch, shape, side
) -> None:
    """Each transaction misses the other's commit, so either side's recheck alone
    errors the replacement."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, job_id = await _world(factory, shape)
    search = attempt_outcome_backfill._graded_replacements
    scored: list[tuple[UUID, list]] = []

    async def search_then_let_ingest_score(*args, **kwargs):
        """Search as the backfill does, then let ingest commit a score it read before
        the failure was stored."""
        found = await search(*args, **kwargs)
        scored.append(await _ingest(factory, job_id, held))
        return found

    monkeypatch.setattr(
        attempt_outcome_backfill, "_graded_replacements", search_then_let_ingest_score
    )
    backfill_asked = await _fail_source(factory, source_id, held)
    replacement_id, ingest_asked = scored[0]
    assert await _statuses(factory, replacement_id) == {"scored"}

    await _run(ingest_asked if side == "ingest" else backfill_asked)

    assert await _statuses(factory, replacement_id) == {"errored"}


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
    read = results._regrade_source_failure

    async def read_then_fail_the_root(*args, **kwargs):
        """Read as ingest does, then let the backfill fail the root and its retry."""
        failure = await read(*args, **kwargs)
        await _fail_source(factory, source_id, held)
        return failure

    monkeypatch.setattr(results, "_regrade_source_failure", read_then_fail_the_root)
    second_id, asked = await _ingest(factory, second_job, held)
    assert await _statuses(factory, first_id) == {"errored"}
    assert await _statuses(factory, second_id) == {"scored"}

    await _run(asked)

    assert await _statuses(factory, second_id) == {"errored"}
