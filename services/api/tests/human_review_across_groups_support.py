"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from datetime import timedelta
from uuid import uuid4

import sqlalchemy as sa
from benchmark_sharing_custom_run_access_support import _custom
from human_reviews_support import (
    DESCRIPTOR,
    EDITOR,
    OWNER,
    _benchmark,
    _launch,
    _stub_preparation,
)

from ge_api.db.tables import (
    DraftRevision,
    RunGroup,
    RunGroupJob,
    RunGroupTask,
    RunGroupTaskRevision,
    TaskDraft,
    Trial,
)
from ge_api.db.tables.run_groups import (
    RunGroupReviewEvent,
)
from ge_api.services.human_review_bindings import executed_review_snapshot
from ge_api.testing import as_user


async def _groups(client, session, monkeypatch, bundle_storage, api_app, *agents):
    """Launch one single-model group per agent on one review-declared benchmark."""
    benchmark, task, body = await _benchmark(session)
    _stub_preparation(monkeypatch, bundle_storage, api_app)
    launched = [await _launch(client, session, body, [agent]) for agent in agents]
    return benchmark, task, body, [group_id for group_id, _rows in launched]


async def _run_reviews(client, session, group_ids):
    """Open each group's graded run's review entry, as its runs' menu does."""
    reads = []
    for group_id in group_ids:
        job_id = await session.scalar(
            sa.select(RunGroupJob.job_id).where(RunGroupJob.group_id == group_id)
        )
        reply = await client.get(f"/runs/{job_id}/human-review", headers=as_user(OWNER))
        assert reply.status_code == 200, reply.text
        reads.append(reply.json())
    return reads


async def _revision(session, group_id):
    """Read the group's review event counter."""
    return await session.scalar(
        sa.select(RunGroupReviewEvent.revision).where(
            RunGroupReviewEvent.group_id == group_id
        )
    )


async def _draft(session, task):
    """The task's draft at two revisions, as authoring writes it: revision 1 reuses
    the task's own digest, and an edit's revision 2 derives a new one."""
    draft_id = uuid4()
    manifest = task.archive_digest or f"sha256:{uuid4().hex * 2}"
    first, second = (
        DraftRevision(
            revision_id=uuid4(),
            draft_id=draft_id,
            sequence=sequence,
            manifest_digest=manifest if sequence == 1 else f"sha256:{uuid4().hex * 2}",
            harbor_digest=task.digest if sequence == 1 else f"sha256:{uuid4().hex * 2}",
            created_by=OWNER,
        )
        for sequence in (1, 2)
    )
    second.parent_revision_id = first.revision_id
    draft = TaskDraft(
        draft_id=draft_id,
        contributor_id=OWNER,
        org=task.org,
        name=task.name,
        base_task_id=task.task_id,
        current_revision_id=second.revision_id,
    )
    session.add_all([draft, first, second])
    await session.flush()
    return first, second


async def _as_draft(session, group_id, task, rows, revision, *, later_than=None):
    """Make a launched group run *revision*, as a draft launch records it: the revision
    row, its digest in the group's review snapshot, and trials of that digest."""
    session.add(
        RunGroupTaskRevision(
            group_id=group_id,
            task_id=task.task_id,
            draft_id=revision.draft_id,
            revision_id=revision.revision_id,
            revision_digest=revision.harbor_digest,
            manifest_digest=revision.manifest_digest,
        )
    )
    row = await session.scalar(
        sa.select(RunGroupTask).where(
            RunGroupTask.group_id == group_id, RunGroupTask.task_id == task.task_id
        )
    )
    row.review_snapshot = executed_review_snapshot(
        row.review_snapshot, revision.harbor_digest
    )
    await session.execute(
        sa.update(Trial)
        .where(Trial.job_id.in_({current.job_id for _, current, _ in rows}))
        .values(task_digest=revision.harbor_digest)
    )
    if later_than is not None:
        # One test transaction stamps every launch at one now(); production does not.
        group = await session.get(RunGroup, group_id)
        group.created_at = later_than + timedelta(minutes=5)
    await session.commit()


async def _version_pair(session, monkeypatch, bundle_storage, api_app):
    """Versions 1 and 2 of one review-declared task on one benchmark: version 1
    captured the older `group_by` spelling, version 2 leaves the field out."""
    _, (first, second), body = await _custom(session, EDITOR, count=2)
    second.name, second.version = first.name, 2
    current = {key: value for key, value in DESCRIPTOR.items() if key != "group_by"}
    first.review_metadata = {"metadata": {"human_review": DESCRIPTOR}}
    second.review_metadata = {"metadata": {"human_review": current}}
    await session.commit()
    _stub_preparation(monkeypatch, bundle_storage, api_app)
    return first, second, body


async def _versions(client, session, monkeypatch, bundle_storage, api_app):
    """Versions 1 and 2 of one review-declared task, each run by its own group."""
    first, second, body = await _version_pair(
        session, monkeypatch, bundle_storage, api_app
    )
    groups = []
    for task, agent in ((first, "nop"), (second, "oracle")):
        selection = {"mode": "subset", "task_ids": [str(task.task_id)]}
        group_id, _rows = await _launch(
            client, session, dict(body, selection=selection), [agent]
        )
        groups.append(group_id)
    return first.task_id, second.task_id, groups
