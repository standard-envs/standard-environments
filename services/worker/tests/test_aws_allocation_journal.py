"""Crash and competing-worker checks against committed allocation authority."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables.jobs import JobSubmission
from ge_core.aws_batch.models import AllocationIntent, Resources
from ge_worker.aws_batch_journal import PostgresAllocationJournal


async def journal_job(engine):
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    job_id = uuid4()
    async with sessions() as session:
        session.add(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                environment="awsbatch",
                sandbox_vcpus=4,
                sandbox_memory_mib=8192,
                sandbox_disk_gib=100,
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
            )
        )
        await session.commit()
    intent = AllocationIntent(
        group_id=job_id,
        slot_ids=[job_id],
        phase="agent",
        region="us-east-2",
        resources=Resources(vcpus=4, memory_mib=8192),
        deadline=datetime.now(UTC) + timedelta(seconds=30),
        instance_types=["m6i.xlarge"],
        subnets={"az": "subnet"},
    )
    return PostgresAllocationJournal(sessions, AsyncMock()), intent


async def test_committed_intent_survives_mirror_failure_and_worker_restart(
    isolated_engine,
):
    journal, intent = await journal_job(isolated_engine)
    journal.mirror.create.side_effect = TimeoutError("S3 unavailable")
    with pytest.raises(TimeoutError):
        await journal.create(intent)
    restarted = PostgresAllocationJournal(journal.sessions, AsyncMock())
    recovered = await restarted.lookup(intent.group_id, "agent")
    assert recovered.id == intent.id
    assert recovered.state == "intended"
    with pytest.raises(ValueError, match="already has"):
        await restarted.create(intent.model_copy(update={"id": uuid4()}))
    restarted.mirror.create.assert_not_awaited()
    intent.state, intent.instance_ids = "acquired", ["i-123"]
    intent.settled_at = datetime.now(UTC)
    await restarted.settle(intent)
    recovered = await restarted.lookup(intent.group_id, "agent")
    assert recovered.instance_ids == ["i-123"]
    assert recovered.settled_at == intent.settled_at
    assert [i.id async for i in restarted.intents()] == [intent.id]


async def test_competing_workers_cannot_allocate_the_same_execution(isolated_engine):
    journal, intent = await journal_job(isolated_engine)
    results = await asyncio.gather(
        journal.create(intent),
        journal.create(intent.model_copy(update={"id": uuid4()})),
        return_exceptions=True,
    )
    assert sum(r is None for r in results) == 1
    assert sum(isinstance(r, ValueError) for r in results) == 1
    journal.mirror.create.assert_awaited_once()


async def test_only_definite_shortfall_can_move_region_within_original_deadline(
    isolated_engine,
):
    journal, intent = await journal_job(isolated_engine)
    await journal.create(intent)
    intent.state, intent.settled_at = "partial", datetime.now(UTC)
    await journal.settle(intent)
    fallback = intent.model_copy(
        update={
            "id": uuid4(),
            "state": "intended",
            "settled_at": None,
            "region": "us-west-2",
        }
    )
    await journal.create(fallback)
    recovered = await journal.lookup(intent.group_id, "agent")
    assert recovered.id == fallback.id
    fallback.state, fallback.settled_at = "partial", datetime.now(UTC)
    await journal.settle(fallback)
    with pytest.raises(ValueError, match="already has"):
        await journal.create(
            fallback.model_copy(
                update={
                    "id": uuid4(),
                    "deadline": fallback.deadline + timedelta(seconds=30),
                }
            )
        )


async def test_grader_intent_is_written_while_the_poll_holds_the_job_row(
    isolated_engine,
):
    """PR 248 live run: `_poll_aws_jobs` holds the job row (FOR NO KEY UPDATE,
    the lock `JobService._poll_aws_jobs` takes) while the runner advances to
    the grader; the journal's FK inserts must not wait on it."""
    import sqlalchemy as sa

    journal, intent = await journal_job(isolated_engine)
    await journal.create(intent)
    grader = intent.model_copy(update={"id": uuid4(), "phase": "grader"})
    async with journal.sessions() as poll_session:
        await poll_session.execute(
            sa.select(JobSubmission)
            .where(JobSubmission.job_id == intent.group_id)
            .with_for_update(skip_locked=True, key_share=True)
        )
        await asyncio.wait_for(journal.create(grader), timeout=5)
    recovered = await journal.lookup(intent.group_id, "grader")
    assert recovered is not None and recovered.id == grader.id
