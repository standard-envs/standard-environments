"""A replacement walk's lineage root: looked up only for a trial a job regrades or
retries, and holding a source-only root's own failure text (#2649)."""

from __future__ import annotations

from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_attempt_outcome_backfill import (
    _failed_split_agent_job,
    _failed_split_agent_trial,
    _trial,
)
from test_attempt_outcome_backfill_replacements import (
    _batch_job,
    _grader_errored_in,
    _proven,
    _scored_in,
    _stored,
)
from test_replacement_writer import (
    OTHER,
    PRIVATE,
    SOURCE_FAILURE,
    _hand_to,
    _ingest_replacement,
    _shown_to,
    _store_its_own_failure,
    _world,
    held,  # noqa: F401 (fixture)
)

from ge_api.db.tables import JobSubmission, Trial
from ge_api.services import replacement_failure
from ge_api.services.attempt_outcome_backfill import backfill_attempt_outcomes
from ge_api.services.regrade import resolve_regrade_roots
from ge_api.services.replacement_failure import fail_stored_attempt, inherited_by
from ge_core.harbor.attempt_outcome import AGENT_ENVIRONMENT_ERROR, AttemptFailure

THIRD = "third-user"


async def test_a_regrade_root_holds_the_trials_between_as_their_agent_failures(
    isolated_engine,
) -> None:
    """A root keeps each trial between by its agent failure, so a batch of roots holds
    no trial row and payload (#2649's P2 finding)."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, _, (middle_id, last_id) = await _world(factory, "retry", retries=2, owner=OTHER)
    own = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "ValueError: own", False)
    await _store_its_own_failure(factory, middle_id, own)
    async with factory() as session:
        last = await session.get(Trial, last_id)
        assert last is not None
        root = (await resolve_regrade_roots(session, [last]))[last_id]

    assert root.between == (own,)


@pytest.mark.parametrize("regrade", [False, True], ids=["ordinary", "regrade"])
async def test_a_walk_resolves_a_lineage_root_only_below_a_regrade(
    session, users, monkeypatch, regrade
) -> None:
    """A failed trial no job regrades starts its walk with no root lookup, which would
    cost several queries on every failure a backfill page reads."""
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


ROOT_OWN = AttemptFailure("agent", SOURCE_FAILURE.code, PRIVATE, False)
WHO_READS = [("dev-admin", False), (OTHER, True)]


@pytest.mark.parametrize(("who", "kept"), WHO_READS)
async def test_a_walk_below_a_source_only_roots_own_failure_keeps_it_with_the_root(
    isolated_engine,
    held,  # noqa: F811
    who,
    kept,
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
    isolated_engine,
    held,  # noqa: F811
    who,
    kept,
) -> None:
    """B's source-only grading of A's passing source failed on a text of its own; its
    retry ingests that failure with the text only if B submitted the retry."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, _, (root_id,) = await _world(factory, "source-job", owner=OTHER)
    async with factory() as seed:
        # Review finding shown invalid: ingest reads the stored lineage, not admission;
        # this retry is admitted before its root failed and ingests after it did.
        job = await _batch_job(seed, retry_of_trial_id=root_id)
        await _hand_to(seed, who, job, None)
        await seed.commit()
    await _store_its_own_failure(factory, root_id, ROOT_OWN)

    retry_id, _ = await _ingest_replacement(factory, job, held, who)

    shown = await _shown_to(factory, retry_id, who)
    assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
    assert shown.get("message") == (PRIVATE if kept else None)


async def test_a_walk_does_not_pass_its_failure_below_a_replacement_of_another_agent(
    isolated_engine,
    held,  # noqa: F811
) -> None:
    """A replacement that verified another agent holds that agent's cut failure, which
    equals this failure's cut, so the walk keeps it and a retry reads that agent's."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (middle_id, last_id) = await _world(
        factory, "retry", retries=2, owner=OTHER
    )
    async with factory() as seed:
        agent_job = await _batch_job(seed)
        agent = await _scored_in(seed, _trial(412), agent_job)
        await _hand_to(seed, "dev-c", agent_job, agent.trial_id)
        jobs = {
            trial_id: await seed.scalar(
                sa.select(Trial.job_id).where(Trial.trial_id == trial_id)
            )
            for trial_id in (middle_id, last_id)
        }
        await seed.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == jobs[middle_id])
            .values(
                source_agent_job_id=agent_job,
                source_agent_provenance={
                    "outcome": "succeeded",
                    "trial_id": str(agent.trial_id),
                },
            )
        )
        await _hand_to(seed, "dev-admin", jobs[last_id], last_id)
        await seed.commit()
    await _store_its_own_failure(
        factory, middle_id, inherited_by(SOURCE_FAILURE, OTHER, "dev-c")
    )
    async with factory() as session:
        source = await session.get(Trial, source_id)
        assert source is not None
        await fail_stored_attempt(session, source, ROOT_OWN)
        await session.commit()

    shown = await _shown_to(factory, last_id, "dev-admin")

    assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
    assert shown.get("message") is None


async def test_a_walk_passes_a_carried_agents_failure_below_its_cut_copy(
    isolated_engine,
    held,  # noqa: F811
) -> None:
    """A replacement that verified the agent whose failure the walk carries holds that
    failure's cut copy, so a retry below it by that agent's owner reads the whole."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    # Rows stored before #397 (2026-09-15) chain each retry to the one it retried;
    # admission now stores the lineage root, so only those rows nest below a retry.
    source_id, _, (first_id, second_id, last_id) = await _world(
        factory, "retry", retries=3, owner=OTHER
    )
    carried = AttemptFailure(
        "agent", SOURCE_FAILURE.code, "RuntimeError: carried", False
    )
    async with factory() as seed:
        agent_job = await _batch_job(seed)
        agent = await _scored_in(seed, _trial(412), agent_job)
        await _hand_to(seed, "dev-c", agent_job, agent.trial_id)
        for trial_id in (first_id, second_id):
            await seed.execute(
                sa.update(JobSubmission)
                .where(
                    JobSubmission.job_id
                    == sa.select(Trial.job_id).where(Trial.trial_id == trial_id)
                )
                .values(
                    source_agent_job_id=agent_job,
                    source_agent_provenance={
                        "outcome": "succeeded",
                        "trial_id": str(agent.trial_id),
                    },
                )
            )
        last_job = await seed.scalar(
            sa.select(Trial.job_id).where(Trial.trial_id == last_id)
        )
        assert last_job is not None
        await _hand_to(seed, "dev-c", last_job, last_id)
        await seed.commit()
    await _store_its_own_failure(factory, agent.trial_id, carried)
    await _store_its_own_failure(
        factory, second_id, inherited_by(carried, OTHER, "dev-c")
    )
    async with factory() as session:
        source = await session.get(Trial, source_id)
        assert source is not None
        await fail_stored_attempt(session, source, ROOT_OWN)
        await session.commit()

    shown = await _shown_to(factory, last_id, "dev-c")

    assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
    assert shown.get("message") == carried.message


async def test_a_recheck_below_a_source_agents_cut_copy_passes_the_agents_whole_failure(
    isolated_engine,
    held,  # noqa: F811
) -> None:
    """A recheck of a replacement holding its verified agent's cut failure restores the
    whole one, which a failed retry of that agent passes on to the agent's owner."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    # A chain stored before #397 again: the last retry nests below the second.
    agent_id, agent_job, (first_id, second_id, last_id) = await _world(
        factory, "verified", retries=3, owner=OTHER
    )
    carried = AttemptFailure(
        "agent", SOURCE_FAILURE.code, "RuntimeError: carried", False
    )
    async with factory() as seed:
        await _hand_to(seed, "dev-c", agent_job, agent_id)
        jobs = {
            trial_id: await seed.scalar(
                sa.select(Trial.job_id).where(Trial.trial_id == trial_id)
            )
            for trial_id in (second_id, last_id)
        }
        await seed.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == jobs[second_id])
            .values(
                source_agent_job_id=agent_job,
                source_agent_provenance={
                    "outcome": "succeeded",
                    "trial_id": str(agent_id),
                },
            )
        )
        await _hand_to(seed, "dev-c", jobs[last_id], last_id)
        await seed.commit()
    await _store_its_own_failure(factory, agent_id, carried)
    cut = inherited_by(carried, OTHER, "dev-c")
    await _store_its_own_failure(factory, first_id, cut)
    await _store_its_own_failure(factory, second_id, cut)
    async with factory() as session:
        await replacement_failure.recheck_replacements(session, trial_id=first_id)
        await session.commit()

    shown = await _shown_to(factory, last_id, "dev-c")

    assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
    assert shown.get("message") == carried.message


@pytest.mark.parametrize(("who", "kept"), [("dev-admin", True), (OTHER, False)])
async def test_a_walk_in_a_looping_lineage_keeps_a_failure_with_its_own_submitter(
    isolated_engine,
    held,  # noqa: F811
    who: str,
    kept: bool,
) -> None:
    """A lineage that loops has no root, so a trial's own failure goes only to its
    submitter's replacement; another user's stores the cut copy."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (retry_id,) = await _world(factory, "retry", owner=who)
    async with factory() as seed:
        job = await seed.scalar(
            sa.select(Trial.job_id).where(Trial.trial_id == source_id)
        )
        await seed.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job)
            .values(retry_of_trial_id=retry_id)
        )
        await seed.commit()
    async with factory() as session:
        source = await session.get(Trial, source_id)
        assert source is not None
        await fail_stored_attempt(session, source, ROOT_OWN)
        await session.commit()

    shown = await _shown_to(factory, retry_id, who)

    assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
    assert shown.get("message") == (PRIVATE if kept else None)


async def test_a_retry_below_a_trial_with_its_own_failure_keeps_it_with_its_submitter(
    isolated_engine,
    held,  # noqa: F811
) -> None:
    """A source-only grading by B holds its own failure; a third user's retry of it
    failed in the agent on a text of its own, and that user's retry of that keeps it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, _, (root_id,) = await _world(factory, "source-job", owner=OTHER)
    await _store_its_own_failure(factory, root_id, ROOT_OWN)
    async with factory() as seed:
        middle_job = await _batch_job(seed, retry_of_trial_id=root_id)
        middle = await _scored_in(seed, _trial(412), middle_job)
        await _hand_to(seed, THIRD, middle_job, middle.trial_id)
        job = await _batch_job(seed, retry_of_trial_id=middle.trial_id)
        await _hand_to(seed, THIRD, job, None)
        await seed.commit()
    mine = AttemptFailure("agent", SOURCE_FAILURE.code, "ValueError: mine", False)
    await _store_its_own_failure(factory, middle.trial_id, mine)

    retry_id, _ = await _ingest_replacement(factory, job, held, THIRD)

    shown = await _shown_to(factory, retry_id, THIRD)
    assert shown.get("message") == "ValueError: mine"
