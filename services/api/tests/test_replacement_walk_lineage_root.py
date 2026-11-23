"""A replacement walk looks up a lineage root only for a trial a job regrades or retries
(#2649)."""

from __future__ import annotations

from uuid import uuid4

import pytest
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
    _stored,
)
from test_replacement_writer import OTHER, _store_its_own_failure, _world

from ge_api.db.tables import Trial
from ge_api.services import replacement_failure
from ge_api.services.attempt_outcome_backfill import backfill_attempt_outcomes
from ge_api.services.regrade import resolve_regrade_roots
from ge_core.harbor.attempt_outcome import AGENT_ENVIRONMENT_ERROR, AttemptFailure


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
