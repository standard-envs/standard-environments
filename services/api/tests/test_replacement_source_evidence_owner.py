"""A retry's ingest and its recheck resolve the agent run's submitter with the retained
evidence the failure was read with, so a source that evidence proves passed leaves the
root's text its own."""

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
    _shown_to,
    _store_its_own_failure,
    held,  # noqa: F401 (fixture)
)

from ge_api.db.tables import User
from ge_api.services.results import _TrialEvidence, ingest_trial_result
from ge_core.harbor.attempt_outcome import AttemptFailure
from ge_core.ports.identity import Role

ROOT_OWN = AttemptFailure("agent", SOURCE_FAILURE.code, PRIVATE, False)
#: The retained agent trial of A's source, which stores no trial of its own.
PASSED = _TrialEvidence(agent_record={"agent_result": {"n_input_tokens": 412}})


@pytest.mark.parametrize("failed_first", [True, False], ids=["ingest", "recheck"])
@pytest.mark.parametrize(("who", "kept"), [("dev-admin", False), (OTHER, True)])
async def test_a_retry_below_a_passing_sources_root_reads_its_text_by_the_evidence(
    isolated_engine,
    held,  # noqa: F811
    who,
    kept,
    failed_first,
) -> None:
    """A's source passed and stored no trial, so B's grading of it owns its failure; a
    retry of it reads that text only if B submitted the retry, whether the retry's
    ingest or its recheck found the failure."""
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
