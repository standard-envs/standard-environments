"""Saving a trial's metrics holds its job against a purge, not against other writers."""

import pytest
import sqlalchemy as sa
from committed_seed_support import committed_seed as _committed_seed
from custom_benchmark_rounds_api_support import OWNER
from sqlalchemy.exc import DBAPIError

from ge_api.db.tables import JobSubmission
from ge_api.services.trace_metrics import authorized_trial, finished_trial
from ge_core.ports.identity import Principal, Role


async def test_metrics_lock_admits_foreign_key_checks_and_holds_off_a_purge(
    isolated_engine,
):
    """An outcome row for the job can be written while a save holds its job row."""
    factory, _benchmark, job_id, trial_id = await _committed_seed(isolated_engine)
    async with factory() as saver, saver.begin():
        assert await finished_trial(saver, trial_id, lock=True) is not None
        # The lock a foreign key to job_submissions takes, as job_outcomes inserts do.
        async with factory() as outcome, outcome.begin():
            await outcome.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
            await outcome.execute(
                sa.select(JobSubmission.job_id)
                .where(JobSubmission.job_id == job_id)
                .with_for_update(read=True, key_share=True)
            )
        # Raised out of the block, so the aborted transaction rolls back instead of
        # committing, which would run the score projection on it.
        with pytest.raises(DBAPIError, match="lock timeout"):
            async with factory() as purge, purge.begin():
                await purge.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
                await purge.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == job_id)
                    .values(purged_at=sa.func.now())
                )


async def test_display_retries_still_hold_the_job_exclusively(isolated_engine):
    """Two display retries for one trial queue behind each other on the job row."""
    factory, _benchmark, job_id, trial_id = await _committed_seed(isolated_engine)
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    async with factory() as first, first.begin():
        assert await authorized_trial(first, owner, trial_id, lock=True) is not None
        with pytest.raises(DBAPIError, match="lock timeout"):
            async with factory() as second, second.begin():
                await second.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
                await second.execute(
                    sa.select(JobSubmission.job_id)
                    .where(JobSubmission.job_id == job_id)
                    .with_for_update(read=True)
                )
