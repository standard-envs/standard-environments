"""#1227: while a writer holds a job or trial row, stored-score rows that point at it
can still be inserted, so a grade's projection and that writer both commit."""

import asyncio
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from committed_seed_support import committed_seed as _committed_seed
from custom_benchmark_rounds_api_support import OWNER
from sqlalchemy.exc import DBAPIError

from ge_api.db.tables import JobSubmission, ScoreRefreshQueue, Trial, TrialReward
from ge_api.services import jobs
from ge_core.adapters.factory import build_services
from ge_core.config import Settings
from ge_core.ports.identity import Principal, Role
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings


class _Probed(Exception):
    """Stops a regrade once its held trial row has been probed."""


async def _probe(factory, statement) -> None:
    """Run *statement* in its own transaction, waiting at most a second for a lock."""
    async with factory() as other, other.begin():
        await other.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
        await other.execute(statement)


async def test_regrade_trial_lock_admits_outcome_rows_and_holds_off_a_second_regrade(
    isolated_engine, monkeypatch
):
    """`trial_outcomes` can point at a trial a regrade holds; a second regrade waits."""
    factory, _benchmark, _job_id, trial_id = await _committed_seed(isolated_engine)
    key = Trial.trial_id == trial_id
    checks = 0

    async def may_grade(*_args) -> bool:
        """Admit the regrade; its third check runs with the trial row held."""
        nonlocal checks
        checks += 1
        if checks < 3:
            return True
        # The lock a foreign key to trials takes, as trial_outcomes inserts do.
        await _probe(
            factory,
            sa.select(Trial.trial_id)
            .where(key)
            .with_for_update(read=True, key_share=True),
        )
        with pytest.raises(DBAPIError, match="lock timeout"):
            await _probe(
                factory,
                sa.select(Trial.trial_id).where(key).with_for_update(key_share=True),
            )
        raise _Probed

    monkeypatch.setattr(jobs, "may_grade", may_grade)
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    with pytest.raises(_Probed):
        async with factory() as session, session.begin():
            await jobs.retry_grading_job(
                session,
                trial_id,
                meter=Mock(),
                principal=owner,
                storage=Mock(),
                may_spend_owner_keys=False,
            )
    assert checks == 3


async def _land_grade(factory, trial_id, backend: asyncio.Future[int]) -> None:
    """A grade in the job's family; its commit projects the family's stored scores."""
    async with factory() as writer, writer.begin():
        backend.set_result(await writer.scalar(sa.select(sa.func.pg_backend_pid())))
        await writer.execute(
            sa.update(TrialReward)
            .where(TrialReward.trial_id == trial_id)
            .values(value=0.75)
        )


async def _committed_or_waiting(factory, grade, backend: asyncio.Future[int]) -> None:
    """Return once *grade* has finished or its backend waits on a lock, within 10 s."""
    for _ in range(200):
        if grade.done():
            return
        if backend.done():
            async with factory() as probe:
                waiting = await probe.scalar(
                    sa.text(
                        "SELECT wait_event_type = 'Lock' FROM pg_stat_activity"
                        " WHERE pid = :pid"
                    ),
                    {"pid": backend.result()},
                )
            if waiting:
                return
        await asyncio.sleep(0.05)
    raise AssertionError("the grade neither committed nor waited on a lock")


async def test_worker_job_lock_and_a_family_grade_both_commit(isolated_engine):
    """The logged cycle: the worker holds job X, a grade's projection writes X's
    outcome, then the worker's runner-image write bumps the counter the grade holds."""
    factory, _benchmark, job_id, trial_id = await _committed_seed(isolated_engine)
    key = JobSubmission.job_id == job_id
    async with factory() as setup, setup.begin():
        await setup.execute(
            sa.update(JobSubmission).where(key).values(workflow_run_id="owner")
        )
    service = JobService(factory, build_services(Settings()), WorkerSettings())
    async with factory() as session, session.begin():
        row = await service._relock_owned(session, job_id, "owner")
        assert row is not None
        backend: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        grade = asyncio.create_task(_land_grade(factory, trial_id, backend))
        # Past this, the grade holds the counter and has committed or waits on job X.
        await _committed_or_waiting(factory, grade, backend)
        row.runner_image_workflow_id = "runner-image-build"
        row.runner_image_digest = "registry.test/ge/runner@sha256:" + "c" * 64
    await grade
    async with factory() as check:
        left = await check.scalar(
            sa.select(sa.func.count()).select_from(ScoreRefreshQueue)
        )
    assert left == 0, "a projection failed and left its family's queue rows"
