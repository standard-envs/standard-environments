"""SN-U10: a remote runner's handle is a `runner_handles` row every replica reads."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import JobSubmission
from ge_api.services.runner_handles import PostgresHandleStore
from ge_core.ports.runner import RunStatus
from ge_core.ports.runner_state import HandleStore


async def test_a_saved_handle_is_read_back_and_replaced(isolated_engine) -> None:
    """A saved handle is read back and replaced."""
    store = PostgresHandleStore(async_sessionmaker(isolated_engine))
    job_id = uuid4()
    assert isinstance(store, HandleStore)
    assert await store.load(job_id) is None

    await store.save(job_id, "gcpbatch", '{"phase": "agent"}')
    await store.save(job_id, "gcpbatch", '{"phase": "grader"}')

    assert await store.load(job_id) == '{"phase": "grader"}'


async def test_a_save_never_waits_on_the_job_row_its_caller_holds(
    isolated_engine,
) -> None:
    """The worker holds the job row `FOR UPDATE` while the runner saves; the
    save commits in its own transaction without waiting on that lock."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    job_id = uuid4()
    async with sessions() as session, session.begin():
        session.add(
            JobSubmission(
                job_id=job_id,
                env=[],
                credentials=[],
                kind="harbor_run",
                status=RunStatus.RUNNING,
                environment="gcpbatch",
                harbor_job_config={},
            )
        )
    store = PostgresHandleStore(sessions)

    async with sessions() as worker, worker.begin():
        await worker.execute(
            sa.select(JobSubmission.job_id)
            .where(JobSubmission.job_id == job_id)
            .with_for_update()
        )
        await asyncio.wait_for(store.save(job_id, "gcpbatch", "{}"), timeout=5)

    assert await store.load(job_id) == "{}"
