"""Saving a trial's metrics holds its job against a purge, not against other writers."""

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from test_comparison_lifecycle import _committed_seed

from ge_api.db.tables import JobSubmission
from ge_api.services.trace_metrics import finished_trial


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
        async with factory() as purge, purge.begin():
            await purge.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                await purge.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == job_id)
                    .values(purged_at=sa.func.now())
                )
