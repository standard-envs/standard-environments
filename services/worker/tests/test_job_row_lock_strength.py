"""#1227: the worker's job-row locks let a stored score's foreign key check through."""

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_runner_selected_policy import worker

from ge_api.db.tables import JobSubmission
from ge_core.runner_images import RunnerImageRequest
from ge_worker import store


async def _probe(factory, statement) -> None:
    """Run *statement* in its own transaction, waiting at most a second for a lock."""
    async with factory() as other, other.begin():
        await other.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
        await other.execute(statement)


@pytest.mark.parametrize("hold", ["relock_owned", "require_launch_owner"])
async def test_worker_job_lock_admits_foreign_keys_and_holds_off_writers(engine, hold):
    """A `job_outcomes` row can point at a job the worker holds; writers still wait."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    async with factory() as session:
        service, _runner = worker(session, request, request.repository + ":main")
        job = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
        job.workflow_run_id = "owner"
        await session.commit()
        key = JobSubmission.job_id == job.job_id
        try:
            if hold == "relock_owned":
                assert await service._relock_owned(session, job.job_id, "owner")
            else:
                await service._require_launch_owner(session, job, "owner", lock=True)
            # The lock a job_outcomes insert's foreign key check takes on its job.
            await _probe(
                factory,
                sa.select(JobSubmission.job_id)
                .where(key)
                .with_for_update(read=True, key_share=True),
            )
            with pytest.raises(DBAPIError, match="lock timeout"):
                await _probe(
                    factory,
                    sa.update(JobSubmission)
                    .where(key)
                    .values(cancel_requested_at=sa.func.now()),
                )
        finally:
            await session.rollback()
            async with factory() as cleanup:
                await cleanup.execute(sa.delete(JobSubmission).where(key))
                await cleanup.commit()
