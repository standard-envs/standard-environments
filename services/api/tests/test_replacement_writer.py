"""Failing a replacement patches only the keys the writer owns, and live ingest of a
source's own failure fails its replacements as the backfills do."""

from __future__ import annotations

import logging
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_attempt_outcome_backfill import FINISHED, _reward_rows, _trial
from test_attempt_outcome_backfill_replacements import _batch_job, _scored_in
from test_attempt_outcome_ingest import _trial_result

from ge_api.db.background import drain_beside, run_beside
from ge_api.db.tables import JobSubmission, Trial, TrialReward, User
from ge_api.services import replacement_failure
from ge_api.services.attempt_outcome_backfill import backfill_attempt_outcomes
from ge_api.services.regrade import unknown_source_agent_failure
from ge_api.services.replacement_failure import (
    ask_demotion,
    fail_replacements,
    fail_stored_attempt,
    inherited_by,
    recheck_replacements,
)
from ge_api.services.replacement_recheck import RECHECK_KEY, ask_recheck
from ge_api.services.results import (
    _recheck_replacement,
    _TrialEvidence,
    ingest_trial_result,
)
from ge_api.services.trial_stream import _attempt_failure
from ge_core.harbor.attempt_outcome import (
    AGENT_ENVIRONMENT_ERROR,
    AGENT_NO_MODEL_CALLS,
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    VERIFIER_NOT_SCORED,
    AttemptFailure,
    recorded_agent_failure,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

SOURCE_FAILURE = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "failed", False)
OWN_FAILURE = AttemptFailure("agent", AGENT_NO_MODEL_CALLS, "no calls", False)
SHAPES = ("retry", "verified", "source-job", "retry-verified")
OTHER = "dev-b"
PRIVATE = "RuntimeError: refused by 10.0.0.5"


@pytest.fixture
def held(monkeypatch):
    """The background work a commit asks for, held so a test runs it in its order."""
    work: list = []
    monkeypatch.setattr("ge_api.db.background._beside", work.append)
    yield work
    for coroutine in work:
        coroutine.close()


def _link(shape: str, source_job: UUID, source_id: UUID) -> dict[str, Any]:
    """The fields that make a job grade the source trial the way *shape* names it."""
    links: dict[str, dict[str, Any]] = {
        "retry": {"retry_of_trial_id": source_id},
        "verified": {
            "source_agent_job_id": source_job,
            "source_agent_provenance": {
                "outcome": "succeeded",
                "trial_id": str(source_id),
            },
        },
        "source-job": {"source_agent_job_id": source_job},
    }
    # `retry_grading_job` writes the retry link and the verified provenance together.
    links["retry-verified"] = {**links["retry"], **links["verified"]}
    return links[shape]


async def _hand_to(seed, owner: str, job_id: UUID, trial_id: UUID | None) -> None:
    """Make *owner* the submitter of the replacement job and trial."""
    if await seed.get(User, owner) is None:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name=owner))
        await seed.flush()
    await seed.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job_id)
        .values(submitted_by=owner)
    )
    if trial_id is not None:
        await seed.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trial_id)
            .values(submitted_by=owner)
        )


async def _world(
    factory, shape: str, *, retries: int = 1, owner: str = "dev-admin", **job_fields
) -> tuple[UUID, UUID, list]:
    """Commit a scored source trial and *retries* chained replacements of *owner*, the
    first named by *shape*; returns the source's id, its job id and their ids."""
    async with factory() as seed:
        seed.add(User(user_id="dev-admin", role=Role.ADMIN, display_name="Dev Admin"))
        await seed.flush()
        source_job = await _batch_job(seed, **job_fields)
        source = await _scored_in(seed, _trial(412), source_job)
        fields, ids, previous = _link(shape, source_job, source.trial_id), [], source
        for _ in range(retries):
            job = await _batch_job(seed, **fields, **job_fields)
            previous = await _scored_in(seed, _trial(412), job)
            await _hand_to(seed, owner, job, previous.trial_id)
            ids.append(previous.trial_id)
            fields = {"retry_of_trial_id": previous.trial_id}
        await seed.commit()
        return source.trial_id, source_job, ids


async def _statuses(factory, trial_id: UUID) -> set[str]:
    """The status of each reward row the trial holds."""
    async with factory() as session:
        return {status for _, status, _ in await _reward_rows(session, trial_id)}


async def _payload(factory, trial_id: UUID) -> dict:
    """The trial's stored payload."""
    async with factory() as session:
        return dict(
            await session.scalar(
                sa.select(Trial.harbor_payload).where(Trial.trial_id == trial_id)
            )
        )


async def _job_status(factory, trial_id: UUID) -> RunStatus:
    """The status of the job the trial ran in."""
    async with factory() as session:
        job = await session.scalar(
            sa.select(JobSubmission)
            .join(Trial, Trial.job_id == JobSubmission.job_id)
            .where(Trial.trial_id == trial_id)
        )
        assert job is not None
        return job.status


def _failure_code(payload: dict) -> str:
    """The code of the agent failure *payload* records."""
    failure = recorded_agent_failure(payload)
    assert failure is not None
    return failure.code


async def _fail_the_source(factory, source_id: UUID) -> tuple[int, list[UUID]]:
    """Fail the stored source as a backfill does; returns the rewards it errored and the
    replacements it failed."""
    replaced: list[UUID] = []
    async with factory() as session:
        source = await session.get(Trial, source_id)
        errored = await fail_stored_attempt(
            session, source, SOURCE_FAILURE, replaced=replaced
        )
        await session.commit()
    return errored, replaced


async def _store_its_own_failure(
    factory, replacement_id: UUID, failure: AttemptFailure = OWN_FAILURE
) -> None:
    """The trial's own writer commits *failure*, its errored rewards and a key."""
    async with factory() as other:
        await other.execute(
            sa.update(Trial)
            .where(Trial.trial_id == replacement_id)
            .values(
                harbor_payload=Trial.harbor_payload.op("||")(
                    {
                        ATTEMPT_OUTCOME_KEY: "failed",
                        ATTEMPT_FAILURE_KEY: failure.projection(),
                        "added": 7,
                    }
                )
            )
        )
        await other.execute(
            sa.update(TrialReward)
            .where(TrialReward.trial_id == replacement_id)
            .values(
                value=None,
                status="errored",
                error=failure.code,
                kind="agent_failed",
            )
        )
        await other.commit()


def _write_after_the_search(monkeypatch, write) -> None:
    """Let *write* (an async callable) run once, right after the walk's first search for
    replacements: a commit the walk's read did not see."""
    search = replacement_failure._graded_replacements
    done: list[bool] = []

    async def search_then_write(*args, **kwargs):
        """Search as the walk does, then write once."""
        found = await search(*args, **kwargs)
        if not done:
            done.append(True)
            await write()
        return found

    monkeypatch.setattr(replacement_failure, "_graded_replacements", search_then_write)


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_key_another_writer_adds_in_the_walks_window_survives(
    isolated_engine, held, monkeypatch, shape
) -> None:
    """A write lands between the walk's read of a replacement and its write: the
    replacement is failed and keeps the key the other writer added."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (replacement_id,) = await _world(factory, shape)

    async def add_a_key() -> None:
        """Another writer commits one key to the replacement's payload."""
        async with factory() as other:
            await other.execute(
                sa.update(Trial)
                .where(Trial.trial_id == replacement_id)
                .values(harbor_payload=Trial.harbor_payload.op("||")({"added": 7}))
            )
            await other.commit()

    _write_after_the_search(monkeypatch, add_a_key)

    errored, replaced = await _fail_the_source(factory, source_id)

    payload = await _payload(factory, replacement_id)
    assert payload["added"] == 7
    assert payload[ATTEMPT_OUTCOME_KEY] == "failed"
    assert _failure_code(payload) == AGENT_ENVIRONMENT_ERROR
    assert replaced == [replacement_id] and errored == 2
    assert await _statuses(factory, replacement_id) == {"errored"}


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_failure_a_replacement_stores_in_the_walks_window_is_kept(
    isolated_engine, held, monkeypatch, shape
) -> None:
    """The replacement fails on its own between the walk's read and its write: the walk
    leaves that failure, its rewards and its other keys alone and does not report it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (replacement_id,) = await _world(factory, shape)

    _write_after_the_search(
        monkeypatch, partial(_store_its_own_failure, factory, replacement_id)
    )

    errored, replaced = await _fail_the_source(factory, source_id)

    payload = await _payload(factory, replacement_id)
    assert _failure_code(payload) == AGENT_NO_MODEL_CALLS
    assert payload["added"] == 7
    assert replaced == [] and errored == 1
    assert await _statuses(factory, replacement_id) == {"errored"}


async def test_a_failure_a_replacement_stores_after_its_recheck_read_is_kept(
    isolated_engine, held
) -> None:
    """Ingest's recheck reads a failure on the source, and the replacement fails on its
    own before the recheck writes: the replacement keeps its failure and its rewards."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (replacement_id,) = await _world(factory, "retry")

    async def read_then_fail_on_its_own(session, *, source_payload):
        """The recheck's read finds the source's failure; the replacement's own lands
        right after it."""
        await _store_its_own_failure(factory, replacement_id)
        return SOURCE_FAILURE

    async with factory() as session:
        await _recheck_replacement(
            session,
            trial_id=replacement_id,
            retry_of_trial_id=source_id,
            source_agent_job_id=None,
            read=read_then_fail_on_its_own,
        )
        await session.commit()

    payload = await _payload(factory, replacement_id)
    assert _failure_code(payload) == AGENT_NO_MODEL_CALLS
    assert payload["added"] == 7
    assert await _statuses(factory, replacement_id) == {"errored"}


async def test_the_walk_goes_no_deeper_than_a_replacement_it_skips(
    isolated_engine, held, monkeypatch
) -> None:
    """The first replacement fails on its own in the walk's window: the walk goes no
    deeper, and the recheck leaves its retry with that failure, never the source's."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (first_id, second_id) = await _world(factory, "retry", retries=2)

    # Review finding shown invalid: no lock is added, and each walk goes from a trial to
    # its replacements, never back, so two ingests cannot wait on each other. This write
    # is the state the replacement's own ingest commits; its walk has its own tests.
    _write_after_the_search(
        monkeypatch, partial(_store_its_own_failure, factory, first_id)
    )

    errored, replaced = await _fail_the_source(factory, source_id)

    assert replaced == [] and errored == 1
    assert await _statuses(factory, second_id) == {"scored"}
    while held:
        await held.pop(0)
    assert _failure_code(await _payload(factory, second_id)) == AGENT_NO_MODEL_CALLS
    assert await _statuses(factory, second_id) == {"errored"}


async def test_a_skipped_replacement_does_not_queue_the_sources_recheck_twice(
    isolated_engine, held, monkeypatch
) -> None:
    """The walk's own ask and the one a skipped replacement adds are one recheck."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (first_id,) = await _world(factory, "retry")
    _write_after_the_search(
        monkeypatch, partial(_store_its_own_failure, factory, first_id)
    )

    async with factory() as session:
        source = await session.get(Trial, source_id)
        assert source is not None
        await fail_stored_attempt(session, source, SOURCE_FAILURE)
        assert len(session.sync_session.info[RECHECK_KEY][1]) == 1
        await session.commit()


@pytest.mark.parametrize("skipped", [False, True])
async def test_only_a_replacement_the_walk_failed_adds_its_job(
    isolated_engine, held, monkeypatch, skipped
) -> None:
    """The source's job is always in *jobs*; a replacement's only when this walk
    failed it, so a skipped one is left to the writer that failed it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, source_job, (first_id,) = await _world(factory, "retry")
    async with factory() as session:
        first_job = await session.scalar(
            sa.select(Trial.job_id).where(Trial.trial_id == first_id)
        )
    assert first_job is not None
    if skipped:
        _write_after_the_search(
            monkeypatch, partial(_store_its_own_failure, factory, first_id)
        )

    jobs: set[UUID] = set()
    async with factory() as session:
        source = await session.get(Trial, source_id)
        assert source is not None
        await fail_stored_attempt(session, source, SOURCE_FAILURE, jobs=jobs)
        await session.commit()

    assert jobs == ({source_job} if skipped else {source_job, first_job})


async def test_an_equal_recheck_is_queued_once_and_another_trials_beside_it(
    isolated_engine,
) -> None:
    """Asks for the same trial are one recheck; a different trial's is its own."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    one, other = uuid4(), uuid4()
    async with factory() as session:
        for trial_id in (one, one, other):
            ask_recheck(session, partial(recheck_replacements, trial_id=trial_id))
        assert len(session.sync_session.info[RECHECK_KEY][1]) == 2


async def test_equal_demotion_asks_are_queued_once_whatever_order_the_jobs_come_in(
    isolated_engine,
) -> None:
    """Two asks to demote the same jobs are one ask, so a recheck and an ingest walk in
    one transaction run one demotion scan."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    first, second = uuid4(), uuid4()
    async with factory() as session:
        ask_demotion(session, {first, second})
        ask_demotion(session, [second, first])
        assert len(session.sync_session.info[RECHECK_KEY][1]) == 1


class _Counted:
    """A trial id that counts every comparison made against another one."""

    compared = 0

    def __init__(self, value: UUID) -> None:
        """Hold *value*."""
        self.value = value

    def __hash__(self) -> int:
        """Hash as the id does."""
        return hash(self.value)

    def __eq__(self, other: object) -> bool:
        """Count the comparison, then compare ids."""
        _Counted.compared += 1
        return isinstance(other, _Counted) and self.value == other.value


async def _nothing(session, *, key: object) -> None:
    """A recheck that reads and writes nothing."""


async def test_asking_many_distinct_rechecks_compares_no_ask_with_the_others(
    isolated_engine,
) -> None:
    """Queuing an ask costs the same however many are queued, so a backfill that asks
    for thousands does not compare each with every earlier one."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _Counted.compared = 0
    async with factory() as session:
        for _ in range(200):
            ask_recheck(session, partial(_nothing, key=_Counted(uuid4())))
        assert len(session.sync_session.info[RECHECK_KEY][1]) == 200
    assert _Counted.compared < 200


async def test_a_rewalk_rechecks_below_a_replacement_failed_on_its_grader(
    isolated_engine, held, monkeypatch
) -> None:
    """A rewalk skips a replacement that fails on its grader meanwhile, and a recheck
    gives the retry below it the source's agent failure and fails its job."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, source_job, (first_id, second_id) = await _world(
        factory, "retry", retries=2, kind="harbor_run"
    )
    await _store_its_own_failure(factory, source_id, SOURCE_FAILURE)
    grader = AttemptFailure("verifier", VERIFIER_NOT_SCORED, "judge refused", True)
    _write_after_the_search(
        monkeypatch, partial(_store_its_own_failure, factory, first_id, grader)
    )

    async with factory() as session:
        report = await backfill_attempt_outcomes(
            session, job_id=source_job, include_stored_failures=True
        )
        await session.commit()

    assert report.replacement_trial_ids == []
    assert await _statuses(factory, second_id) == {"scored"}
    while held:
        await held.pop(0)
    assert _failure_code(await _payload(factory, second_id)) == AGENT_ENVIRONMENT_ERROR
    assert await _statuses(factory, second_id) == {"errored"}
    assert await _job_status(factory, second_id) == RunStatus.FAILED
    assert (await _payload(factory, first_id))[ATTEMPT_FAILURE_KEY][
        "phase"
    ] == "verifier"


async def _ingest_the_source(
    factory,
    source_id: UUID,
    source_job: UUID,
    usage: int,
    evidence: _TrialEvidence | None = None,
) -> None:
    """Ingest the source trial again with *usage* tokens, as a late grade of it; zero
    tokens is an agent failure, which ingest stores and then walks."""
    async with factory() as session:
        await ingest_trial_result(
            session,
            _trial_result(source_id, usage=usage, rewards={"reward": 0.0}),
            job_id=source_job,
            submitted_by="dev-admin",
            _evidence=evidence,
        )
        await session.commit()


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_sources_failure_that_ingest_stores_fails_its_scored_replacement(
    isolated_engine, held, shape
) -> None:
    """The source's own ingest stores an agent failure after its replacement scored and
    walks the replacement as the backfills do, whichever way it names its source."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, source_job, (replacement_id,) = await _world(factory, shape)

    await _ingest_the_source(factory, source_id, source_job, 0)

    source = recorded_agent_failure(await _payload(factory, source_id))
    assert source is not None
    assert await _statuses(factory, replacement_id) == {"errored"}
    assert recorded_agent_failure(await _payload(factory, replacement_id)) == source


async def test_a_sources_failure_that_ingest_stores_fails_its_replacements_job(
    isolated_engine, held
) -> None:
    """The replacement was its job's one attempt, so once ingest's commit and the
    demotion it asked for ran the job ends failed, as after a backfill."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, source_job, (replacement_id,) = await _world(
        factory, "retry", kind="harbor_run"
    )

    await _ingest_the_source(factory, source_id, source_job, 0)
    while held:
        await held.pop(0)

    assert await _statuses(factory, replacement_id) == {"errored"}
    assert await _job_status(factory, replacement_id) == RunStatus.FAILED


async def test_a_source_ingest_with_no_failure_leaves_its_replacement_scored(
    isolated_engine, held
) -> None:
    """The control: a source that ingests clean passes nothing to its replacement."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, source_job, (replacement_id,) = await _world(factory, "retry")

    await _ingest_the_source(factory, source_id, source_job, 412)

    assert recorded_agent_failure(await _payload(factory, source_id)) is None
    assert await _statuses(factory, replacement_id) == {"scored"}


async def test_a_sources_ingested_failure_reaches_a_retry_of_a_retry(
    isolated_engine, held
) -> None:
    """The walk goes down the chain, as a backfill's does."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, source_job, chain = await _world(factory, "retry", retries=2)

    await _ingest_the_source(factory, source_id, source_job, 0)

    for replacement_id in chain:
        assert await _statuses(factory, replacement_id) == {"errored"}


@pytest.mark.parametrize("side", ["source", "replacement"])
async def test_a_replacement_scored_in_the_ingest_walks_window_fails_on_either_recheck(
    isolated_engine, held, monkeypatch, side
) -> None:
    """A replacement scored right after the source ingest's walk searched is errored by
    either side's recheck: the walk missed it and its own read missed the failure."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, source_job, _ = await _world(factory, "retry", retries=0)
    async with factory() as seed:
        replacement_job = await _batch_job(seed, retry_of_trial_id=source_id)
        await seed.commit()
    scored: list[tuple[UUID, list]] = []

    async def score_the_replacement() -> None:
        """The replacement's ingest commits a score read before the failure."""
        scored.append(await _ingest_replacement(factory, replacement_job, held))

    _write_after_the_search(monkeypatch, score_the_replacement)

    before = len(held)
    await _ingest_the_source(factory, source_id, source_job, 0)

    replacement_id, replacement_asked = scored[0]
    source_asked = [work for work in held[before:] if work not in replacement_asked]
    assert len(source_asked) == 1 and len(replacement_asked) == 1
    assert await _statuses(factory, replacement_id) == {"scored"}

    for coroutine in source_asked if side == "source" else replacement_asked:
        await coroutine

    assert await _statuses(factory, replacement_id) == {"errored"}


async def _ingest_replacement(
    factory, job_id: UUID, held: list, owner: str = "dev-admin"
) -> tuple[UUID, list]:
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
            submitted_by=owner,
            _evidence=_TrialEvidence(),
        )
        await session.commit()
    return trial_id, held[before:]


async def _shown_to(factory, trial_id: UUID, user_id: str) -> dict:
    """The attempt failure *user_id*'s read of the trial shows."""
    async with factory() as session:
        trial = await session.get(Trial, trial_id)
        reader = Principal(user_id=user_id, role=Role.CONTRIBUTOR)
        shown = _attempt_failure(trial, reader)
    assert shown is not None
    return shown


def _a_private_agent_error() -> _TrialEvidence:
    """The evidence that makes a source's ingest store an environment error."""
    info = {
        "exception_type": "RuntimeError",
        "exception_message": "refused by 10.0.0.5",
    }
    return _TrialEvidence(agent_record={"exception_info": info})


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_backfill_gives_another_submitters_replacement_no_message(
    isolated_engine, held, shape
) -> None:
    """B's replacement of A's failed source keeps its code and phase, but not text that
    A's own read hides from B."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, chain = await _world(factory, shape, retries=2, owner=OTHER)

    await _fail_the_source(factory, source_id)

    for replacement_id in chain:
        shown = await _shown_to(factory, replacement_id, OTHER)
        assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
        assert shown.get("message") is None


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_sources_ingest_gives_another_submitters_replacement_no_message(
    isolated_engine, held, shape
) -> None:
    """Live ingest of A's failure writes B's replacement as the backfill does: the
    text stays out of it, while A's own read of the source still shows it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, source_job, (replacement_id,) = await _world(factory, shape, owner=OTHER)

    await _ingest_the_source(
        factory, source_id, source_job, 0, _a_private_agent_error()
    )

    shown = await _shown_to(factory, replacement_id, OTHER)
    assert (shown["phase"], shown["code"]) == ("agent", AGENT_ENVIRONMENT_ERROR)
    assert shown.get("message") is None
    assert (await _shown_to(factory, source_id, "dev-admin"))["message"] == PRIVATE


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_replacements_own_ingest_stores_another_sources_failure_no_message(
    isolated_engine, held, shape
) -> None:
    """A replacement B's job ingests after A's source failed stores the failure its
    source stored, with no message."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, source_job, _ = await _world(factory, shape, retries=0)
    await _fail_the_source(factory, source_id)
    async with factory() as seed:
        job = await _batch_job(seed, **_link(shape, source_job, source_id))
        await _hand_to(seed, OTHER, job, None)
        await seed.commit()

    replacement_id, _ = await _ingest_replacement(factory, job, held, OTHER)

    shown = await _shown_to(factory, replacement_id, OTHER)
    assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
    assert shown.get("message") is None


@pytest.mark.parametrize("shape", SHAPES)
async def test_the_sources_own_submitter_keeps_the_message_on_each_path(
    isolated_engine, held, shape
) -> None:
    """The control: a replacement its source's submitter owns still shows the text,
    whether the backfill or its own ingest wrote it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, source_job, (replacement_id,) = await _world(factory, shape)
    await _fail_the_source(factory, source_id)
    async with factory() as seed:
        job = await _batch_job(seed, **_link(shape, source_job, source_id))
        await seed.commit()
    ingested_id, _ = await _ingest_replacement(factory, job, held)

    for trial_id in (replacement_id, ingested_id):
        shown = await _shown_to(factory, trial_id, "dev-admin")
        assert shown["message"] == SOURCE_FAILURE.message


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_returning_submitter_keeps_the_message_past_anothers_replacement(
    isolated_engine, held, shape
) -> None:
    """A's replacement of B's replacement of A's source shows A the text, though B's
    replacement between them does not carry it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (middle_id, last_id) = await _world(
        factory, shape, retries=2, owner=OTHER
    )
    async with factory() as seed:
        job = await seed.scalar(
            sa.select(Trial.job_id).where(Trial.trial_id == last_id)
        )
        assert job is not None
        await _hand_to(seed, "dev-admin", job, last_id)
        await seed.commit()

    await _fail_the_source(factory, source_id)

    assert (await _shown_to(factory, middle_id, OTHER)).get("message") is None
    shown = await _shown_to(factory, last_id, "dev-admin")
    assert shown["message"] == SOURCE_FAILURE.message


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(("who", "kept"), [("dev-admin", True), ("dev-c", False)])
async def test_a_retry_below_anothers_replacement_follows_the_source_submitter(
    isolated_engine, held, shape, who, kept
) -> None:
    """A retry of B's replacement of A's failed source stores A's text for A, though B's
    replacement between them holds none, and none for a third user."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (middle_id,) = await _world(factory, shape, owner=OTHER)
    await _fail_the_source(factory, source_id)
    async with factory() as seed:
        job = await _batch_job(seed, retry_of_trial_id=middle_id)
        await _hand_to(seed, who, job, None)
        await seed.commit()

    last_id, _ = await _ingest_replacement(factory, job, held, who)

    assert (await _shown_to(factory, middle_id, OTHER)).get("message") is None
    shown = await _shown_to(factory, last_id, who)
    assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
    assert shown.get("message") == (SOURCE_FAILURE.message if kept else None)


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_walk_started_below_anothers_replacement_keeps_the_owners_message(
    isolated_engine, held, shape
) -> None:
    """When B's replacement stores A's failure cut, the walk below it still hands A's
    own retry the root's whole failure, as the walk from the root does."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (middle_id, last_id) = await _world(
        factory, shape, retries=2, owner=OTHER
    )
    async with factory() as seed:
        job = await seed.scalar(
            sa.select(Trial.job_id).where(Trial.trial_id == last_id)
        )
        assert job is not None
        await _hand_to(seed, "dev-admin", job, last_id)
        await seed.commit()
    await _store_its_own_failure(factory, source_id, SOURCE_FAILURE)
    cut = inherited_by(SOURCE_FAILURE, OTHER, "dev-admin")

    async with factory() as session:
        middle = await session.get(Trial, middle_id)
        assert middle is not None
        await fail_stored_attempt(session, middle, cut)
        await session.commit()

    assert (await _shown_to(factory, middle_id, OTHER)).get("message") is None
    shown = await _shown_to(factory, last_id, "dev-admin")
    assert shown["message"] == SOURCE_FAILURE.message


@pytest.mark.parametrize("shape", ["retry", "retry-verified"])
async def test_a_verifier_failure_between_does_not_hold_back_the_owners_message(
    isolated_engine, held, shape
) -> None:
    """A trial between that failed in the verifier has no agent text of its own, so a
    walk below it still hands the owner's retry the root's whole failure."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (middle_id, below_id, last_id) = await _world(
        factory, shape, retries=3, owner=OTHER
    )
    async with factory() as seed:
        job = await seed.scalar(
            sa.select(Trial.job_id).where(Trial.trial_id == last_id)
        )
        assert job is not None
        await _hand_to(seed, "dev-admin", job, last_id)
        await seed.commit()
    await _store_its_own_failure(factory, source_id, SOURCE_FAILURE)
    grader = AttemptFailure("verifier", VERIFIER_NOT_SCORED, "grader crashed", False)
    await _store_its_own_failure(factory, middle_id, grader)
    cut = inherited_by(SOURCE_FAILURE, OTHER, "dev-admin")

    async with factory() as session:
        below = await session.get(Trial, below_id)
        assert below is not None
        await fail_stored_attempt(session, below, cut)
        await session.commit()

    shown = await _shown_to(factory, last_id, "dev-admin")
    assert shown["message"] == SOURCE_FAILURE.message


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(("who", "kept"), [(OTHER, True), ("dev-admin", False)])
async def test_a_walk_at_a_replacements_own_failure_keeps_it_with_its_submitter(
    isolated_engine, held, shape, who, kept
) -> None:
    """A failure B's replacement stored itself is B's text: B's retry below it gets it
    whole and the source's submitter, whose run it is not, gets the cut copy."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (middle_id, last_id) = await _world(
        factory, shape, retries=2, owner=OTHER
    )
    async with factory() as seed:
        job = await seed.scalar(
            sa.select(Trial.job_id).where(Trial.trial_id == last_id)
        )
        assert job is not None
        await _hand_to(seed, who, job, last_id)
        await seed.commit()
    await _store_its_own_failure(factory, source_id, SOURCE_FAILURE)
    own = AttemptFailure("agent", SOURCE_FAILURE.code, "ValueError: its own", False)

    async with factory() as session:
        middle = await session.get(Trial, middle_id)
        assert middle is not None
        await fail_stored_attempt(session, middle, own)
        await session.commit()

    shown = await _shown_to(factory, last_id, who)
    assert shown.get("message") == (own.message if kept else None)


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(("who", "kept"), [("dev-admin", True), (OTHER, False)])
async def test_a_walk_from_the_root_past_a_failed_cut_copy_keeps_the_owners_text(
    isolated_engine, held, shape, who, kept
) -> None:
    """B's replacement already holds the source's failure cut, and a scored retry below
    it, walked from the source, gets the whole failure only if its submitter ran it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (middle_id, last_id) = await _world(
        factory, shape, retries=2, owner=OTHER
    )
    async with factory() as seed:
        job = await seed.scalar(
            sa.select(Trial.job_id).where(Trial.trial_id == last_id)
        )
        assert job is not None
        await _hand_to(seed, who, job, last_id)
        await seed.commit()
    await _store_its_own_failure(factory, source_id, SOURCE_FAILURE)
    cut = inherited_by(SOURCE_FAILURE, OTHER, "dev-admin")
    await _store_its_own_failure(factory, middle_id, cut)

    await _fail_the_source(factory, source_id)

    shown = await _shown_to(factory, last_id, who)
    assert shown.get("message") == (SOURCE_FAILURE.message if kept else None)


@pytest.mark.parametrize("path", ["ingest", "walk"])
async def test_a_retry_below_anothers_own_failure_is_not_given_the_roots_text(
    isolated_engine, held, path
) -> None:
    """B's replacement failed on a text of its own and its retry holds that failure cut,
    so the source's submitter's retry of it gets none of the source's different text."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (middle_id, last_id) = await _world(
        factory, "retry", retries=2, owner=OTHER
    )
    async with factory() as seed:
        last_job = await seed.scalar(
            sa.select(Trial.job_id).where(Trial.trial_id == last_id)
        )
        assert last_job is not None
        await _hand_to(seed, "dev-c", last_job, last_id)
        await seed.commit()
    await _store_its_own_failure(factory, source_id, SOURCE_FAILURE)
    own = AttemptFailure("agent", SOURCE_FAILURE.code, "ValueError: its own", False)
    async with factory() as session:
        middle = await session.get(Trial, middle_id)
        assert middle is not None
        await fail_stored_attempt(session, middle, own)
        await session.commit()
    async with factory() as seed:
        job = await _batch_job(seed, retry_of_trial_id=last_id)
        retry = await _scored_in(seed, _trial(412), job) if path == "walk" else None
        await _hand_to(seed, "dev-admin", job, retry.trial_id if retry else None)
        await seed.commit()
    if retry is None:
        retry_id, _ = await _ingest_replacement(factory, job, held, "dev-admin")
    else:
        retry_id = retry.trial_id
        async with factory() as session:
            last = await session.get(Trial, last_id)
            assert last is not None
            stored = recorded_agent_failure(last.harbor_payload or {})
            assert stored is not None and stored.message is None
            await fail_replacements(session, last, stored)
            await session.commit()

    shown = await _shown_to(factory, retry_id, "dev-admin")
    assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
    assert shown.get("message") is None


@pytest.mark.parametrize(
    ("who", "kept"), [("dev-admin", True), (OTHER, False), ("dev-c", False)]
)
async def test_a_retry_below_a_source_only_regrade_follows_the_source_jobs_owner(
    isolated_engine, held, who, kept
) -> None:
    """A retry of another user's source-only regrade shows the text to the user who
    submitted the source job, not to the regrader or anyone else."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (regrade_id,) = await _world(factory, "source-job", owner=OTHER)
    await _fail_the_source(factory, source_id)
    async with factory() as seed:
        job = await _batch_job(seed, retry_of_trial_id=regrade_id)
        await _hand_to(seed, who, job, None)
        await seed.commit()

    retry_id, _ = await _ingest_replacement(factory, job, held, who)

    shown = await _shown_to(factory, retry_id, who)
    assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
    assert shown.get("message") == (SOURCE_FAILURE.message if kept else None)


def test_a_reward_counted_exceptions_type_is_kept_for_every_submitter() -> None:
    """Another submitter's replacement keeps the type name of an exception whose reward
    Harbor counts, which the graded repair reads back, and none of its text."""
    refusal = AttemptFailure(
        "agent",
        AGENT_ENVIRONMENT_ERROR,
        "AgentSafetyRefusalError: ran claude --print",
        False,
    )

    shown = inherited_by(refusal, OTHER, "dev-admin")

    assert shown.message == "AgentSafetyRefusalError"
    assert inherited_by(refusal, "dev-admin", "dev-admin") == refusal


def test_the_platforms_withheld_grade_text_is_kept_for_every_submitter() -> None:
    """The withheld-grade text is the platform's, not a source's exception, so another
    submitter's replacement keeps it; a source's own text it does not."""
    withheld = unknown_source_agent_failure()

    assert inherited_by(withheld, OTHER, "dev-admin") == withheld
    assert inherited_by(SOURCE_FAILURE, OTHER, "dev-admin").message is None


async def test_a_failing_background_start_logs_its_error_class_and_no_bound_values(
    caplog,
) -> None:
    """A database error repeats the values bound to its statement, so the warning for a
    start that raises names only the error's class."""

    async def breaks() -> None:
        """A start whose statement the database rejects, with a value bound to it."""
        raise ValueError("trial-payload-marker")

    with caplog.at_level(logging.WARNING, logger="ge_api.db.background"):
        run_beside(breaks, "a start")
        await drain_beside()

    assert "a start failed: ValueError" in caplog.text
    assert "trial-payload-marker" not in caplog.text


ROOT_OWN = AttemptFailure("agent", SOURCE_FAILURE.code, PRIVATE, False)
WHO_READS = [("dev-admin", False), (OTHER, True)]


@pytest.mark.parametrize(("who", "kept"), WHO_READS)
async def test_a_walk_below_a_source_only_roots_own_failure_keeps_it_with_the_root(
    isolated_engine, held, who, kept
) -> None:
    """B's source-only grading of A's passing source failed on a text of its own and its
    replacement holds it cut; a retry below reads it only if B submitted that retry."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, _, (root_id, middle_id, last_id) = await _world(
        factory, "source-job", retries=3, owner=OTHER
    )
    async with factory() as seed:
        last_job = await seed.scalar(
            sa.select(Trial.job_id).where(Trial.trial_id == last_id)
        )
        assert last_job is not None
        await _hand_to(seed, who, last_job, last_id)
        await seed.commit()
    await _store_its_own_failure(factory, root_id, ROOT_OWN)
    async with factory() as session:
        middle = await session.get(Trial, middle_id)
        assert middle is not None
        cut = inherited_by(ROOT_OWN, "dev-c", OTHER)
        await fail_stored_attempt(session, middle, cut)
        await session.commit()

    shown = await _shown_to(factory, last_id, who)

    assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
    assert shown.get("message") == (PRIVATE if kept else None)


@pytest.mark.parametrize(("who", "kept"), WHO_READS)
async def test_a_retry_of_a_source_only_roots_own_failure_ingests_it_with_the_root(
    isolated_engine, held, who, kept
) -> None:
    """B's source-only grading of A's passing source failed on a text of its own; its
    retry ingests that failure with the text only if B submitted the retry."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, _, (root_id,) = await _world(factory, "source-job", owner=OTHER)
    await _store_its_own_failure(factory, root_id, ROOT_OWN)
    async with factory() as seed:
        # Review finding shown invalid: ingest reads the stored lineage, not admission;
        # a retry admitted before its root failed ingests after, as this one does.
        job = await _batch_job(seed, retry_of_trial_id=root_id)
        await _hand_to(seed, who, job, None)
        await seed.commit()

    retry_id, _ = await _ingest_replacement(factory, job, held, who)

    shown = await _shown_to(factory, retry_id, who)
    assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
    assert shown.get("message") == (PRIVATE if kept else None)
