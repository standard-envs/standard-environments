"""Saved review decisions read back onto the trials and runs they judged."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from human_review_artifact_fixtures import prepare_as_worker
from test_custom_benchmark_rounds_api import _trial as _graded_trial
from test_human_review_across_groups import _versions
from test_human_reviews import (
    EDITOR,
    OWNER,
    VIEWER,
    _benchmark,
    _cohort,
    _launch,
    _open,
    _stub_preparation,
)

from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupTask,
    Task,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.human_reviews import HumanReviewCandidate, HumanReviewSample
from ge_api.db.tables.jobs import REPLACE_GRADING
from ge_api.services.score_projection import project_family
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus


async def _save(client, path, opened, outcome, selected, user=OWNER):
    """Save one decision through the reviewer's own route."""
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key=f"{outcome}-{user}",
            outcome=outcome,
            selected_candidate_ids=selected,
        ),
        headers=as_user(user),
    )
    assert saved.status_code == 200, saved.text


async def _trial_of(session, candidate_id):
    """The trial whose output a candidate shows."""
    return await session.scalar(
        sa.select(HumanReviewSample.trial_id)
        .join(
            HumanReviewCandidate,
            HumanReviewCandidate.sample_id == HumanReviewSample.sample_id,
        )
        .where(HumanReviewCandidate.candidate_id == candidate_id)
    )


@pytest.mark.parametrize(
    "outcome,picked,chosen,counts",
    [
        ("favorite", 1, [True, False], [(1, 1), (0, 1)]),
        ("tie", 2, [True, True], [(1, 1), (1, 1)]),
        ("none", 0, [False, False], [(0, 1), (0, 1)]),
        ("skip", 0, [False, False], [(0, 0), (0, 0)]),
    ],
)
async def test_each_outcome_reads_back_on_the_trial_its_list_and_its_run(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    outcome,
    picked,
    chosen,
    counts,
):
    """The trial page lists the decision; trial and run lists carry the same counts."""
    _, group_id, task_id, _ = await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    path, opened = await _open(client, group_id, task_id)
    ids = [candidate["candidate_id"] for candidate in opened["candidates"]]
    await _save(client, path, opened, outcome, ids[:picked])

    trials = [await session.get(Trial, await _trial_of(session, i)) for i in ids]
    for index, trial in enumerate(trials):
        read = await client.get(
            f"/trials/{trial.trial_id}/human-review", headers=as_user(OWNER)
        )
        assert read.status_code == 200, read.text
        body = read.json()
        assert body["job_id"] == str(trial.job_id)
        [decision] = body["decisions"]
        assert decision["reviewer_id"] == OWNER
        assert decision["outcome"] == outcome
        assert decision["chosen"] is chosen[index]
        assert decision["round_number"] == 1
        assert decision["label"] == opened["candidates"][index]["label"]

        expected = _counts(*counts[index])
        assert body["human_preference"] == expected
        detail = await client.get(f"/trials/{trial.trial_id}", headers=as_user(OWNER))
        assert detail.json()["human_preference"] == expected
        listed = await client.get(
            "/trials", params={"job_id": str(trial.job_id)}, headers=as_user(OWNER)
        )
        by_trial = {
            i["trial_id"]: i["human_preference"] for i in listed.json()["items"]
        }
        assert by_trial[str(trial.trial_id)] == expected

    # A run counts each decision once, however many of its outputs the round showed.
    runs = await client.get(
        "/runs", params={"task_id": str(task_id)}, headers=as_user(OWNER)
    )
    for job_id in {trial.job_id for trial in trials}:
        mine = [i for i, trial in enumerate(trials) if trial.job_id == job_id]
        [run] = [item for item in runs.json()["items"] if item["job_id"] == str(job_id)]
        assert run["human_preference"] == _counts(
            int(any(chosen[i] for i in mine)), int(outcome != "skip")
        )


def _counts(preferred, decided, *, review_enabled=True, leading=None):
    """An execution-integrity launch's expected read; with one reviewer, every output
    that reviewer chose leads, so *leading* defaults to having a vote."""
    return dict(
        machine_result_role="execution_integrity",
        review_enabled=review_enabled,
        preferred_count=preferred,
        decided_count=decided,
        leading=preferred > 0 if leading is None else leading,
    )


async def test_a_task_score_launch_reports_its_role_and_counts_nothing_unsaved(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A run whose grader is the score says so, so the web keeps its reward cell."""
    await _cohort(client, session, users, monkeypatch, bundle_storage, api_app)
    trial_id = await session.scalar(sa.select(Trial.trial_id).limit(1))
    read = await client.get(f"/trials/{trial_id}/human-review", headers=as_user(OWNER))
    unsaved = dict(
        machine_result_role="task_score",
        review_enabled=True,
        preferred_count=0,
        decided_count=0,
        leading=False,
    )
    assert read.json()["human_preference"] == unsaved
    assert read.json()["decisions"] == []
    assert read.json()["leaders"] == []
    detail = await client.get(f"/trials/{trial_id}", headers=as_user(OWNER))
    assert detail.json()["human_preference"] == unsaved


async def test_a_launch_that_opted_out_of_review_does_not_await_one(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """`human_review_enabled = false` keeps an explicit `execution_integrity` role
    with no review, so the read says no review is coming."""
    _, group_id, task_id, _ = await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    # What an opted-out launch writes (`test_human_review_bindings`).
    await session.execute(
        sa.update(RunGroupTask)
        .where(RunGroupTask.group_id == group_id, RunGroupTask.task_id == task_id)
        .values(review_snapshot=None)
    )
    await session.commit()
    trial_id = await session.scalar(sa.select(Trial.trial_id).limit(1))

    read = await client.get(f"/trials/{trial_id}/human-review", headers=as_user(OWNER))
    runs = await client.get(
        "/runs", params={"task_id": str(task_id)}, headers=as_user(OWNER)
    )

    assert read.json()["human_preference"] == _counts(0, 0, review_enabled=False)
    assert [item["human_preference"] for item in runs.json()["items"]] == [
        _counts(0, 0, review_enabled=False)
    ]


@pytest.mark.parametrize("status", [RunStatus.CANCELLED, RunStatus.FAILED])
async def test_a_run_that_can_never_enter_a_round_does_not_await_one(
    client, session, users, monkeypatch, bundle_storage, api_app, status
):
    """Preparation never makes a cancelled or failed run a candidate, so its row and
    trial page say no review is coming instead of awaiting one forever."""
    _, group_id, task_id, _ = await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    trial = await session.scalar(sa.select(Trial).limit(1))
    # The settled job row of a run its owner cancelled, or one that failed.
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == trial.job_id)
        .values(status=status)
    )
    await session.commit()

    read = await client.get(
        f"/trials/{trial.trial_id}/human-review", headers=as_user(OWNER)
    )
    runs = await client.get(
        "/runs", params={"task_id": str(task_id)}, headers=as_user(OWNER)
    )

    assert read.json()["human_preference"] == _counts(0, 0, review_enabled=False)
    [run] = [i for i in runs.json()["items"] if i["job_id"] == str(trial.job_id)]
    assert run["human_preference"] == _counts(0, 0, review_enabled=False)


@pytest.mark.parametrize("saved", [None, "favorite", "skip"])
async def test_a_purged_run_awaits_no_review_but_keeps_the_decisions_it_got(
    client, session, users, monkeypatch, bundle_storage, api_app, saved
):
    """Preparation never makes a purged run a candidate, so one with no decision says
    none is coming; one decided before its purge keeps those counts."""
    _, group_id, task_id, _ = await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    path, opened = await _open(client, group_id, task_id)
    favorite = opened["candidates"][0]["candidate_id"]
    if saved:
        await _save(
            client, path, opened, saved, [favorite] if saved == "favorite" else []
        )
    trial = await session.get(Trial, await _trial_of(session, favorite))
    # What `run_purge` leaves: the trial row stays, the job is stamped purged.
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == trial.job_id)
        .values(purged_at=sa.func.now())
    )
    await session.commit()

    # Only an admin still opens a purged run's trial.
    read = await client.get(
        f"/trials/{trial.trial_id}/human-review", headers=as_user("dev-admin")
    )

    assert read.status_code == 200, read.text
    # A skip judges nothing, so it counts in neither tally, but it is still history.
    expected = {
        None: _counts(0, 0, review_enabled=False),
        "favorite": _counts(1, 1),
        "skip": _counts(0, 0),
    }[saved]
    assert read.json()["human_preference"] == expected


async def test_a_run_preparation_recorded_unavailable_awaits_no_review(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A succeeded run whose trial ingestion skipped is recorded `missing_output`, so no
    round takes it; its row reads the grader's result while its peer still awaits."""
    del users
    _, task, body = await _benchmark(session, role="execution_integrity")
    # One slot per job, as production launches them (24 of 24 jobs, 2026-11-03).
    skipped_group, skipped_rows = await _launch(client, session, body, ["nop"])
    _, peer_rows = await _launch(client, session, body, ["oracle"])
    _stub_preparation(monkeypatch, bundle_storage, api_app)
    [(_, skipped, _)] = skipped_rows
    [(_, peer, _)] = peer_rows
    # As `test_a_trial_ingestion_skipped_is_final_for_its_slot` sets it up.
    await session.execute(sa.delete(Trial).where(Trial.job_id == skipped.job_id))
    await session.commit()
    prepared = await prepare_as_worker(client, skipped_group, task.task_id, OWNER)
    assert {"state": "unavailable", "reason": "missing_output", "count": 1} in (
        prepared["coverage"]
    )

    runs = await client.get(
        "/runs", params={"task_id": str(task.task_id)}, headers=as_user(OWNER)
    )

    by_job = {i["job_id"]: i["human_preference"] for i in runs.json()["items"]}
    assert by_job[str(skipped.job_id)] == _counts(0, 0, review_enabled=False)
    assert by_job[str(peer.job_id)] == _counts(0, 0)


async def test_a_run_a_rerun_superseded_awaits_no_review(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """An operator rerun moves the slot to a replacement job; the original stays a
    member of its group, but no round can take it, so its row reads the grader."""
    del users
    _, task, body = await _benchmark(session, role="execution_integrity")
    _, [(slot, current, _)] = await _launch(client, session, body, ["nop"])
    _stub_preparation(monkeypatch, bundle_storage, api_app)
    source = await session.get(JobSubmission, current.job_id)
    # As `test_human_review_across_groups` writes an operator rerun of one slot.
    replacement = JobSubmission(
        job_id=uuid4(),
        submitted_by=OWNER,
        task_id=source.task_id,
        status=RunStatus.RUNNING,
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
    held = await session.get(RunGroupAttemptCurrentExecution, slot.slot_id)
    held.attempt_number, held.job_id = 1, replacement.job_id
    await session.commit()

    runs = await client.get(
        "/runs", params={"task_id": str(task.task_id)}, headers=as_user(OWNER)
    )

    by_job = {i["job_id"]: i["human_preference"] for i in runs.json()["items"]}
    assert by_job[str(source.job_id)] == _counts(0, 0, review_enabled=False)


async def test_the_trial_review_read_resolves_what_the_trial_grades_once(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """One lookup of the run a trial grades serves the whole decisions read."""
    from ge_api.services import human_review_results

    await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    trial_id = await session.scalar(sa.select(Trial.trial_id).limit(1))
    calls = []
    lookup = human_review_results.graded_runs

    async def counted(*args, **kwargs):
        """Record each lineage lookup before running it."""
        calls.append(args)
        return await lookup(*args, **kwargs)

    monkeypatch.setattr(human_review_results, "graded_runs", counted)
    read = await client.get(f"/trials/{trial_id}/human-review", headers=as_user(OWNER))

    assert read.status_code == 200, read.text
    assert len(calls) == 1


async def test_anyone_who_can_open_the_trial_sees_another_reviewers_decision(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A View recipient reads an Edit reviewer's favorite."""
    _, group_id, task_id, _ = await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    path, opened = await _open(client, group_id, task_id, user=EDITOR)
    favorite = opened["candidates"][0]["candidate_id"]
    await _save(client, path, opened, "favorite", [favorite], user=EDITOR)
    trial_id = await _trial_of(session, favorite)

    read = await client.get(f"/trials/{trial_id}/human-review", headers=as_user(VIEWER))
    assert read.status_code == 200, read.text
    [decision] = read.json()["decisions"]
    assert decision["reviewer_id"] == EDITOR and decision["chosen"] is True


def _named(trial, **counts):
    """A run as a decision or the winner so far names it."""
    return dict(
        trial_id=str(trial.trial_id),
        agent=trial.agent_name,
        agent_version=trial.agent_version,
        model=trial.model_name,
        **counts,
    )


async def test_the_winner_so_far_holds_the_most_votes_and_each_vote_names_its_pick(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """One reviewer favors A and another ties A with B: both outputs have a vote, only
    A leads, and every decision names the runs it chose."""
    _, group_id, task_id, _ = await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    path, mine = await _open(client, group_id, task_id)
    favorite = mine["candidates"][0]["candidate_id"]
    await _save(client, path, mine, "favorite", [favorite])
    _, theirs = await _open(client, group_id, task_id, user=EDITOR)
    tied = [candidate["candidate_id"] for candidate in theirs["candidates"]]
    await _save(client, path, theirs, "tie", tied, user=EDITOR)
    a = await session.get(Trial, await _trial_of(session, favorite))
    [b] = [
        await session.get(Trial, trial_id)
        for trial_id in {await _trial_of(session, i) for i in tied}
        if trial_id != a.trial_id
    ]

    leader = _named(a, preferred_count=2, decided_count=2)
    for trial, counts in ((a, _counts(2, 2)), (b, _counts(1, 2, leading=False))):
        read = await client.get(
            f"/trials/{trial.trial_id}/human-review", headers=as_user(VIEWER)
        )
        body = read.json()
        assert body["human_preference"] == counts
        assert body["leaders"] == [leader]
        by_reviewer = {d["reviewer_id"]: d["chosen_runs"] for d in body["decisions"]}
        assert by_reviewer[OWNER] == [_named(a)]
        assert sorted(by_reviewer[EDITOR], key=lambda run: run["trial_id"]) == sorted(
            [_named(a), _named(b)], key=lambda run: run["trial_id"]
        )
        # The fixture's launch puts both outputs in one job, so the trial list tells
        # the leader apart where the run list cannot.
        listed = await client.get(
            "/trials", params={"job_id": str(trial.job_id)}, headers=as_user(VIEWER)
        )
        by_trial = {
            i["trial_id"]: i["human_preference"] for i in listed.json()["items"]
        }
        assert by_trial[str(trial.trial_id)] == counts


async def test_a_run_the_reader_cannot_open_is_not_named_by_a_vote_or_as_a_leader(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A tie between A and an owner-only run names only A to a View recipient, in the
    vote and as the winner so far, though the hidden run still holds its vote."""
    _, group_id, task_id, _ = await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    path, opened = await _open(client, group_id, task_id)
    tied = [candidate["candidate_id"] for candidate in opened["candidates"]]
    await _save(client, path, opened, "tie", tied)
    a, b = [await session.get(Trial, await _trial_of(session, i)) for i in tied]
    await session.execute(
        sa.update(Trial).where(Trial.trial_id == b.trial_id).values(owner_only=True)
    )
    await session.commit()
    hidden = await client.get(f"/trials/{b.trial_id}", headers=as_user(VIEWER))
    assert hidden.status_code == 404, hidden.text

    read = await client.get(
        f"/trials/{a.trial_id}/human-review", headers=as_user(VIEWER)
    )
    body = read.json()
    assert body["human_preference"] == _counts(1, 1)
    [decision] = body["decisions"]
    assert decision["chosen_runs"] == [_named(a)]
    assert body["leaders"] == [_named(a, preferred_count=1, decided_count=1)]


async def test_a_version_the_reviewer_hid_is_not_counted_as_judged(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A decision judges only the versions its reviewer showed, so a hidden version's
    output lists no decision and counts none, rather than a loss."""
    first, _second, groups = await _versions(
        client, session, monkeypatch, bundle_storage, api_app
    )
    await prepare_as_worker(client, groups[0], first, OWNER)
    path = f"/run-groups/{groups[0]}/human-review/{first}"
    opened = (await client.post(path + "/open", headers=as_user(OWNER))).json()
    by_version = {
        item["version"]: item["candidate_id"] for item in opened["candidates"]
    }
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="first-version-only",
            outcome="favorite",
            selected_candidate_ids=[by_version[1]],
            shown_task_ids=[str(first)],
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text

    for version, listed, counts in ((1, 1, (1, 1)), (2, 0, (0, 0))):
        trial_id = await _trial_of(session, by_version[version])
        read = await client.get(
            f"/trials/{trial_id}/human-review", headers=as_user(OWNER)
        )
        body = read.json()
        assert len(body["decisions"]) == listed, version
        preference = body["human_preference"]
        assert (preference["preferred_count"], preference["decided_count"]) == counts


async def test_a_regrade_reads_the_launch_and_decisions_of_the_run_it_grades(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A grading replacement joins no run group; opened directly or listed, it still
    reads its run's role and that run's decisions, since it grades the same output."""
    _, group_id, task_id, _ = await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    path, opened = await _open(client, group_id, task_id)
    favorite = opened["candidates"][0]["candidate_id"]
    await _save(client, path, opened, "favorite", [favorite])
    source = await session.get(Trial, await _trial_of(session, favorite))
    task = await session.get(Task, task_id)
    # As `retry_grading_job` writes the job and the score projection its grade row.
    job, regrade = await _graded_trial(
        session,
        await session.get(RunGroup, group_id),
        task,
        member=False,
        submitted_by=OWNER,
    )
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(
            retry_of_trial_id=source.trial_id,
            source_agent_job_id=source.job_id,
            grading_purpose=REPLACE_GRADING,
        )
    )
    await project_family(session, task.org, task.name)
    await session.commit()
    expected = _counts(1, 1)

    read = await client.get(
        f"/trials/{regrade.trial_id}/human-review", headers=as_user(OWNER)
    )
    detail = await client.get(f"/trials/{regrade.trial_id}", headers=as_user(OWNER))
    listed = await client.get(
        "/trials", params={"job_id": str(job.job_id)}, headers=as_user(OWNER)
    )
    runs = await client.get(
        "/runs", params={"task_id": str(task_id)}, headers=as_user(OWNER)
    )

    assert read.json()["human_preference"] == expected
    [decision] = read.json()["decisions"]
    assert decision["chosen"] is True
    # Review task outputs opens the run these decisions were saved on, not the regrade.
    assert read.json()["job_id"] == str(source.job_id)
    review = await client.get(
        f"/runs/{read.json()['job_id']}/human-review", headers=as_user(OWNER)
    )
    assert review.status_code == 200, review.text
    # The regrade's own row in a runs list opens that same review from its menu.
    from_row = await client.get(
        f"/runs/{job.job_id}/human-review", headers=as_user(OWNER)
    )
    assert from_row.status_code == 200, from_row.text
    assert from_row.json()["group_id"] == review.json()["group_id"]
    assert detail.json()["human_preference"] == expected
    assert [item["human_preference"] for item in listed.json()["items"]] == [expected]
    [run] = [item for item in runs.json()["items"] if item["job_id"] == str(job.job_id)]
    assert run["human_preference"] == expected


async def test_a_regrade_hides_its_run_from_a_reader_who_cannot_open_that_run(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Someone who graded a run they can no longer open keeps their grading, but it
    shows none of that run's decisions, counts or job."""
    outsider = VIEWER
    _, group_id, task_id, _ = await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    path, opened = await _open(client, group_id, task_id)
    favorite = opened["candidates"][0]["candidate_id"]
    await _save(client, path, opened, "favorite", [favorite])
    source = await session.get(Trial, await _trial_of(session, favorite))
    task = await session.get(Task, task_id)
    job, regrade = await _graded_trial(
        session,
        await session.get(RunGroup, group_id),
        task,
        member=False,
        submitted_by=outsider,
    )
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(
            retry_of_trial_id=source.trial_id,
            source_agent_job_id=source.job_id,
            grading_purpose=REPLACE_GRADING,
        )
    )
    await project_family(session, task.org, task.name)
    # The benchmark owner then revokes the View share the grader read the run under.
    await session.execute(
        sa.delete(CustomBenchmarkShare).where(CustomBenchmarkShare.user_id == outsider)
    )
    await session.commit()
    hidden = await client.get(f"/trials/{source.trial_id}", headers=as_user(outsider))
    assert hidden.status_code == 404, hidden.text

    read = await client.get(
        f"/trials/{regrade.trial_id}/human-review", headers=as_user(outsider)
    )
    detail = await client.get(f"/trials/{regrade.trial_id}", headers=as_user(outsider))
    listed = await client.get(
        "/trials", params={"job_id": str(job.job_id)}, headers=as_user(outsider)
    )

    assert read.status_code == 200, read.text
    assert read.json()["human_preference"] is None
    assert read.json()["decisions"] == []
    assert read.json()["job_id"] == str(job.job_id)
    assert detail.json()["human_preference"] is None
    assert [item["human_preference"] for item in listed.json()["items"]] == [None]
