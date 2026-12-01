"""The batch runs endpoint totals each configuration over every run the viewer may
see, from stored outcomes, however few of those runs the page loaded."""

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    OWNER,
    STRANGER,
    _benchmark,
    _group,
    _trial,
)
from test_score_projection import _regrade

from ge_api.db.tables import ADDITIONAL_GRADING, ScoreRefreshQueue
from ge_api.services.leaderboard_scoring import binary_pass_at_k
from ge_api.services.score_projection import project_family
from ge_api.testing import as_user, statement_log, status_read_first
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.runner import RunStatus


async def _public_family(session):
    """One benchmark-visible task, so other users' runs are listed to a viewer."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    task.visibility = TaskVisibility.BENCHMARK
    task.provenance = TaskProvenance.BENCHMARK_REFERENCE
    await session.flush()
    return task, await _group(session, benchmark, tasks)


async def _project(session, task):
    """Store the family's outcomes and leave its queue drained, as the worker does."""
    await project_family(session, task.org, task.name)
    await session.execute(
        sa.delete(ScoreRefreshQueue).where(
            ScoreRefreshQueue.task_org == task.org,
            ScoreRefreshQueue.task_name == task.name,
        )
    )


async def _page(client, task, user, limit):
    """The by-tasks page for `task` as `user` sees it."""
    response = await client.post(
        "/runs/by-tasks",
        headers=as_user(user),
        json={"task_ids": [str(task.task_id)], "limit": limit},
    )
    assert response.status_code == 200, response.text
    return response.json()["tasks"][0]


async def test_totals_cover_every_run_beyond_the_loaded_page(client, session, users):
    """25 runs of one configuration: page one lists 20 but totals all 25."""
    task, group = await _public_family(session)
    rewards = [1.0] * 10 + [0.5] * 15
    for index, reward in enumerate(rewards):
        await _trial(
            session,
            group,
            task,
            reward=reward,
            finished_at=datetime(2026, 10, 1, tzinfo=UTC) + timedelta(minutes=index),
        )
    await _project(session, task)

    page = await _page(client, task, OWNER, 20)

    assert len(page["items"]) == 20 and page["has_more"] is True
    [total] = page["configurations"]
    assert (total["trial_count"], total["graded_count"], total["success_count"]) == (
        25,
        25,
        10,
    )
    assert total["best_reward"] == 1.0
    assert total["pass_at_k"] == binary_pass_at_k(
        [[True] * 10 + [False] * 15], include_pass_at_1=True
    )
    digests = {
        configuration["digest"]
        for row in page["items"]
        for configuration in row["evaluation_configurations"]
    }
    assert digests == {total["configuration_digest"]}
    assert page["scores_updating"] is False and page["scores_stale"] is False


async def test_another_users_owner_only_run_counts_only_for_its_owner(
    client, session, users
):
    """A stranger's owner-only run joins its owner's totals and no one else's."""
    task, group = await _public_family(session)
    await _trial(session, group, task, reward=1.0)
    hidden, hidden_trial = await _trial(
        session, group, task, reward=0.0, submitted_by=STRANGER
    )
    # Ingest's shape for an owner-only run: the job config flag and the trial's own.
    hidden.harbor_job_config = {"owner_only": True}
    hidden_trial.owner_only = True
    await session.flush()
    await _project(session, task)

    [for_owner] = (await _page(client, task, OWNER, 20))["configurations"]
    [for_stranger] = (await _page(client, task, STRANGER, 20))["configurations"]

    assert (for_owner["trial_count"], for_owner["success_count"]) == (1, 1)
    assert (for_stranger["trial_count"], for_stranger["success_count"]) == (2, 1)


async def test_a_regraded_run_is_listed_once_with_its_grade_count(
    client, session, users
):
    """A regrade is a second grade of the same run, not a second run."""
    task, group = await _public_family(session)
    _job, original = await _trial(session, group, task, reward=0.2)
    regrade_job, regraded = await _regrade(
        session,
        group,
        task,
        original,
        reward=0.9,
        status=RunStatus.SUCCEEDED,
        at=datetime.now(UTC),
    )
    await _project(session, task)

    page = await _page(client, task, OWNER, 20)

    assert [row["job_id"] for row in page["items"]] == [str(regrade_job.job_id)]
    assert page["grade_counts"] == {str(regraded.trial_id): 2}
    [total] = page["configurations"]
    assert (total["trial_count"], total["best_reward"]) == (1, 0.9)
    assert total["best_trial_id"] == str(regraded.trial_id)


async def test_another_judges_grading_is_neither_a_run_nor_a_grade_of_the_list(
    client, session, users
):
    """Another judge's grading is not another run: the list keeps the counted run once
    with its score, and its grade count includes every grading of the run."""
    task, group = await _public_family(session)
    _job, original = await _trial(session, group, task, reward=0.2)
    regrade_job, regraded = await _regrade(
        session,
        group,
        task,
        original,
        reward=0.9,
        status=RunStatus.SUCCEEDED,
        at=datetime.now(UTC),
    )
    other_job, _other = await _regrade(
        session,
        group,
        task,
        original,
        reward=0.1,
        status=RunStatus.SUCCEEDED,
        at=datetime.now(UTC) + timedelta(minutes=1),
    )
    # retry_grading_job's shape for Add a judge: a regrade job, purpose additional.
    other_job.grading_purpose = ADDITIONAL_GRADING
    await session.flush()
    await _project(session, task)

    page = await _page(client, task, OWNER, 20)

    assert [row["job_id"] for row in page["items"]] == [str(regrade_job.job_id)]
    assert page["grade_counts"] == {str(regraded.trial_id): 3}
    [total] = page["configurations"]
    assert (total["trial_count"], total["best_reward"]) == (1, 0.9)


async def test_queued_and_failed_families_are_flagged(client, session, users):
    """Totals still being stored say so, and so do totals whose update failed."""
    session.info["score_projector"] = False
    task, group = await _public_family(session)
    await _trial(session, group, task, reward=1.0)
    await _project(session, task)
    with statement_log(session) as statements:
        assert (await _page(client, task, OWNER, 20))["scores_updating"] is False
    assert status_read_first(statements)

    session.add(ScoreRefreshQueue(task_org=task.org, task_name=task.name))
    await session.flush()
    assert (await _page(client, task, OWNER, 20))["scores_updating"] is True

    session.add(
        ScoreRefreshQueue(
            task_org=task.org,
            task_name=task.name,
            failed_at=datetime.now(UTC),
            last_error="boom",
        )
    )
    await session.flush()
    assert (await _page(client, task, OWNER, 20))["scores_stale"] is True


async def test_a_regrade_the_viewer_cannot_see_is_not_counted(client, session, users):
    """A stranger's owner-only regrade between two visible grades adds nothing."""
    task, group = await _public_family(session)
    _job, original = await _trial(session, group, task, reward=0.2)
    now = datetime.now(UTC)
    hidden_job, hidden = await _regrade(
        session,
        group,
        task,
        original,
        reward=0.5,
        status=RunStatus.SUCCEEDED,
        at=now - timedelta(hours=1),
    )
    hidden_job.submitted_by = STRANGER
    hidden_job.harbor_job_config = {"owner_only": True}
    hidden.submitted_by = STRANGER
    hidden.owner_only = True
    _latest_job, latest = await _regrade(
        session, group, task, original, reward=0.9, status=RunStatus.SUCCEEDED, at=now
    )
    await session.flush()
    await _project(session, task)

    page = await _page(client, task, OWNER, 20)

    assert page["grade_counts"] == {str(latest.trial_id): 2}


async def test_a_run_the_list_cannot_show_is_not_totalled(client, session, users):
    """An imported run with no job task is never listed, so it adds nothing."""
    task, group = await _public_family(session)
    await _trial(session, group, task, reward=1.0)
    imported, _trial_row = await _trial(session, group, task, reward=0.0, member=False)
    # Ingest's shape for an imported Harbor job directory: no job-level task.
    imported.task_id = None
    await session.flush()
    await _project(session, task)

    [total] = (await _page(client, task, OWNER, 20))["configurations"]

    assert (total["trial_count"], total["success_count"]) == (1, 1)
