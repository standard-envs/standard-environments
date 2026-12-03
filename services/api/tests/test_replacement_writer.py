"""Failing a replacement patches only the keys the writer owns, and live ingest of a
source's own failure fails its replacements as the backfills do."""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from attempt_outcome_backfill_support import _trial
from test_attempt_outcome_backfill_replacements import _batch_job, _scored_in

from ge_api.db.background import drain_beside, run_beside
from ge_api.db.tables import JobSubmission, Trial, User
from ge_api.services.regrade import unknown_source_agent_failure
from ge_api.services.replacement_failure import (
    inherited_by,
)
from ge_core.harbor.attempt_outcome import (
    AGENT_ENVIRONMENT_ERROR,
    AttemptFailure,
)
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus

SOURCE_FAILURE = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "failed", False)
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
        source = await _scored_in(seed, _trial(usage=412), source_job)
        fields, ids, previous = _link(shape, source_job, source.trial_id), [], source
        for _ in range(retries):
            job = await _batch_job(seed, **fields, **job_fields)
            previous = await _scored_in(seed, _trial(usage=412), job)
            await _hand_to(seed, owner, job, previous.trial_id)
            ids.append(previous.trial_id)
            fields = {"retry_of_trial_id": previous.trial_id}
        await seed.commit()
        return source.trial_id, source_job, ids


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
