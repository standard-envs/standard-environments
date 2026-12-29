"""Draft deletion keeps evidence private after the revision links are removed."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    DraftRevision,
    DraftRevisionRun,
    JobSubmission,
    RunGroup,
    RunGroupTaskRevision,
    Task,
    TaskDraft,
    Trial,
)
from ge_api.services import draft_deletion as deletion
from ge_api.services import run_groups, run_visibility, runs, task_deletion, visibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OWNER = Principal(user_id="submitter", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="operator", role=Role.ADMIN)
MEMBER = Principal(user_id="peer", role=Role.LAB)


async def test_draft_blocker_batch_excludes_its_own_rows(monkeypatch):
    """A second draft using the published version still blocks this deletion."""
    draft_id = uuid4()
    task = Task(
        task_id=uuid4(), digest="sha256:" + "a" * 64, source_draft_revision_id=uuid4()
    )
    refs = [
        ref
        for ref in task_deletion._blocking_columns()
        if ref[0].name
        in {"task_drafts", "submissions", "gate_history", "draft_quality_check_runs"}
    ]
    monkeypatch.setattr(task_deletion, "_blocking_columns", lambda: refs)
    session = AsyncMock()
    session.scalar.return_value = 0
    mapping, counts = Mock(), Mock()
    mapping.mappings.return_value.one_or_none.return_value = {
        "task_id": task.task_id,
        "digest": task.digest,
        "source_draft_revision_id": task.source_draft_revision_id,
    }
    counts.one.return_value = (1, 0, 0, 0, False)
    session.execute.side_effect = [mapping, counts]

    assert await deletion._blockers(session, task, deletion._cleared(draft_id)) == [
        "task_drafts (1)"
    ]
    session.scalar.assert_not_awaited()
    _, batch = session.execute.await_args_list
    first, second, _, _, _ = batch.args[0].selected_columns
    for check in (first, second):
        assert any(
            part.compare(TaskDraft.draft_id != draft_id)
            for part in check.element.whereclause.clauses
        )


def _check_sibling_access(monkeypatch, group):
    """A member loses the group's job detail grant but keeps public runs and trials."""
    assert group.owner_only

    def sql(clause):
        """Compile one access rule with the Postgres boolean and JSON operators."""
        return str(clause.compile(dialect=postgresql.dialect()))

    # Isolate the organization grant on a job outside campaigns and benchmark shares.
    monkeypatch.setattr(visibility, "shared_job", lambda *args, **kwargs: sa.false())
    sibling = sa.select(sa.func.unnest(uuid_array([uuid4()])))
    detail = visibility.job_detail_granted_to(MEMBER, sibling, board=False)
    assert "run_groups.owner_only IS false" in sql(detail)
    assert sql(detail.clauses[-1]) == sql(
        visibility.organization_run(
            MEMBER,
            JobSubmission.job_id,
            candidate_job_ids=sibling,
        )
    )
    listed = run_visibility.job_visible_to(MEMBER)
    trial = visibility.trial_readable_to(MEMBER)
    assert any(
        sql(branch) == sql(run_visibility._public_task_runs())
        for branch in listed.clauses[-1].clauses
    )
    assert any(
        sql(branch) == sql(visibility.public_task_trial_clause().self_group())
        for branch in trial.clauses[-1].clauses
    )


@pytest.mark.parametrize("mixed", [False, True], ids=["draft-only", "mixed"])
async def test_final_delete_preserves_private_evidence(monkeypatch, mixed):
    """The last pin must not open the group or its purged evidence."""
    draft = TaskDraft(draft_id=uuid4(), contributor_id=OWNER.user_id)
    group = RunGroup(
        group_id=uuid4(),
        submitted_by=OWNER.user_id,
        custom_benchmark_id=uuid4(),
        selected_task_count=2 if mixed else 1,
        owner_only=False,
    )
    task_id = uuid4()
    config = {"agents": [{"name": "nop"}]}
    job = JobSubmission(
        job_id=uuid4(),
        task_id=task_id,
        kind="harbor_run",
        status=RunStatus.SUCCEEDED,
        submitted_by=OWNER.user_id,
        purged_at=datetime.now(UTC),
        harbor_job_config=config.copy(),
    )
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        task_id=task_id,
        submitted_by=OWNER.user_id,
        owner_only=False,
    )
    lone = JobSubmission(job_id=uuid4(), task_id=None, harbor_job_config={})
    session = AsyncMock()
    monkeypatch.setattr(deletion, "_uncount_reviews", AsyncMock())
    monkeypatch.setattr(deletion, "mark_removed", AsyncMock())
    revisions = sa.select(DraftRevision.revision_id).where(
        DraftRevision.draft_id == draft.draft_id
    )
    pins = sa.select(RunGroupTaskRevision.group_id).where(
        RunGroupTaskRevision.revision_id.in_(revisions)
    )
    bound = sa.select(DraftRevisionRun.job_id).where(
        DraftRevisionRun.revision_id.in_(revisions)
    )
    jobs = [job]
    if mixed:
        jobs.append(
            JobSubmission(
                job_id=uuid4(),
                task_id=task_id,
                retry_of_trial_id=trial.trial_id,
                submitted_by=OWNER.user_id,
                purged_at=job.purged_at,
                harbor_job_config={"owner_only": False},
            )
        )
    ids = [row.job_id for row in jobs]
    lineage = sa.select(JobSubmission.job_id).where(
        JobSubmission.job_id.in_([*ids, lone.job_id])
    )

    def descendants(seed):
        """Only the draft bindings seed the retry and regrade lookup."""
        assert seed.compare(bound)
        return lineage

    monkeypatch.setattr(deletion, "regrade_lineage", descendants)

    async def selected(statement):
        """Supply locked rows only for this draft's slots and job lineage."""
        model = statement.column_descriptions[0]["entity"]
        if model is RunGroup:
            assert statement.whereclause.compare(RunGroup.group_id.in_(pins))
            return [group]
        if model is JobSubmission:
            assert statement.whereclause.compare(JobSubmission.job_id.in_(lineage))
            return [*jobs, lone]
        assert model is Trial
        assert ids in statement.compile().params.values()
        return [trial]

    async def execute(statement):
        """The records must be private before either link is removed."""
        if isinstance(statement, sa.Delete) and statement.entity_description[
            "entity"
        ] in {
            RunGroupTaskRevision,
            DraftRevisionRun,
        }:
            assert group.owner_only and trial.owner_only
            assert all(visibility.private_job(row) for row in jobs)

    session.scalars.side_effect = selected
    session.execute.side_effect = execute
    await deletion._remove(session, draft, [])
    assert job.harbor_job_config == {**config, "owner_only": True}
    assert not visibility.private_job(lone)
    if mixed:
        _check_sibling_access(monkeypatch, group)
    for viewer, allowed in ((OWNER, True), (ADMIN, False)):
        assert run_groups.can_read_run_group(group, viewer) is allowed
        assert runs.viewer_owns(job, viewer) is allowed
        assert visibility.viewer_owns(trial, viewer) is allowed


@pytest.mark.parametrize("remaining", [True, False], ids=["kept", "conflict"])
async def test_final_recount_fences_launch_and_rolls_back_conflict(
    monkeypatch, remaining
):
    """A new binding must serialize with the recount, and failed removal rolls back."""
    session = AsyncMock()
    session.scalars.return_value = []
    draft = TaskDraft(draft_id=uuid4(), contributor_id=OWNER.user_id)
    monkeypatch.setattr(deletion, "_admit", AsyncMock(return_value=draft))
    monkeypatch.setattr(deletion, "lock_versions", AsyncMock())
    monkeypatch.setattr(deletion, "_live_gates", AsyncMock(return_value=0))
    monkeypatch.setattr(
        deletion,
        "delete_owned_runs",
        AsyncMock(return_value={"deleted_job_ids": [], "failed_job_ids": []}),
    )
    remove = AsyncMock(side_effect=IntegrityError("late write", {}, Exception()))
    monkeypatch.setattr(deletion, "_remove", remove)

    async def recount(db, draft_id):
        """A late launch can still appear until the revision foreign keys are locked."""
        assert any(
            isinstance(call.args[0], sa.Select)
            and call.args[0].whereclause is not None
            and call.args[0].whereclause.compare(DraftRevision.draft_id == draft_id)
            and "FOR UPDATE" in str(call.args[0])
            for call in db.execute.await_args_list
        )
        return [JobSubmission()] if remaining else []

    monkeypatch.setattr(deletion, "_open_jobs", recount)
    request = deletion.delete_draft(
        session,
        OWNER.user_id,
        draft.draft_id,
        "preview",
        live_relay_store=AsyncMock(),
        data_root=Path("."),
    )
    if remaining:
        result = await request
        assert (result.outcome, result.remaining) == ("kept", 1)
        remove.assert_not_awaited()
    else:
        with pytest.raises(deletion.DraftDeletionRefused, match="preview again"):
            await request
        session.rollback.assert_awaited_once()
