"""A committed benchmark with one scored trial, for tests that race transactions."""

from custom_benchmark_leaderboard_support import _launch
from custom_benchmark_rounds_api_support import OWNER, _benchmark, _trial
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import User
from ge_api.testing import drain_score_queue
from ge_core.ports.identity import Role


async def committed_seed(engine):
    """Seed a physical migrated database whose transactions can genuinely race."""
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    async with factory() as session, session.begin():
        session.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await session.flush()
        benchmark, tasks = await _benchmark(session, 1)
        group = await _launch(session, benchmark, tasks, tasks)
        job, trial = await _trial(session, group, tasks[0], reward=0.25)
        await drain_score_queue(session)
        return factory, benchmark.benchmark_id, job.job_id, trial.trial_id
