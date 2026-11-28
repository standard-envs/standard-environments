"""A task's review compares its runs across every run group on the benchmark."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from human_review_artifact_fixtures import prepare_as_worker
from test_benchmark_sharing_custom_run_access import _custom
from test_human_reviews import (
    DESCRIPTOR,
    EDITOR,
    OWNER,
    _benchmark,
    _finish,
    _launch,
    _stub_preparation,
)

from ge_api.db.tables import (
    DraftRevision,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupJob,
    RunGroupTask,
    RunGroupTaskRevision,
    Task,
    TaskDraft,
    Trial,
)
from ge_api.db.tables.human_reviews import (
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.db.tables.jobs import REPLACE_GRADING
from ge_api.db.tables.run_groups import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupReviewEvent,
)
from ge_api.services import human_review_reads as reads
from ge_api.services.human_review_access import _inventory
from ge_api.services.human_review_bindings import executed_review_snapshot
from ge_api.services.job_deployment import retag_job_deployment
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus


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


async def test_runs_from_separate_launches_form_one_comparison(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Single-model launches on one task form one review, opened from any group's
    graded run."""
    _, task, _, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )

    prepared = await prepare_as_worker(client, groups[0], task.task_id, OWNER)

    assert prepared["state"] == "ready"
    assert prepared["eligible_count"] == 2
    opened = [
        await client.post(
            f"/run-groups/{group_id}/human-review/{task.task_id}/open",
            headers=as_user(OWNER),
        )
        for group_id in groups
    ]
    assert [reply.status_code for reply in opened] == [200, 200]
    first, second = (reply.json() for reply in opened)
    assert first["collection_id"] == second["collection_id"]
    assert first["presentation_id"] == second["presentation_id"]
    assert len(first["candidates"]) == 2
    runs = await _run_reviews(client, session, groups)
    assert [read["group_id"] for read in runs] == [str(group) for group in groups]
    assert {read["collection_id"] for read in runs} == {first["collection_id"]}
    assert {
        (read["state"], read["eligible_count"], read["round_number"]) for read in runs
    } == {("ready", 2, 1)}


async def test_a_run_without_a_group_or_a_declared_review_says_so(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A run no group launched has no review entry, and a task whose launches declare
    no review reads as unsupported rather than still collecting runs."""
    _, task, _, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop"
    )
    missing = await client.get(f"/runs/{uuid4()}/human-review", headers=as_user(OWNER))
    assert missing.status_code == 404, missing.text
    await session.execute(
        sa.update(RunGroupTask)
        .where(RunGroupTask.group_id == groups[0])
        .values(review_snapshot=None)
    )
    await session.commit()

    [read] = await _run_reviews(client, session, groups)

    assert (read["task_id"], read["state"]) == (str(task.task_id), "unsupported")


async def test_a_run_without_its_own_contract_hears_its_rounds_events(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A group whose launch captured no review still opens the task's round from its
    run, so the round's writes bump that group's counter and its reader refreshes."""
    _, task, _, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    await prepare_as_worker(client, groups[0], task.task_id, OWNER)
    await session.execute(
        sa.update(RunGroupTask)
        .where(RunGroupTask.group_id == groups[1])
        .values(review_snapshot=None)
    )
    await session.commit()
    before = await _revision(session, groups[1])
    [read] = await _run_reviews(client, session, groups[1:])
    assert read["state"] == "ready"

    opened = await client.post(
        f"/run-groups/{groups[0]}/human-review/{task.task_id}/open",
        headers=as_user(OWNER),
    )

    assert opened.status_code == 200, opened.text
    assert await _revision(session, groups[1]) == before + 1


async def test_a_slot_replacement_run_opens_its_groups_review(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A replacement has no run_group_jobs row (run_group_retries writes only its
    attempt execution), yet its run row opens the same review as the job it replaced."""
    _, task, _, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop"
    )
    current, slot = (
        await session.execute(
            sa.select(RunGroupAttemptCurrentExecution, RunGroupAttemptSlot)
            .join(
                RunGroupAttemptSlot,
                RunGroupAttemptSlot.slot_id == RunGroupAttemptCurrentExecution.slot_id,
            )
            .where(RunGroupAttemptSlot.group_id == groups[0])
        )
    ).one()
    source = await session.get(JobSubmission, current.job_id)
    replacement = JobSubmission(
        job_id=uuid4(),
        submitted_by=OWNER,
        task_id=source.task_id,
        status=source.status,
        environment=source.environment,
        harbor_job_config=source.harbor_job_config,
    )
    session.add(replacement)
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            group_id=slot.group_id,
            task_id=slot.task_id,
            attempt_number=1,
            job_id=replacement.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=source.job_id,
        )
    )
    await session.flush()
    current.attempt_number, current.job_id = 1, replacement.job_id
    await session.commit()

    read = await client.get(
        f"/runs/{replacement.job_id}/human-review", headers=as_user(OWNER)
    )

    assert read.status_code == 200, read.text
    assert (read.json()["group_id"], read.json()["task_id"]) == (
        str(groups[0]),
        str(task.task_id),
    )


async def test_an_unchanged_task_is_not_rewritten_or_announced(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A sweep pass over a task whose runs have not moved writes nothing."""
    benchmark, task, body = await _benchmark(session)
    _stub_preparation(monkeypatch, bundle_storage, api_app)
    benchmark_id, task_id = benchmark.benchmark_id, task.task_id
    done, _ = await _launch(client, session, body, ["nop"])
    running, _ = await _launch(client, session, body, ["oracle"], finish=False)
    await prepare_as_worker(client, done, task_id, OWNER)
    session.expire_all()
    before = await _revision(session, running)
    stamp = await session.scalar(
        sa.select(HumanReviewCollection.updated_at).where(
            HumanReviewCollection.custom_benchmark_id == benchmark_id
        )
    )

    again = await prepare_as_worker(client, running, task_id, OWNER)

    session.expire_all()
    assert again["state"] == "collecting_runs"
    assert await _revision(session, running) == before
    assert (
        await session.scalar(
            sa.select(HumanReviewCollection.updated_at).where(
                HumanReviewCollection.custom_benchmark_id == benchmark_id
            )
        )
        == stamp
    )


async def test_a_run_still_going_does_not_hold_the_review(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Two finished runs open a review while a third launch is still running."""
    _, task, body, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    await _launch(client, session, body, ["nop"], finish=False)

    prepared = await prepare_as_worker(client, groups[0], task.task_id, OWNER)

    assert prepared["state"] == "ready"
    assert (prepared["eligible_count"], prepared["intended_count"]) == (2, 3)
    assert {"state": "running", "reason": None, "count": 1} in prepared["coverage"]


async def test_a_launch_joining_a_ready_round_counts_in_that_round(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A launch into a scope with a ready round counts at once, before any finish."""
    _, task, body, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    first = await prepare_as_worker(client, groups[0], task.task_id, OWNER)
    late, _ = await _launch(client, session, body, ["nop"], finish=False)

    joined = await prepare_as_worker(client, late, task.task_id, OWNER)

    assert (first["round_number"], first["intended_count"]) == (1, 2)
    assert (joined["state"], joined["round_number"], joined["intended_count"]) == (
        "ready",
        1,
        3,
    )
    assert {"state": "running", "reason": None, "count": 1} in joined["coverage"]


async def test_a_later_run_starts_a_new_round_and_keeps_the_old_decision(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Round 1's saved decision stays; the newest round holds every usable output."""
    _, task, body, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    task_id = task.task_id
    late, late_rows = await _launch(client, session, body, ["nop"], finish=False)
    await prepare_as_worker(client, groups[0], task_id, OWNER)
    path = f"/run-groups/{groups[0]}/human-review/{task_id}"
    opened = (await client.post(path + "/open", headers=as_user(OWNER))).json()
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="round-one",
            outcome="favorite",
            selected_candidate_ids=[opened["candidates"][0]["candidate_id"]],
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text

    await _finish(session, late_rows)
    prepared = await prepare_as_worker(client, late, task_id, OWNER)

    assert (prepared["state"], prepared["round_number"]) == ("ready", 2)
    assert prepared["eligible_count"] == 3
    assert prepared["presentation_id"] is None
    session.expire_all()
    rounds = (
        await session.execute(
            sa.select(
                HumanReviewCollection.round_number,
                sa.func.count(HumanReviewPresentation.presentation_id),
            )
            .outerjoin(
                HumanReviewPresentation,
                HumanReviewPresentation.collection_id
                == HumanReviewCollection.collection_id,
            )
            .where(HumanReviewCollection.task_id == task_id)
            .group_by(HumanReviewCollection.round_number)
            .order_by(HumanReviewCollection.round_number)
        )
    ).all()
    assert [tuple(row) for row in rounds] == [(1, 1), (2, 0)]
    kept = (
        await session.execute(
            sa.select(
                HumanReviewDecision.revision,
                HumanReviewDecision.outcome,
                HumanReviewDecision.selected_candidate_ids,
            ).where(
                HumanReviewDecision.presentation_id == UUID(opened["presentation_id"])
            )
        )
    ).all()
    assert [tuple(row) for row in kept] == [
        (1, "favorite", [UUID(opened["candidates"][0]["candidate_id"])])
    ]


async def test_an_earlier_round_exports_after_a_newer_round_is_ready(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A reader still on round 1 exports the decision it shows there."""
    _, task, body, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    task_id = task.task_id
    late, late_rows = await _launch(client, session, body, ["nop"], finish=False)
    await prepare_as_worker(client, groups[0], task_id, OWNER)
    path = f"/run-groups/{groups[0]}/human-review/{task_id}"
    opened = (await client.post(path + "/open", headers=as_user(OWNER))).json()
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="round-one-export",
            outcome="skip",
            selected_candidate_ids=[],
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text
    await _finish(session, late_rows)
    await prepare_as_worker(client, late, task_id, OWNER)

    held = await client.get(
        path + "/export",
        params=dict(collection_id=opened["collection_id"]),
        headers=as_user(OWNER),
    )
    newest = await client.get(path + "/export", headers=as_user(OWNER))

    assert held.status_code == 200, held.text
    assert held.json()["collection_id"] == opened["collection_id"]
    assert newest.status_code == 409


async def test_a_retried_save_replays_after_a_newer_round_is_ready(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A save whose response was lost replays from its round once round 2 is ready."""
    _, task, body, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    task_id = task.task_id
    late, late_rows = await _launch(client, session, body, ["nop"], finish=False)
    await prepare_as_worker(client, groups[0], task_id, OWNER)
    path = f"/run-groups/{groups[0]}/human-review/{task_id}"
    opened = (await client.post(path + "/open", headers=as_user(OWNER))).json()
    decision = dict(
        presentation_id=opened["presentation_id"],
        expected_revision=0,
        idempotency_key="lost-response",
        outcome="skip",
        selected_candidate_ids=[],
    )
    saved = await client.put(path + "/decision", json=decision, headers=as_user(OWNER))
    assert saved.status_code == 200, saved.text
    await _finish(session, late_rows)
    newer = await prepare_as_worker(client, late, task_id, OWNER)

    retried = await client.put(
        path + "/decision", json=decision, headers=as_user(OWNER)
    )

    assert newer["round_number"] == 2
    assert retried.status_code == 200, retried.text
    assert (retried.json()["collection_id"], retried.json()["revision"]) == (
        opened["collection_id"],
        1,
    )


async def test_a_private_group_stays_out_of_the_shared_comparison(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A group the benchmark's shares hide is compared only with its owner's own."""
    _, task, _, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle", "nop"
    )
    task_id, hidden = task.task_id, groups[2]
    group = await session.get(RunGroup, hidden)
    group.owner_only = True
    await session.commit()

    shared = await prepare_as_worker(client, groups[0], task_id, OWNER)
    private = await prepare_as_worker(client, hidden, task_id, OWNER)

    assert (shared["state"], shared["eligible_count"], shared["intended_count"]) == (
        "ready",
        2,
        2,
    )
    assert (private["state"], private["intended_count"]) == (
        "insufficient_eligible_outputs",
        1,
    )


async def test_an_export_keeps_the_round_its_reveal_check_read(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A round committed after the reveal check never leaks into the export."""
    _, task, body, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    task_id = task.task_id
    late, late_rows = await _launch(client, session, body, ["nop"], finish=False)
    await prepare_as_worker(client, groups[0], task_id, OWNER)
    path = f"/run-groups/{groups[0]}/human-review/{task_id}"
    opened = (await client.post(path + "/open", headers=as_user(OWNER))).json()
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="round-one",
            outcome="favorite",
            selected_candidate_ids=[opened["candidates"][0]["candidate_id"]],
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text
    await _finish(session, late_rows)
    assert (await prepare_as_worker(client, late, task_id, OWNER))["round_number"] == 2
    real = reads.read_human_review

    async def read_before_round_two(*args, **kwargs):
        """What the reveal check saw just before the worker committed round 2."""
        current = await real(*args, **kwargs)
        return current.model_copy(
            update={
                "collection_id": UUID(opened["collection_id"]),
                "presentation_id": UUID(opened["presentation_id"]),
                "revealed": True,
            }
        )

    monkeypatch.setattr(reads, "read_human_review", read_before_round_two)
    exported = await client.get(path + "/export", headers=as_user(OWNER))

    assert exported.status_code == 200, exported.text
    assert exported.json()["collection_id"] == opened["collection_id"]
    assert len(exported.json()["machine_measures"]) == 2


async def test_a_save_takes_the_scope_lock_before_reading_the_round(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Saves serialize with round creation, so a new round cannot slip in mid-save."""
    _, task, _, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    path = f"/run-groups/{groups[0]}/human-review/{task.task_id}"
    await prepare_as_worker(client, groups[0], task.task_id, OWNER)
    opened = (await client.post(path + "/open", headers=as_user(OWNER))).json()
    events: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        """Name the scope lock and every read of a round, in order."""
        if "pg_advisory_xact_lock" in statement:
            events.append("lock")
        elif "FROM human_review_collections" in statement:
            events.append("round")

    connection = (await session.connection()).sync_connection
    sa.event.listen(connection, "before_cursor_execute", record)
    try:
        saved = await client.put(
            path + "/decision",
            json=dict(
                presentation_id=opened["presentation_id"],
                expected_revision=0,
                idempotency_key="locked",
                outcome="favorite",
                selected_candidate_ids=[opened["candidates"][0]["candidate_id"]],
            ),
            headers=as_user(OWNER),
        )
    finally:
        sa.event.remove(connection, "before_cursor_execute", record)

    assert saved.status_code == 200, saved.text
    assert events[:2] == ["lock", "round"]


async def test_a_launch_that_changes_the_contract_moves_the_identity(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A running launch under new review settings is seen before candidates rendered
    under the old ones can be recorded with its contract."""
    _, task, body, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    task_id = task.task_id
    _, _, _, before = await _inventory(
        session, await session.get(RunGroup, groups[0]), task_id
    )
    late, _ = await _launch(client, session, body, ["nop"], finish=False)
    row = await session.scalar(
        sa.select(RunGroupTask).where(
            RunGroupTask.group_id == late, RunGroupTask.task_id == task_id
        )
    )
    # A re-import with changed review settings captures a new contract digest.
    row.review_snapshot = {**row.review_snapshot, "digest": "sha256:" + "f" * 64}
    # One test transaction stamps every launch at the same now(); production does not.
    first = await session.get(RunGroup, groups[0])
    (await session.get(RunGroup, late)).created_at = first.created_at + timedelta(
        minutes=5
    )
    await session.commit()

    _, contract, _, after = await _inventory(
        session, await session.get(RunGroup, groups[0]), task_id
    )

    assert contract.group_id == late
    assert after != before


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


async def test_draft_runs_compare_only_with_their_own_revision(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Draft runs stay out of the shared comparison, and a later draft revision starts
    its own round: an older revision's runs are left out, not mixed in."""
    _, task, body, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    task_id = task.task_id
    revisions = await _draft(session, task)
    first, first_rows = await _launch(client, session, body, ["nop", "oracle"])
    await _as_draft(session, first, task, first_rows, revisions[0])
    second, second_rows = await _launch(client, session, body, ["nop", "oracle"])
    started = (await session.get(RunGroup, first)).created_at
    await _as_draft(
        session, second, task, second_rows, revisions[1], later_than=started
    )
    digest = revisions[1].harbor_digest
    second_jobs = {current.job_id for _, current, _ in second_rows}

    shared = await prepare_as_worker(client, groups[0], task_id, OWNER)
    newest = await prepare_as_worker(client, second, task_id, OWNER)

    assert (shared["eligible_count"], shared["intended_count"]) == (2, 2)
    assert (newest["state"], newest["eligible_count"]) == ("ready", 2)
    assert {
        "state": "unavailable",
        "reason": "contract_changed",
        "count": 2,
    } in newest["coverage"]
    session.expire_all()
    collection = await session.get(HumanReviewCollection, UUID(newest["collection_id"]))
    sampled = set(
        await session.scalars(
            sa.select(HumanReviewSample.job_id).where(
                HumanReviewSample.collection_id == collection.collection_id
            )
        )
    )
    assert collection.task_digest == digest
    assert sampled == second_jobs


async def test_groups_from_two_deployments_compare_apart(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A worker reads only its own deployment's buckets, so each deployment's groups
    on one benchmark form their own comparison."""
    _, task, body, _ = await _groups(
        client, session, monkeypatch, bundle_storage, api_app
    )
    here, _ = await _launch(client, session, body, ["nop", "oracle"])
    there, there_rows = await _launch(client, session, body, ["nop", "oracle"])
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id.in_({c.job_id for _, c, _ in there_rows}))
        .values(deployment="another-deployment")
    )
    (await session.get(RunGroup, there)).deployment = "another-deployment"
    await session.commit()

    prepared = [
        await prepare_as_worker(client, group_id, task.task_id, OWNER)
        for group_id in (here, there)
    ]

    assert [(row["eligible_count"], row["intended_count"]) for row in prepared] == [
        (2, 2),
        (2, 2),
    ]
    assert prepared[0]["collection_id"] != prepared[1]["collection_id"]


async def test_a_group_written_without_a_deployment_compares_with_its_jobs_stack(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """An API image older than the column, still serving between the migration and
    the deploy, leaves it out; that group compares under its jobs' stack."""
    _, task, body, _ = await _groups(
        client, session, monkeypatch, bundle_storage, api_app
    )
    launched = [await _launch(client, session, body, ["nop", "oracle"]) for _ in "ab"]
    groups = [group_id for group_id, _ in launched]
    jobs = {c.job_id for _, rows in launched for _, c, _ in rows}
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id.in_(jobs))
        .values(deployment="prod")
    )
    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.group_id == groups[0])
        .values(deployment="prod")
    )
    await session.execute(
        sa.text("UPDATE run_groups SET deployment = DEFAULT WHERE group_id = :group"),
        {"group": groups[1]},
    )
    await session.commit()

    prepared = [
        await prepare_as_worker(client, group_id, task.task_id, OWNER)
        for group_id in groups
    ]

    assert [row["eligible_count"] for row in prepared] == [4, 4]
    assert prepared[0]["collection_id"] == prepared[1]["collection_id"]


@pytest.mark.parametrize("written_by_old_api", [False, True])
async def test_a_job_retag_keeps_a_saved_review_reachable(
    client, session, users, monkeypatch, bundle_storage, api_app, written_by_old_api
):
    """A cutover retags jobs; their groups, even ones an older API wrote without a
    stack, keep the one they launched under, so a saved decision stays reachable."""
    _, task, _, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    task_id = task.task_id
    source = (await session.get(RunGroup, groups[0])).deployment
    if written_by_old_api:
        await session.execute(
            sa.text(
                "UPDATE run_groups SET deployment = DEFAULT WHERE group_id = ANY(:g)"
            ),
            {"g": groups},
        )
        await session.commit()
    await prepare_as_worker(client, groups[0], task_id, OWNER)
    path = f"/run-groups/{groups[0]}/human-review/{task_id}"
    opened = (await client.post(path + "/open", headers=as_user(OWNER))).json()
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="before-retag",
            outcome="favorite",
            selected_candidate_ids=[opened["candidates"][0]["candidate_id"]],
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text
    await retag_job_deployment(session, source=source, target="cutover-target")
    await session.commit()

    after = (await client.get(path, headers=as_user(OWNER))).json()

    assert (after["collection_id"], after["presentation_id"], after["revision"]) == (
        opened["collection_id"],
        opened["presentation_id"],
        1,
    )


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


async def test_every_version_of_a_task_compares_in_one_round(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Runs of versions 1 and 2 form one review whichever group opens it, and each
    candidate names the version it ran."""
    first, second, groups = await _versions(
        client, session, monkeypatch, bundle_storage, api_app
    )

    prepared = await prepare_as_worker(client, groups[0], first, OWNER)

    assert (prepared["state"], prepared["eligible_count"]) == ("ready", 2)
    opened = [
        (
            await client.post(
                f"/run-groups/{group_id}/human-review/{task_id}/open",
                headers=as_user(OWNER),
            )
        ).json()
        for group_id, task_id in zip(groups, (first, second), strict=True)
    ]
    assert opened[0]["collection_id"] == opened[1]["collection_id"]
    assert opened[0]["presentation_id"] == opened[1]["presentation_id"]
    assert sorted(
        (candidate["task_id"], candidate["version"])
        for candidate in opened[0]["candidates"]
    ) == sorted([(str(first), 1), (str(second), 2)])
    runs = await _run_reviews(client, session, groups)
    assert {read["collection_id"] for read in runs} == {opened[0]["collection_id"]}
    assert {(read["state"], read["eligible_count"]) for read in runs} == {("ready", 2)}


@pytest.mark.parametrize("lane", ["worker_local", "gcpbatch"])
async def test_a_slot_regraded_on_a_newer_version_still_compares(
    client, session, users, monkeypatch, bundle_storage, api_app, lane
):
    """A slot whose current run regrades its version 1 agent run on version 2 reviews
    that agent's copied output, so it stays eligible beside version 2's own run."""
    first, second, groups = await _versions(
        client, session, monkeypatch, bundle_storage, api_app
    )
    slot, current = (
        await session.execute(
            sa.select(RunGroupAttemptSlot, RunGroupAttemptCurrentExecution)
            .join(
                RunGroupAttemptCurrentExecution,
                RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
            )
            .where(RunGroupAttemptSlot.group_id == groups[0])
        )
    ).one()
    source = await session.get(JobSubmission, current.job_id)
    agent_run = await session.scalar(
        sa.select(Trial).where(Trial.job_id == source.job_id)
    )
    newer = await session.get(Task, second)
    config = dict(source.harbor_job_config)
    if lane == "gcpbatch":
        # A Batch grader-only regrade runs no agent: `retry_grading_job` drops `agents`.
        config.pop("agents", None)
        config.pop("n_attempts", None)
        config["source_jobs"] = [
            {"action": "regrade", "type": "cas", "path": "cas:0:1", "trial": "t-0"}
        ]
    # As `retry_grading_job` writes a version 2 regrade and a group press seats it.
    regrade = JobSubmission(
        job_id=uuid4(),
        kind=source.kind,
        submitted_by=OWNER,
        task_id=second,
        status=RunStatus.SUCCEEDED,
        finished_at=datetime.now(UTC),
        harbor_job_config=config,
        estimated_usd=None,
        log_redaction_by_pattern=False,
        grading_purpose=REPLACE_GRADING,
        retry_of_trial_id=agent_run.trial_id,
        source_agent_job_id=source.job_id,
    )
    session.add(regrade)
    await session.flush()
    session.add(Job(job_id=regrade.job_id, n_total_trials=1, harbor_payload={}))
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=regrade.job_id,
            task_id=second,
            task_digest=newer.digest,
            task_name=newer.name,
            trial_name="regraded-0",
            agent_name=agent_run.agent_name,
            submitted_by=OWNER,
            credential_source="unknown",
            harbor_payload=agent_run.harbor_payload,
            finished_at=datetime.now(UTC),
        )
    )
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            attempt_number=1,
            group_id=slot.group_id,
            task_id=slot.task_id,
            job_id=regrade.job_id,
            predecessor_attempt_number=current.attempt_number,
            predecessor_job_id=current.job_id,
        )
    )
    await session.flush()
    current.attempt_number, current.job_id = 1, regrade.job_id
    await session.commit()

    prepared = await prepare_as_worker(client, groups[0], first, OWNER)

    assert (prepared["state"], prepared["eligible_count"]) == ("ready", 2)


async def test_one_group_running_two_versions_holds_one_review(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A group that launched both versions announces and counts their one review,
    renders it under the newer version, and opens it from either version's run."""
    first, second, body = await _version_pair(
        session, monkeypatch, bundle_storage, api_app
    )
    both = [str(first.task_id), str(second.task_id)]
    selection = {"mode": "subset", "task_ids": both}
    group_id, _rows = await _launch(
        client, session, dict(body, selection=selection), ["oracle"]
    )

    prepared = await prepare_as_worker(client, group_id, first.task_id, OWNER)

    assert (prepared["state"], prepared["intended_count"]) == ("ready", 2)
    assert prepared["eligible_count"] == 2
    collection = await session.scalar(sa.select(HumanReviewCollection))
    assert collection.task_id == second.task_id
    for job_id in await session.scalars(
        sa.select(RunGroupJob.job_id).where(RunGroupJob.group_id == group_id)
    ):
        read = await client.get(f"/runs/{job_id}/human-review", headers=as_user(OWNER))
        assert read.status_code == 200, read.text
        assert read.json()["collection_id"] == str(collection.collection_id)


async def test_deleting_a_version_takes_the_rounds_holding_it(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A round frozen with version 1's output goes when version 1 is deleted, though it
    renders under version 2, and version 2's runs are due for a round of their own."""
    from ge_api.db.tables import CanonicalDatasetTask, Task
    from ge_api.services.task_deletion import remove_version

    first, second, groups = await _versions(
        client, session, monkeypatch, bundle_storage, api_app
    )
    # Launched later, as a real second launch is, so the round renders under it.
    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.group_id == groups[1])
        .values(created_at=RunGroup.created_at + timedelta(minutes=1))
    )
    await session.commit()
    prepared = await prepare_as_worker(client, groups[0], first, OWNER)
    assert (prepared["state"], prepared["eligible_count"]) == ("ready", 2)
    assert await session.scalar(sa.select(HumanReviewCollection.task_id)) == second
    # Settled, as the sweep stamps every launch it prepared; and in no canonical
    # dataset, as production's reviewed versions are (2026-11-01: 0 of 12).
    await session.execute(
        sa.update(RunGroupTask).values(review_prepared_at=sa.func.now())
    )
    await session.execute(
        sa.delete(CanonicalDatasetTask).where(CanonicalDatasetTask.task_id == first)
    )
    await session.commit()

    await remove_version(session, await session.get(Task, first))
    await session.commit()

    assert (
        await session.scalar(sa.select(sa.func.count(HumanReviewSample.sample_id))) == 0
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count(HumanReviewCollection.collection_id))
        )
        == 0
    )
    due = await session.scalar(
        sa.select(RunGroupTask.review_prepared_at).where(
            RunGroupTask.group_id == groups[1], RunGroupTask.task_id == second
        )
    )
    assert due is None
    again = await prepare_as_worker(client, groups[1], second, OWNER)
    assert (again["state"], again["eligible_count"]) == (
        "insufficient_eligible_outputs",
        1,
    )


async def test_a_version_that_changed_the_input_compares_with_its_own_original(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Originals must match within a version, not across versions: version 2's run
    revising another input still joins the round with its own Original."""
    from ge_api.services import human_review_artifacts

    first, second, groups = await _versions(
        client, session, monkeypatch, bundle_storage, api_app
    )
    stub = human_review_artifacts.prepare_trial_review_artifacts

    async def prepare(own_session, principal, trial_id, descriptor, **options):
        """Give version 2's run a different raw and rendered Original."""
        prepared = await stub(own_session, principal, trial_id, descriptor, **options)
        if (await own_session.get(Trial, trial_id)).task_id != second:
            return prepared
        return prepared.model_copy(
            update={
                "baseline_sha256": "9" * 64,
                "document_sha256": {**prepared.document_sha256, "original": "8" * 64},
            }
        )

    monkeypatch.setattr(
        human_review_artifacts, "prepare_trial_review_artifacts", prepare
    )

    prepared = await prepare_as_worker(client, groups[0], first, OWNER)

    assert (prepared["state"], prepared["eligible_count"]) == ("ready", 2)


async def test_a_decision_records_the_versions_shown(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A save stores the versions the reviewer had shown, every version when it names
    none, and refuses a pick from a version it says was hidden."""
    first, second, groups = await _versions(
        client, session, monkeypatch, bundle_storage, api_app
    )
    await prepare_as_worker(client, groups[0], first, OWNER)
    path = f"/run-groups/{groups[0]}/human-review/{first}"
    opened = (await client.post(path + "/open", headers=as_user(OWNER))).json()
    by_version = {
        item["version"]: item["candidate_id"] for item in opened["candidates"]
    }

    async def save(key, revision, **fields):
        """Save one decision on the opened presentation."""
        return await client.put(
            path + "/decision",
            json=dict(
                presentation_id=opened["presentation_id"],
                expected_revision=revision,
                idempotency_key=key,
                **fields,
            ),
            headers=as_user(OWNER),
        )

    favorite = dict(outcome="favorite", selected_candidate_ids=[by_version[1]])
    hidden = await save("hidden", 0, shown_task_ids=[str(second)], **favorite)
    assert hidden.status_code == 409, hidden.text
    shown = await save("shown", 0, shown_task_ids=[str(first)], **favorite)
    assert shown.status_code == 200, shown.text
    assert shown.json()["decision"]["shown_task_ids"] == [str(first)]
    every = await save("every", 1, outcome="skip", selected_candidate_ids=[])
    assert every.status_code == 200, every.text
    assert sorted(every.json()["decision"]["shown_task_ids"]) == sorted(
        [str(first), str(second)]
    )
