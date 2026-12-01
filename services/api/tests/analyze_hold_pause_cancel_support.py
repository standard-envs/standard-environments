"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from analyze_board_marks_support import _trialless_job
from test_run_ends import _slot

from ge_api.db.tables import (
    RunGroupJob,
)
from ge_core.ports.identity import Principal, Role


async def _job(session, run, task, status):
    """A job of *run* on *task* in *status*, with no trial yet."""
    job = await _trialless_job(session, task, status)
    ids = dict(group_id=run.group_id, task_id=task.task_id)
    session.add(RunGroupJob(**ids, job_id=job.job_id))
    await _slot(session, run, task, job)
    return job


def _submitter(run):
    """The principal who launched *run*, who may pause, resume and cancel it."""
    return Principal(user_id=run.submitted_by, role=Role.CONTRIBUTOR)
