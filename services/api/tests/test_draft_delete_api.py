"""Deleting a draft with everything that only exists because of it (2026-10-12 plan).

Drafts, revisions and draft runs are written as `test_run_groups_drafts` writes them
(revision 1 reuses the task's manifest, revision 2 derives from it), and gate records as
`test_draft_gate_schema` inserts them, the shapes the gate and launch paths write."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
import test_custom_benchmark_rounds_api as rounds
import test_draft_gate_schema as gates
import test_draft_review_submission as submissions
import test_run_groups_drafts as drafts

from ge_api.db.tables import (
    AnalyzeJudgeStats,
    Contributor,
    CustomBenchmark,
    CustomBenchmarkTask,
    DraftQualityCheckRun,
    DraftRevision,
    DraftRevisionGateResult,
    DraftRevisionRun,
    GateHistory,
    GateHistoryRung,
    GateHistoryTrial,
    Job,
    JobSubmission,
    Review,
    Submission,
    Task,
    TaskDraft,
    Trial,
    ValidityGateRun,
)
from ge_api.services import draft_deletion, owned_run_deletion, review
from ge_api.services.analyze_parts import marks_of
from ge_api.services.task_deletion import Removed, mark_removed, remove_version
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewDecision, ReviewState
from ge_core.models.task import GateOutcome, GateRung, TaskVisibility
from ge_core.models.user import ContributorStatus
from ge_core.ports.runner import RunStatus

OWNER = drafts.OWNER
STRANGER = rounds.STRANGER


@pytest.fixture(autouse=True)
def no_files(monkeypatch):
    """Bucket and local cleanup stay hermetic; the database lifecycle is real."""

    async def nothing(*args):
        """Report no objects removed."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", nothing)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", nothing)


async def _draft(session, bundle_storage) -> tuple[Task, DraftRevision]:
    """An owner's task and its draft at revision 2 with an edited instruction."""
    _, tasks = await drafts._benchmark(session, bundle_storage, count=1)
    revision = await drafts._draft(
        session, bundle_storage, tasks[0], {"instruction.md": b"Edited.\n"}
    )
    return tasks[0], revision


async def _draft_run(
    session, task: Task, revision: DraftRevision, *, status=RunStatus.SUCCEEDED
) -> JobSubmission:
    """A harbor run of the revision, as `jobs.py` binds a draft run to its bytes."""
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=task.task_id,
        status=status,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add(Job(job_id=job.job_id, n_total_trials=1, harbor_payload={}))
    session.add(
        DraftRevisionRun(
            job_id=job.job_id,
            revision_id=revision.revision_id,
            digest=revision.harbor_digest,
        )
    )
    await session.commit()
    return job


async def _preview(client, draft_id, user: str = OWNER):
    """POST the delete preview as `user`."""
    return await client.post(
        f"/drafts/{draft_id}/delete/preview", headers=as_user(user)
    )


async def _confirm(client, draft_id, token: str, user: str = OWNER):
    """POST the delete confirmation as `user`."""
    return await client.post(
        f"/drafts/{draft_id}/delete",
        json={"preview_token": token},
        headers=as_user(user),
    )


async def _gone(session, model, where) -> bool:
    """Whether no row matches, read past this session's cached rows."""
    row = await session.scalar(
        sa.select(model).where(where).execution_options(populate_existing=True)
    )
    return row is None


async def test_the_owner_deletes_a_draft_with_its_revisions_and_runs(
    client, session, users, bundle_storage
) -> None:
    """The finished run goes, then the draft and both revisions; its base task stays."""
    task, revision = await _draft(session, bundle_storage)
    job = await _draft_run(session, task, revision)

    preview = await _preview(client, revision.draft_id)
    assert preview.status_code == 200, preview.text
    assert preview.json()["deletable"] == 1
    assert preview.json()["revisions"] == 2
    confirm = await _confirm(client, revision.draft_id, preview.json()["preview_token"])

    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["outcome"] == "deleted"
    assert confirm.json()["deleted_job_ids"] == [str(job.job_id)]
    assert await _gone(session, TaskDraft, TaskDraft.draft_id == revision.draft_id)
    assert await _gone(
        session, DraftRevision, DraftRevision.draft_id == revision.draft_id
    )
    assert await _gone(session, DraftRevisionRun, DraftRevisionRun.job_id == job.job_id)
    assert not await _gone(session, Task, Task.task_id == task.task_id)


async def test_a_run_still_going_keeps_the_draft_for_a_later_delete(
    client, session, users, bundle_storage
) -> None:
    """A queued run is counted as still running; the draft stays until it is gone."""
    task, revision = await _draft(session, bundle_storage)
    await _draft_run(session, task, revision, status=RunStatus.PENDING)

    preview = await _preview(client, revision.draft_id)
    assert preview.json()["still_running"] == 1
    confirm = await _confirm(client, revision.draft_id, preview.json()["preview_token"])

    assert confirm.json() | {"deleted_job_ids": []} == {
        "deleted_job_ids": [],
        "failed_job_ids": [],
        "remaining": 1,
        "outcome": "kept",
    }
    assert not await _gone(session, TaskDraft, TaskDraft.draft_id == revision.draft_id)


async def test_someone_elses_draft_is_not_found(
    client, session, users, bundle_storage
) -> None:
    """Another user cannot preview the delete of a draft they do not own."""
    _, revision = await _draft(session, bundle_storage)

    assert (await _preview(client, revision.draft_id, STRANGER)).status_code == 404


async def test_a_submission_in_review_holds_the_draft_and_a_rejected_one_goes(
    client, session, users, bundle_storage
) -> None:
    """Q2: an open submission refuses the delete; a rejected one is deleted with it."""
    _, revision = await _draft(session, bundle_storage)
    submission = Submission(
        draft_revision_id=revision.revision_id,
        contributor_id=OWNER,
        state=ReviewState.SUBMITTED,
    )
    session.add(submission)
    await session.commit()

    refused = await _preview(client, revision.draft_id)
    assert refused.status_code == 409
    assert "in review" in refused.json()["detail"]

    submission.state = ReviewState.REJECTED
    session.add(
        Review(
            submission_id=submission.submission_id,
            reviewer_id=users["reviewer"],
            decision=ReviewDecision.REJECT,
        )
    )
    contributor = await _contributor(session, rejected=2)
    await session.commit()
    preview = await _preview(client, revision.draft_id)
    confirm = await _confirm(client, revision.draft_id, preview.json()["preview_token"])
    assert confirm.json()["outcome"] == "deleted", confirm.text
    assert await _gone(
        session, Submission, Submission.submission_id == submission.submission_id
    )
    await session.refresh(contributor)
    assert contributor.rejected_task_count == 1


async def _contributor(session, *, accepted: int = 0, rejected: int = 0) -> Contributor:
    """The owner's contributor row with the counts the review flow would have left."""
    contributor = await session.get(Contributor, OWNER) or Contributor(
        user_id=OWNER, handle=f"h-{uuid4().hex[:8]}"
    )
    contributor.accepted_task_count = accepted
    contributor.rejected_task_count = rejected
    contributor.status = ContributorStatus.ACTIVE
    session.add(contributor)
    return contributor


async def test_an_accepted_private_draft_goes_with_its_submission_and_reviews(
    client, session, users, bundle_storage
) -> None:
    """An accepted submission whose version stayed private goes with its draft, its
    reviews and that version; only a non-private version holds the draft."""
    _, revision = await _draft(session, bundle_storage)
    published = await gates._promoted_task(session, revision)
    published.org, published.contributor_id = OWNER, OWNER
    submission = Submission(
        draft_revision_id=revision.revision_id,
        contributor_id=OWNER,
        state=ReviewState.ACCEPTED,
        assigned_reviewer_id=users["reviewer"],
    )
    session.add(submission)
    await session.flush()
    review = Review(
        submission_id=submission.submission_id,
        reviewer_id=users["reviewer"],
        decision=ReviewDecision.APPROVE,
    )
    session.add(review)
    # As the review flow left it: this acceptance plus one from another task, which
    # the delete must leave counted; the contributor was promoted.
    contributor = await _contributor(session, accepted=2)
    await session.commit()

    preview = await _preview(client, revision.draft_id)
    assert preview.status_code == 200, preview.text
    confirm = await _confirm(client, revision.draft_id, preview.json()["preview_token"])

    assert confirm.json()["outcome"] == "deleted", confirm.text
    assert await _gone(
        session, Submission, Submission.submission_id == submission.submission_id
    )
    assert await _gone(session, Review, Review.review_id == review.review_id)
    assert await _gone(session, Task, Task.task_id == published.task_id)
    assert await _gone(session, TaskDraft, TaskDraft.draft_id == revision.draft_id)
    # Review (PR 909): the deleted acceptance leaves the counts; status stays.
    await session.refresh(contributor)
    assert contributor.accepted_task_count == 1
    assert contributor.status is ContributorStatus.ACTIVE


async def test_a_private_version_published_from_the_draft_goes_with_it(
    client, session, users, bundle_storage
) -> None:
    """Q1: a private version promoted from a revision is deleted with the draft."""
    _, revision = await _draft(session, bundle_storage)
    published = await gates._promoted_task(session, revision)
    published.org, published.contributor_id = OWNER, OWNER
    await session.commit()

    preview = await _preview(client, revision.draft_id)
    assert preview.status_code == 200, preview.text
    assert preview.json()["published_versions"] == [
        f"{OWNER}/{published.name} v{published.version}"
    ]
    # Review (PR 895): the ids let the page drop these versions from a run selection.
    assert preview.json()["published_task_ids"] == [str(published.task_id)]
    confirm = await _confirm(client, revision.draft_id, preview.json()["preview_token"])

    assert confirm.json()["outcome"] == "deleted", confirm.text
    assert await _gone(session, Task, Task.task_id == published.task_id)


async def test_a_shared_version_published_from_the_draft_refuses_the_delete(
    client, session, users, bundle_storage
) -> None:
    """Q1: a non-private published version is someone else's to read, so it refuses."""
    _, revision = await _draft(session, bundle_storage)
    published = await gates._promoted_task(session, revision)
    published.contributor_id = OWNER
    published.visibility = TaskVisibility.SHARED
    await session.commit()

    refused = await _preview(client, revision.draft_id)

    assert refused.status_code == 409
    assert "shared" in refused.json()["detail"]


async def test_an_accepted_shared_version_still_refuses_and_keeps_its_review(
    client, session, users, bundle_storage
) -> None:
    """Acceptance never lifts the visibility refusal: a non-private version and its
    accepted review stay, and so does the draft."""
    _, revision = await _draft(session, bundle_storage)
    published = await gates._promoted_task(session, revision)
    published.contributor_id = OWNER
    published.visibility = TaskVisibility.SHARED
    submission = Submission(
        draft_revision_id=revision.revision_id,
        contributor_id=OWNER,
        state=ReviewState.ACCEPTED,
        assigned_reviewer_id=users["reviewer"],
    )
    session.add(submission)
    await session.flush()
    review = Review(
        submission_id=submission.submission_id,
        reviewer_id=users["reviewer"],
        decision=ReviewDecision.APPROVE,
    )
    session.add(review)
    await session.commit()

    refused = await _preview(client, revision.draft_id)

    assert refused.status_code == 409
    assert "shared" in refused.json()["detail"]
    for table, match in (
        (Task, Task.task_id == published.task_id),
        (Submission, Submission.submission_id == submission.submission_id),
        (Review, Review.review_id == review.review_id),
        (TaskDraft, TaskDraft.draft_id == revision.draft_id),
    ):
        assert not await _gone(session, table, match)


async def test_the_drafts_gate_history_goes_with_it(
    client, session, users, bundle_storage
) -> None:
    """The revision's append-only gate records go, inside the draft delete only."""
    _, revision = await _draft(session, bundle_storage)
    job = await gates._job(session)
    job.status = RunStatus.SUCCEEDED
    await gates._insert_run(
        session,
        job_id=job.job_id,
        digest=revision.harbor_digest,
        revision_id=revision.revision_id,
    )
    history_id = await gates._insert_history(
        session, digest=revision.harbor_digest, revision_id=revision.revision_id
    )
    await gates._insert_rung(session, history_id=history_id, job_id=job.job_id)
    await session.commit()

    preview = await _preview(client, revision.draft_id)
    confirm = await _confirm(client, revision.draft_id, preview.json()["preview_token"])

    assert confirm.json()["outcome"] == "deleted", confirm.text
    assert await _gone(session, GateHistory, GateHistory.history_id == history_id)
    assert await _gone(session, ValidityGateRun, ValidityGateRun.job_id == job.job_id)


async def test_revisions_stay_append_only_outside_a_draft_delete(
    session, users, bundle_storage
) -> None:
    """The migration opens DELETE to the draft delete's transaction alone."""
    _, revision = await _draft(session, bundle_storage)

    with pytest.raises(Exception, match="append-only"):
        await session.execute(
            sa.delete(DraftRevision).where(
                DraftRevision.revision_id == revision.revision_id
            )
        )
    await session.rollback()


async def _gated(
    session,
    revision: DraftRevision,
    *,
    quality_status=RunStatus.SUCCEEDED,
    oracle_status=RunStatus.SUCCEEDED,
):
    """A passed gate (with an oracle rung and its trial) and a sealed quality check, in
    `test_draft_review_submission`'s shape; returns the quality job, history trial."""
    digest = revision.harbor_digest
    history = GateHistory(
        digest=digest,
        draft_revision_id=revision.revision_id,
        checked_at=datetime.now(UTC),
        outcome=GateOutcome.PASSING,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        n_rungs=2,
    )
    oracle = JobSubmission(harbor_job_config={}, status=oracle_status)
    quality = JobSubmission(harbor_job_config={}, status=quality_status)
    session.add_all([history, oracle, quality])
    await session.flush()
    session.add(
        ValidityGateRun(
            job_id=oracle.job_id,
            draft_revision_id=revision.revision_id,
            digest=digest,
            rung=GateRung.ORACLE,
        )
    )
    await session.flush()
    session.add(Job(job_id=oracle.job_id, n_total_trials=1, harbor_payload={}))
    rung = GateHistoryRung(
        history_id=history.history_id,
        rung=GateRung.ORACLE,
        job_id=oracle.job_id,
        reward=1.0,
        exceptions=0,
        n_trials=1,
    )
    trial = Trial(
        trial_id=uuid4(),
        job_id=oracle.job_id,
        trial_name="gate-oracle__1",
        task_name=f"{revision.draft_id}",
        task_digest=digest,
        agent_name="oracle",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add_all([rung, trial])
    await session.flush()
    history_trial = GateHistoryTrial(
        history_rung_id=rung.history_rung_id, trial_id=trial.trial_id
    )
    session.add(history_trial)
    await session.flush()
    session.add(
        DraftQualityCheckRun(
            job_id=quality.job_id,
            revision_id=revision.revision_id,
            digest=digest,
            predecessor_oracle_job_id=oracle.job_id,
            harbor_version="fixture",
            agent="fixture",
            model="fixture",
            rubric_digest=digest,
            prompt_digest=digest,
            output_digest=digest,
            evidence_history_id=history.history_id,
            result_recorded_at=datetime.now(UTC),
        )
    )
    await session.flush()
    session.add(
        DraftRevisionGateResult(
            revision_id=revision.revision_id,
            digest=digest,
            nop_reward=0.0,
            oracle_reward=1.0,
            canary_present=True,
            schema_valid=True,
            quality_check_passed=True,
            quality_check_job_id=quality.job_id,
            evidence_history_id=history.history_id,
            checked_at=datetime.now(UTC),
        )
    )
    await session.commit()
    return quality, history_trial


async def test_a_sealed_quality_check_goes_with_the_draft(
    client, session, users, bundle_storage
) -> None:
    """Review: the sealed quality run's own trigger refused the delete with a 500."""
    _, revision = await _draft(session, bundle_storage)
    quality, history_trial = await _gated(session, revision)

    preview = await _preview(client, revision.draft_id)
    confirm = await _confirm(client, revision.draft_id, preview.json()["preview_token"])

    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["outcome"] == "deleted"
    assert await _gone(
        session, DraftQualityCheckRun, DraftQualityCheckRun.job_id == quality.job_id
    )
    # Review (PR 892): the gate's per-trial diagnostics go too, child before parent.
    assert await _gone(
        session,
        GateHistoryTrial,
        GateHistoryTrial.history_rung_id == history_trial.history_rung_id,
    )


@pytest.mark.parametrize("live", ["quality_status", "oracle_status"])
async def test_a_running_quality_check_keeps_the_draft_like_a_running_run(
    client, session, users, bundle_storage, live
) -> None:
    """Review: a live gate or quality check counts as still running and keeps the
    draft, no refusal; PR 892 adds the validity gate's own arm."""
    _, revision = await _draft(session, bundle_storage)
    await _gated(session, revision, **{live: RunStatus.RUNNING})

    preview = await _preview(client, revision.draft_id)
    assert preview.status_code == 200, preview.text
    assert preview.json()["still_running"] == 1
    confirm = await _confirm(client, revision.draft_id, preview.json()["preview_token"])

    assert confirm.json()["outcome"] == "kept"
    assert confirm.json()["remaining"] == 1


async def test_a_published_run_that_also_ran_another_task_refuses(
    client, session, users, bundle_storage
) -> None:
    """Review: run deletion purges whole jobs; one with another task's trial refuses."""
    base, revision = await _draft(session, bundle_storage)
    published = await gates._promoted_task(session, revision)
    published.org, published.contributor_id = OWNER, OWNER
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add(Job(job_id=job.job_id, n_total_trials=2, harbor_payload={}))
    await session.flush()
    for task in (published, base):
        session.add(
            Trial(
                trial_id=uuid4(),
                job_id=job.job_id,
                trial_name=f"trial-{uuid4().hex[:8]}",
                task_id=task.task_id,
                task_name=task.name,
                task_digest=task.digest,
                agent_name="codex",
                submitted_by=OWNER,
                credential_source=CredentialSource.UNKNOWN,
            )
        )
    await session.commit()

    refused = await _preview(client, revision.draft_id)

    assert refused.status_code == 409
    assert "also ran other tasks" in refused.json()["detail"]


@pytest.mark.parametrize("table", ["gate_history", "gate_history_rungs"])
async def test_gate_history_stays_append_only_outside_a_draft_delete(
    session, users, bundle_storage, table
) -> None:
    """Review: the migration opens gate history DELETE to the draft delete alone."""
    _, revision = await _draft(session, bundle_storage)
    job = await gates._job(session)
    await gates._insert_run(
        session,
        job_id=job.job_id,
        digest=revision.harbor_digest,
        revision_id=revision.revision_id,
    )
    history_id = await gates._insert_history(
        session, digest=revision.harbor_digest, revision_id=revision.revision_id
    )
    await gates._insert_rung(session, history_id=history_id, job_id=job.job_id)
    await session.commit()

    with pytest.raises(Exception, match="append-only"):
        await session.execute(
            sa.text(f"DELETE FROM {table} WHERE history_id = :history_id"),
            {"history_id": history_id},
        )
    await session.rollback()


async def test_revisions_still_refuse_an_update(session, users, bundle_storage) -> None:
    """Review: UPDATE stays refused on revisions, inside a draft delete or not."""
    _, revision = await _draft(session, bundle_storage)
    await session.execute(sa.text("SELECT set_config('ge.draft_delete', 'on', true)"))

    with pytest.raises(Exception, match="append-only"):
        await session.execute(
            sa.update(DraftRevision)
            .where(DraftRevision.revision_id == revision.revision_id)
            .values(sequence=9)
        )
    await session.rollback()


async def _published_private(session, revision: DraftRevision) -> Task:
    """A private version published from *revision*, owned by the draft's owner."""
    published = await gates._promoted_task(session, revision)
    published.org, published.contributor_id = OWNER, OWNER
    await session.commit()
    return published


async def _later_revision(session, revision: DraftRevision) -> DraftRevision:
    """The draft's next revision, under digests no task carries yet."""
    later = DraftRevision(
        revision_id=uuid4(),
        draft_id=revision.draft_id,
        parent_revision_id=revision.revision_id,
        sequence=revision.sequence + 1,
        manifest_digest=rounds._digest(f"manifest-{uuid4()}"),
        harbor_digest=rounds._digest(f"harbor-{uuid4()}"),
        created_by=OWNER,
    )
    session.add(later)
    await session.flush()
    return later


async def _holding(session, task: Task) -> CustomBenchmark:
    """An owner's benchmark whose one member is *task*, with its judge board."""
    benchmark = CustomBenchmark(
        owner_id=OWNER,
        name=f"holds-{uuid4().hex}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    session.add(
        AnalyzeJudgeStats(
            benchmark_id=benchmark.benchmark_id, trial_ids=[], run_group_ids=[]
        )
    )
    await session.flush()
    return benchmark


async def test_a_delete_marks_the_benchmarks_of_every_published_version_once(
    client, session, users, bundle_storage
) -> None:
    """The confirm removes both versions, then marks once, so the second one's queued
    row never asks for its family lock after the first's marks."""
    _, revision = await _draft(session, bundle_storage)
    first = await _published_private(session, revision)
    second = await _published_private(session, await _later_revision(session, revision))
    benchmarks = [await _holding(session, first), await _holding(session, second)]
    await session.commit()
    preview = await _preview(client, revision.draft_id)
    assert preview.status_code == 200, preview.text

    confirm = await _confirm(client, revision.draft_id, preview.json()["preview_token"])

    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["outcome"] == "deleted"
    for version in (first, second):
        assert await _gone(session, Task, Task.task_id == version.task_id)
    for benchmark in benchmarks:
        assert not await _gone(
            session,
            CustomBenchmark,
            CustomBenchmark.benchmark_id == benchmark.benchmark_id,
        )
    boards = list(
        await session.scalars(
            sa.select(AnalyzeJudgeStats.board_id).where(
                AnalyzeJudgeStats.benchmark_id.in_(b.benchmark_id for b in benchmarks)
            )
        )
    )
    assert len(boards) == len(benchmarks)
    assert set(await marks_of(session, boards)) == set(boards)


def _before_the_locks(monkeypatch, land) -> None:
    """Runs *land* just before the confirm takes its version locks, standing in for
    another request that commits in that window."""
    lock = draft_deletion.lock_versions

    async def landing_first(session, versions):
        """Apply the concurrent change, then lock as the confirm does."""
        await land(session)
        await lock(session, versions)

    monkeypatch.setattr(draft_deletion, "lock_versions", landing_first)


async def test_a_run_launched_before_the_locks_keeps_the_draft(
    client, session, users, bundle_storage, monkeypatch
) -> None:
    """Review (Codex): remaining work is counted under the locks, not before them."""
    _, revision = await _draft(session, bundle_storage)
    published = await _published_private(session, revision)
    preview = await _preview(client, revision.draft_id)

    async def launch(session) -> None:
        """A run of the published version, committed by another request."""
        session.add(
            JobSubmission(
                kind="harbor_run",
                submitted_by=OWNER,
                status=RunStatus.RUNNING,
                task_id=published.task_id,
                harbor_job_config={},
            )
        )
        await session.flush()

    _before_the_locks(monkeypatch, launch)
    confirm = await _confirm(client, revision.draft_id, preview.json()["preview_token"])

    assert confirm.status_code == 200, confirm.text
    assert (confirm.json()["outcome"], confirm.json()["remaining"]) == ("kept", 1)


async def test_a_version_shared_before_the_locks_refuses(
    client, session, users, bundle_storage, monkeypatch
) -> None:
    """Review (Codex): the check under the locks reads visibility fresh, not cached."""
    _, revision = await _draft(session, bundle_storage)
    published = await _published_private(session, revision)
    preview = await _preview(client, revision.draft_id)

    async def share(session) -> None:
        """The owner shares the version from another tab."""
        # Not synchronized, so the cached row stays stale as another commit leaves it.
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == published.task_id)
            .values(visibility=TaskVisibility.SHARED)
            .execution_options(synchronize_session=False)
        )

    _before_the_locks(monkeypatch, share)
    confirm = await _confirm(client, revision.draft_id, preview.json()["preview_token"])

    assert confirm.status_code == 409
    assert "only a private version is deleted" in confirm.json()["detail"]


async def test_deleting_middle_versions_keeps_the_surviving_chain(
    client, session, users, bundle_storage
) -> None:
    """Review (Codex): v2 and v3 go, so v1 must point at v4, in either order."""
    _, revision = await _draft(session, bundle_storage)
    later = DraftRevision(
        revision_id=uuid4(),
        draft_id=revision.draft_id,
        parent_revision_id=revision.revision_id,
        sequence=revision.sequence + 1,
        manifest_digest="sha256:" + uuid4().hex * 2,
        harbor_digest="sha256:" + uuid4().hex * 2,
        created_by=OWNER,
    )
    session.add(later)
    await session.flush()
    name = f"chain-{uuid4().hex[:8]}"

    def version(number: int, source: DraftRevision | None) -> Task:
        """Version *number* of one task, published from *source* when it is set."""
        return Task(
            org=OWNER,
            name=name,
            version=number,
            digest=source.harbor_digest if source else "sha256:" + uuid4().hex * 2,
            archive_digest=(
                source.manifest_digest if source else "sha256:" + uuid4().hex * 2
            ),
            source_draft_revision_id=source.revision_id if source else None,
            contributor_id=OWNER,
            title="chain",
            domain="office",
            visibility=TaskVisibility.PRIVATE,
        )

    v1, v4 = version(1, None), version(4, None)
    v3, v2 = version(3, later), version(2, revision)
    for row in (v1, v4, v3, v2):
        session.add(row)
        await session.flush()
    v1.superseded_by_task_id, v2.superseded_by_task_id = v2.task_id, v3.task_id
    v3.superseded_by_task_id = v4.task_id
    await session.commit()
    v1_id, v4_id = v1.task_id, v4.task_id

    # The newer one first, which once rewired v1 to the deleted v3 from v2's cache.
    await remove_version(session, v3)
    await remove_version(session, v2)
    await session.flush()

    session.expire_all()
    assert (
        await session.scalar(
            sa.select(Task.superseded_by_task_id).where(Task.task_id == v1_id)
        )
        == v4_id
    )


async def test_versions_of_one_family_in_a_benchmark_go_with_one_projection_first(
    session, users
) -> None:
    """Review (Codex): the second version's queued row would ask for the family lock
    after the first's board marks, so every removal runs before the marks."""
    benchmark, (first,) = await rounds._benchmark(session, 1)
    second = Task(
        org=first.org,
        name=first.name,
        version=2,
        digest=rounds._digest("second-version"),
        archive_digest=rounds._digest("second-archive"),
        contributor_id=OWNER,
        title="second",
    )
    session.add(second)
    await session.flush()
    ids = [first.task_id, second.task_id]
    removed: list[Removed] = []

    await remove_version(session, first, removed)
    await remove_version(session, second, removed)
    await mark_removed(session, removed)

    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(Task).where(Task.task_id.in_(ids))
        )
        == 0
    )


async def test_a_published_version_someone_else_ran_holds_the_draft(
    client, session, users, bundle_storage
) -> None:
    """Review: another person's run of a private published version refuses it."""
    _, revision = await _draft(session, bundle_storage)
    published = await _published_private(session, revision)
    session.add(
        JobSubmission(
            kind="harbor_run",
            submitted_by=STRANGER,
            status=RunStatus.SUCCEEDED,
            task_id=published.task_id,
            harbor_job_config={},
        )
    )
    await session.commit()

    refused = await _preview(client, revision.draft_id)

    assert refused.status_code == 409
    assert "still used by" in refused.json()["detail"]
    assert not await _gone(session, Task, Task.task_id == published.task_id)


async def test_an_approval_adds_to_the_stored_count_not_a_stale_one(
    session, users
) -> None:
    """An approval increments in SQL, so a decrement committed meanwhile holds."""
    contributor = await _contributor(session, accepted=1)
    await session.commit()
    await session.get(Contributor, OWNER)
    # Another transaction's draft delete takes the count back meanwhile.
    await session.execute(
        sa.update(Contributor)
        .where(Contributor.user_id == OWNER)
        .values(accepted_task_count=0)
        .execution_options(synchronize_session=False)
    )

    await review._update_contributor_counts(
        session, Submission(contributor_id=OWNER), ReviewDecision.APPROVE
    )
    await session.flush()

    stored = await session.scalar(
        sa.select(Contributor.accepted_task_count).where(Contributor.user_id == OWNER)
    )
    assert stored == 1
    assert contributor.status is ContributorStatus.ACTIVE


async def test_a_draft_approved_through_review_goes_whole(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A draft approved through `review.decide`, with all the rows approval writes,
    deletes whole and takes its approval back off the contributor's count."""
    contributor = await _contributor(session)
    await session.flush()
    draft_id, revision_id, _ = await submissions.approved_draft(
        session, tmp_path, users
    )
    await session.commit()
    await session.refresh(contributor)
    assert contributor.accepted_task_count == 1
    task_id = await session.scalar(
        sa.select(Task.task_id).where(Task.source_draft_revision_id == revision_id)
    )

    preview = await _preview(client, draft_id)
    assert preview.status_code == 200, preview.text
    confirm = await _confirm(client, draft_id, preview.json()["preview_token"])

    assert confirm.json()["outcome"] == "deleted", confirm.text
    assert await _gone(session, Task, Task.task_id == task_id)
    assert await _gone(session, Submission, Submission.draft_revision_id == revision_id)
    assert await _gone(
        session, GateHistory, GateHistory.draft_revision_id == revision_id
    )
    assert await _gone(session, TaskDraft, TaskDraft.draft_id == draft_id)
    await session.refresh(contributor)
    assert contributor.accepted_task_count == 0


async def test_an_accepted_submission_of_a_published_version_is_uncounted_too(
    client, session, users, bundle_storage
) -> None:
    """A submission made against a private published version, not the revision, goes
    with the draft and takes its approval off the contributor's count."""
    _, revision = await _draft(session, bundle_storage)
    published = await gates._promoted_task(session, revision)
    published.org, published.contributor_id = OWNER, OWNER
    submission = Submission(
        task_id=published.task_id,
        contributor_id=OWNER,
        state=ReviewState.ACCEPTED,
        assigned_reviewer_id=users["reviewer"],
    )
    session.add(submission)
    await session.flush()
    review = Review(
        submission_id=submission.submission_id,
        reviewer_id=users["reviewer"],
        decision=ReviewDecision.APPROVE,
    )
    session.add(review)
    contributor = await _contributor(session, accepted=2)
    await session.commit()

    preview = await _preview(client, revision.draft_id)
    assert preview.status_code == 200, preview.text
    confirm = await _confirm(client, revision.draft_id, preview.json()["preview_token"])

    assert confirm.json()["outcome"] == "deleted", confirm.text
    assert await _gone(session, Review, Review.review_id == review.review_id)
    assert await _gone(
        session, Submission, Submission.submission_id == submission.submission_id
    )
    await session.refresh(contributor)
    assert contributor.accepted_task_count == 1


async def test_a_draft_with_harbor_check_history_deletes_without_fk_conflict(
    client, session, users, bundle_storage
) -> None:
    """Deleting a draft that ran Harbor checks succeeds without FK conflict."""
    from ge_api.db.tables import HarborCheckRun
    from ge_core.harbor.pin import HARBOR_PINNED_VERSION
    from ge_core.ports.runner import RunStatus

    _, revision = await _draft(session, bundle_storage)
    job = JobSubmission(
        job_id=uuid4(),
        kind="validity_gate",
        submitted_by=OWNER,
        status=RunStatus.SUCCEEDED,
        environment="docker",
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add(
        ValidityGateRun(
            job_id=job.job_id,
            draft_revision_id=revision.revision_id,
            digest=revision.harbor_digest,
            rung=None,
            oracle_authorized=True,
        )
    )
    await session.flush()
    session.add(
        HarborCheckRun(
            job_id=job.job_id,
            draft_revision_id=revision.revision_id,
            active=False,
            agent="claude-code",
            model="claude-sonnet-5-5",
            harbor_version=HARBOR_PINNED_VERSION,
            passed=True,
            recorded_at=datetime.now(UTC),
        )
    )
    await session.commit()

    preview = await _preview(client, revision.draft_id)
    assert preview.status_code == 200, preview.text
    confirm = await _confirm(client, revision.draft_id, preview.json()["preview_token"])
    assert confirm.json()["outcome"] == "deleted", confirm.text
    assert await _gone(session, HarborCheckRun, HarborCheckRun.job_id == job.job_id)
