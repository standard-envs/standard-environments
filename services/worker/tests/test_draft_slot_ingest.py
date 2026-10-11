"""A run-group child that runs a draft revision in a member's slot ingests its
trials under that member's task id, as `routers/run_groups.py` launches it."""

from __future__ import annotations

import hashlib
from uuid import uuid4

import sqlalchemy as sa
from harbor_fixtures import job_result, trial_result
from test_durability import FakeRunner, make_service, worker_settings  # noqa: F401

from ge_api.db.tables import DraftRevision, DraftRevisionRun, Task, TaskDraft, Trial
from ge_core.models.review import ReviewState
from ge_core.ports.runner import RunStatus
from ge_worker.testing import launch_next

OWNER = "dev-contributor"


def _digest(seed: str) -> str:
    """A well-formed sha256 digest derived from `seed`."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def test_a_slot_draft_runs_trials_land_under_the_member_task(
    session,
    users,
    worker_settings,  # noqa: F811
) -> None:
    """The draft's Harbor digest names no task, so only the job's slot can."""
    runner = FakeRunner(result=job_result([trial_result()]))
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by=OWNER)
    job = await launch_next(service, session)
    assert job is not None
    task = Task(
        org=OWNER,
        name=f"t-{uuid4().hex[:6]}",
        version=1,
        digest=_digest(f"task-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=OWNER,
        title="Member",
        state=ReviewState.ACCEPTED,
    )
    session.add(task)
    await session.flush()
    draft_id, revision_id = uuid4(), uuid4()
    session.add_all(
        [
            TaskDraft(
                draft_id=draft_id,
                contributor_id=OWNER,
                org=task.org,
                name=task.name,
                base_task_id=task.task_id,
                current_revision_id=revision_id,
            ),
            DraftRevision(
                revision_id=revision_id,
                draft_id=draft_id,
                parent_revision_id=None,
                sequence=1,
                manifest_digest=_digest(f"draft-archive-{uuid4()}"),
                harbor_digest=_digest(f"draft-{uuid4()}"),
                created_by=OWNER,
            ),
        ]
    )
    await session.flush()
    revision = await session.get(DraftRevision, revision_id)
    assert revision is not None
    job.task_id = task.task_id
    session.add(
        DraftRevisionRun(
            job_id=job.job_id, revision_id=revision_id, digest=revision.harbor_digest
        )
    )
    await session.flush()
    runner.status_value = RunStatus.SUCCEEDED

    await service.poll(session, job)

    stamped = (
        await session.scalars(
            sa.select(Trial.task_id).where(Trial.job_id == job.job_id)
        )
    ).all()
    assert stamped == [task.task_id]
