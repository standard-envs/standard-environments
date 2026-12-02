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












