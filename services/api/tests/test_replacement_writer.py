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
