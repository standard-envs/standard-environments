"""Ingest and recheck resolve a failure's owner from the evidence it was read with, so
a source it proves passed leaves the root's text with the root's submitter."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_attempt_outcome_backfill import FINISHED, _trial
from test_attempt_outcome_backfill_replacements import _batch_job, _scored_in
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

from ge_api.db.tables import User
from ge_api.services.replacement_failure import inherited_from_source
from ge_api.services.results import _TrialEvidence, ingest_trial_result
from ge_core.harbor.attempt_outcome import AttemptFailure
from ge_core.ports.identity import Role

ROOT_OWN = AttemptFailure("agent", SOURCE_FAILURE.code, PRIVATE, False)
THIRD = "third-user"
THEIRS = AttemptFailure("agent", SOURCE_FAILURE.code, "ValueError: theirs", False)
#: The retained agent trial of A's source, which stores no trial of its own.
PASSED = _TrialEvidence(
    agent_record={"agent_result": {"n_input_tokens": 412}}, batch_tree=True
)


@pytest.mark.parametrize("failed_first", [True, False], ids=["ingest", "recheck"])
@pytest.mark.parametrize(("who", "kept"), [("dev-admin", False), (OTHER, True)])
async def test_a_retry_below_a_passing_sources_root_reads_its_text_by_the_evidence(
    isolated_engine,
    held,  # noqa: F811
    who,
    kept,
    failed_first,
) -> None:
    """A's source passed, so B's grading owns its failure and only B's retry reads that
    text, whether the retry's ingest or its recheck found the failure."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="dev-admin", role=Role.ADMIN, display_name="Dev Admin"))
        await seed.flush()
        source_job = await _batch_job(seed)
        await _hand_to(seed, "dev-admin", source_job, None)
        root_job = await _batch_job(seed, source_agent_job_id=source_job)
        root = await _scored_in(seed, _trial(412), root_job)
        await _hand_to(seed, OTHER, root_job, root.trial_id)
        retry_job = await _batch_job(seed, retry_of_trial_id=root.trial_id)
        await _hand_to(seed, who, retry_job, None)
        await seed.commit()
    if failed_first:
        await _store_its_own_failure(factory, root.trial_id, ROOT_OWN)

    retry_id, before = uuid4(), len(held)
    async with factory() as session:
        await ingest_trial_result(
            session,
            {
                "id": str(retry_id),
                "trial_name": "retry",
                "task_name": "apex-agents/world226-bs-01",
                **FINISHED,
                "agent_result": {"n_input_tokens": 412, "n_output_tokens": 412},
                "verifier_result": {"rewards": {"reward": 1.0}},
            },
            job_id=retry_job,
            submitted_by=who,
            _evidence=PASSED,
        )
        await session.commit()
    if not failed_first:
        await _store_its_own_failure(factory, root.trial_id, ROOT_OWN)
        for coroutine in held[before:]:
            await coroutine

    shown = await _shown_to(factory, retry_id, who)
    assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
    assert shown.get("message") == (PRIVATE if kept else None)


@pytest.mark.parametrize(("who", "kept"), [("dev-admin", False), (THIRD, True)])
async def test_a_retry_below_an_own_failure_stores_its_text_only_for_its_submitter(
    isolated_engine,
    held,  # noqa: F811
    who,
    kept,
) -> None:
    """A's source job is graded by B; a third user's retry of that failed in the agent
    on a text of its own, and a retry of it stores that text only for the third user."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, _, (root_id,) = await _world(factory, "source-job", owner=OTHER)
    await _store_its_own_failure(factory, root_id, ROOT_OWN)
    async with factory() as seed:
        middle_job = await _batch_job(seed, retry_of_trial_id=root_id)
        middle = await _scored_in(seed, _trial(412), middle_job)
        await _hand_to(seed, THIRD, middle_job, middle.trial_id)
        # Review finding shown invalid: a retry of a replacement stores that replacement
        # as its parent (`retry_of_trial_id=trial.trial_id`, `jobs.py`); only evidence
        # resolves the root.
        job = await _batch_job(seed, retry_of_trial_id=middle.trial_id)
        await _hand_to(seed, who, job, None)
        await seed.commit()
    await _store_its_own_failure(factory, middle.trial_id, THEIRS)

    retry_id, _ = await _ingest_replacement(factory, job, held, who)

    shown = await _shown_to(factory, retry_id, who)
    assert (shown["phase"], shown["code"]) == ("agent", SOURCE_FAILURE.code)
    assert shown.get("message") == (THEIRS.message if kept else None)


@pytest.mark.parametrize(("who", "kept"), [("dev-admin", False), (OTHER, True)])
async def test_a_root_text_stays_with_its_submitter_when_its_source_fails_later(
    isolated_engine, who, kept
) -> None:
    """A retry below a cut copy of B's own failure keeps that text only for B, though
    B's source reads as failed when the owner is resolved."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (root_id,) = await _world(factory, "source-job", owner=OTHER)
    await _store_its_own_failure(factory, root_id, ROOT_OWN)
    async with factory() as seed:
        middle_job = await _batch_job(seed, retry_of_trial_id=root_id)
        middle = await _scored_in(seed, _trial(412), middle_job)
        await _hand_to(seed, THIRD, middle_job, middle.trial_id)
        await seed.commit()
    cut = AttemptFailure("agent", SOURCE_FAILURE.code, None, False)
    await _store_its_own_failure(factory, middle.trial_id, cut)
    await _store_its_own_failure(factory, source_id, THEIRS)

    async with factory() as session:
        stored = await inherited_from_source(
            session,
            ROOT_OWN,
            owner=who,
            retry_of_trial_id=middle.trial_id,
            source_agent_job_id=None,
        )

    assert (stored.phase, stored.code) == ("agent", SOURCE_FAILURE.code)
    assert stored.message == (PRIVATE if kept else None)


@pytest.mark.parametrize(("who", "kept"), [("dev-admin", True), (OTHER, False)])
async def test_a_failure_read_from_the_source_stays_with_its_submitter_on_equal_text(
    isolated_engine, who, kept
) -> None:
    """When the root's own text equals the failed source's, a retry below a cut copy
    reads it as the source's, so only the source job's submitter keeps it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    source_id, _, (root_id,) = await _world(factory, "source-job", owner=OTHER)
    await _store_its_own_failure(factory, root_id, ROOT_OWN)
    async with factory() as seed:
        middle_job = await _batch_job(seed, retry_of_trial_id=root_id)
        middle = await _scored_in(seed, _trial(412), middle_job)
        await _hand_to(seed, THIRD, middle_job, middle.trial_id)
        await seed.commit()
    cut = AttemptFailure("agent", SOURCE_FAILURE.code, None, False)
    await _store_its_own_failure(factory, middle.trial_id, cut)
    await _store_its_own_failure(factory, source_id, ROOT_OWN)

    async with factory() as session:
        stored = await inherited_from_source(
            session,
            ROOT_OWN,
            owner=who,
            retry_of_trial_id=middle.trial_id,
            source_agent_job_id=None,
        )

    assert (stored.phase, stored.code) == ("agent", SOURCE_FAILURE.code)
    assert stored.message == (PRIVATE if kept else None)
