"""Refine from an issue: a conversation starts from its reports and trials."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from leaderboard_groups_support import seed_comparison_evidence
from test_plugin_runs_api import ADMIN
from test_task_qa_api import qa as qa  # noqa: F401

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget, IssueState
from ge_api.db.tables import (
    Analysis,
    AnalysisAttempt,
    AnalysisJob,
    ImprovementIssue,
    RunGroup,
    RunGroupJob,
    Task,
    Trial,
)
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.testing import as_user

DIGEST = "sha256:" + "a" * 64
NOW = datetime(2026, 11, 1, tzinfo=UTC)


async def _trials(session, group: RunGroup) -> list[Trial]:
    """The trials of *group*, one per task of the fixture."""
    return list(
        await session.scalars(
            sa.select(Trial)
            .join(RunGroupJob, RunGroupJob.job_id == Trial.job_id)
            .where(RunGroupJob.group_id == group.group_id)
            .order_by(Trial.trial_id)
        )
    )


async def _report(session, group: RunGroup, trials: list[Trial], *, jobs_target=False):
    """A ready report over *trials*, its attempts as the results file records them."""
    analysis = Analysis(
        analysis_id=uuid4(),
        target_kind=AnalysisTarget.JOBS if jobs_target else AnalysisTarget.RUN_GROUP,
        group_id=None if jobs_target else group.group_id,
        producer="run-analysis@0.13.0",
        submitted_by=ADMIN,
        status=AnalysisStatus.READY,
        manifest_digest=DIGEST,
        file_count=1,
        unpacked_bytes=1,
        ended_at=NOW,
    )
    session.add(analysis)
    await session.flush()
    for position, trial in enumerate(trials):
        task = await session.get(Task, trial.task_id)
        session.add(
            AnalysisAttempt(
                analysis_id=analysis.analysis_id,
                position=position,
                trial_id=trial.trial_id,
                job_id=trial.job_id,
                group_id=None if jobs_target else group.group_id,
                task_id=task.task_id,
                task_name=f"{task.org}/{task.name}",
            )
        )
        if jobs_target:
            session.add(
                AnalysisJob(analysis_id=analysis.analysis_id, job_id=trial.job_id)
            )
    await session.flush()
    return analysis


async def _issue(session, analysis: Analysis, group: RunGroup, tasks: list[str]):
    """An issue *analysis* raised on *group*'s benchmark, on *tasks*."""
    issue = ImprovementIssue(
        issue_id=uuid4(),
        custom_benchmark_id=group.custom_benchmark_id,
        origin_analysis_id=analysis.analysis_id,
        suggestion_id="run:1",
        suggestion={
            "where": "agent_setup",
            "change": "Test each new input empty",
            "expect": "Fewer empty-input misses",
        },
        tasks=tasks,
        state=IssueState.OPEN,
        first_seen_at=NOW,
        last_seen_at=NOW,
    )
    session.add(issue)
    await session.commit()
    return issue


async def _name(session, trial: Trial) -> str:
    """The task name an attempt and an issue use for *trial*."""
    task = await session.get(Task, trial.task_id)
    return f"{task.org}/{task.name}"


async def _start(client, group: RunGroup, issue_id):
    """Ask where a refinement of the issue starts."""
    return await client.get(
        f"/task-qa/benchmarks/{group.custom_benchmark_id}/issues/{issue_id}/start",
        headers=as_user(ADMIN),
    )


async def test_an_issue_starts_from_its_report_and_only_its_tasks_trials(
    client,
    session,
    qa,  # noqa: F811
) -> None:
    """Refine gets the issue's evidence, not every trial the report read."""
    _, _, runs = await seed_comparison_evidence(session)
    group = runs[0]
    trials = await _trials(session, group)
    analysis = await _report(session, group, trials)
    issue = await _issue(session, analysis, group, [await _name(session, trials[0])])

    started = await _start(client, group, issue.issue_id)

    assert started.status_code == 200, started.text
    body = started.json()
    context = body["context"]
    assert context["issue_id"] == str(issue.issue_id)
    assert context["analysis_ids"] == [str(analysis.analysis_id)]
    assert context["trial_ids"] == [str(trials[0].trial_id)]
    assert context["selected_jobs"] == {str(group.group_id): [str(trials[0].job_id)]}
    assert (
        body["objective"]
        == "Test each new input empty Expected: Fewer empty-input misses"
    )
    assert body["title"] == "Refine: Test each new input empty"


async def test_the_started_evidence_opens_a_conversation_that_keeps_the_issue(
    client,
    session,
    qa,  # noqa: F811
) -> None:
    """The issue id is how the eventual verdict finds its way back to the issue."""
    _, _, runs = await seed_comparison_evidence(session)
    group = runs[0]
    trials = await _trials(session, group)
    analysis = await _report(session, group, trials)
    issue = await _issue(session, analysis, group, [await _name(session, trials[0])])
    body = (await _start(client, group, issue.issue_id)).json()

    created = await client.post(
        "/task-qa/sessions",
        json={
            "benchmark_id": str(group.custom_benchmark_id),
            "title": body["title"],
            "context": body["context"],
        },
        headers=as_user(ADMIN),
    )

    assert created.status_code == 201, created.text
    assert created.json()["context"]["issue_id"] == str(issue.issue_id)


async def test_changing_the_evidence_keeps_the_conversations_issue(
    client,
    session,
    qa,  # noqa: F811
) -> None:
    """An evidence edit sends no issue id, and that must not sever the link."""
    _, _, runs = await seed_comparison_evidence(session)
    group = runs[0]
    trials = await _trials(session, group)
    analysis = await _report(session, group, trials)
    issue = await _issue(session, analysis, group, [await _name(session, trials[0])])
    body = (await _start(client, group, issue.issue_id)).json()
    created = await client.post(
        "/task-qa/sessions",
        json={
            "benchmark_id": str(group.custom_benchmark_id),
            "context": body["context"],
        },
        headers=as_user(ADMIN),
    )
    row = created.json()
    edited = {key: value for key, value in body["context"].items() if key != "issue_id"}

    changed = await client.put(
        f"/task-qa/sessions/{row['session_id']}/context",
        json={"expected_revision": row["context_revision"], "context": edited},
        headers=as_user(ADMIN),
    )

    assert changed.status_code == 200, changed.text
    assert changed.json()["context"]["issue_id"] == str(issue.issue_id)


async def test_a_whole_run_issue_takes_everything_its_report_read(
    client,
    session,
    qa,  # noqa: F811
) -> None:
    """An issue naming no task concerns the whole run, so all its trials come."""
    _, _, runs = await seed_comparison_evidence(session)
    group = runs[0]
    trials = await _trials(session, group)
    analysis = await _report(session, group, trials)
    issue = await _issue(session, analysis, group, [])

    context = (await _start(client, group, issue.issue_id)).json()["context"]

    assert sorted(context["trial_ids"]) == sorted(str(t.trial_id) for t in trials)


async def test_a_jobs_report_brings_every_job_it_read_so_task_qa_can_open_it(
    client,
    session,
    qa,  # noqa: F811
) -> None:
    """Task QA opens a jobs report only with every job it read in the selection."""
    _, _, runs = await seed_comparison_evidence(session)
    group = runs[0]
    trials = await _trials(session, group)
    analysis = await _report(session, group, trials, jobs_target=True)
    issue = await _issue(session, analysis, group, [await _name(session, trials[0])])

    body = (await _start(client, group, issue.issue_id)).json()

    assert body["context"]["trial_ids"] == [str(trials[0].trial_id)]
    assert sorted(body["context"]["selected_jobs"][str(group.group_id)]) == sorted(
        str(t.job_id) for t in trials
    )
    created = await client.post(
        "/task-qa/sessions",
        json={
            "benchmark_id": str(group.custom_benchmark_id),
            "context": body["context"],
        },
        headers=as_user(ADMIN),
    )
    assert created.status_code == 201, created.text


async def test_a_jobs_report_leaves_out_a_job_no_run_group_holds(
    client,
    session,
    qa,  # noqa: F811
) -> None:
    """Task QA selects evidence by run group and opens a jobs report only with every
    job selected, so its held trials start the conversation without the report."""
    _, _, runs = await seed_comparison_evidence(session)
    group = runs[0]
    trials = await _trials(session, group)
    analysis = await _report(session, group, trials, jobs_target=True)
    await session.execute(
        sa.delete(RunGroupJob).where(RunGroupJob.job_id == trials[1].job_id)
    )
    issue = await _issue(session, analysis, group, [])

    context = (await _start(client, group, issue.issue_id)).json()["context"]

    assert str(trials[1].trial_id) not in context["trial_ids"]
    assert str(trials[0].trial_id) in context["trial_ids"]
    created = await client.post(
        "/task-qa/sessions",
        json={"benchmark_id": str(group.custom_benchmark_id), "context": context},
        headers=as_user(ADMIN),
    )
    assert created.status_code == 201, created.text
    assert context["analysis_ids"] == []


async def test_an_issue_of_another_benchmark_starts_nothing(
    client,
    session,
    qa,  # noqa: F811
) -> None:
    """The route is keyed by benchmark, so a mismatched pair reads as not found."""
    _, _, runs = await seed_comparison_evidence(session)
    group = runs[0]
    analysis = await _report(session, group, await _trials(session, group))
    issue = await _issue(session, analysis, group, [])

    answered = await client.get(
        f"/task-qa/benchmarks/{uuid4()}/issues/{issue.issue_id}/start",
        headers=as_user(ADMIN),
    )

    assert answered.status_code == 404


async def test_a_conversation_loses_the_link_to_an_issue_gone_from_its_benchmark(
    client,
    session,
    qa,  # noqa: F811
) -> None:
    """A deleted issue clears the link instead of refusing the conversation."""
    _, _, runs = await seed_comparison_evidence(session)
    group = runs[0]
    trials = await _trials(session, group)
    analysis = await _report(session, group, trials)
    issue = await _issue(session, analysis, group, [await _name(session, trials[0])])
    body = (await _start(client, group, issue.issue_id)).json()
    await session.delete(issue)
    await session.commit()

    created = await client.post(
        "/task-qa/sessions",
        json={
            "benchmark_id": str(group.custom_benchmark_id),
            "context": body["context"],
        },
        headers=as_user(ADMIN),
    )

    assert created.status_code == 201, created.text
    assert created.json()["context"]["issue_id"] is None
    row = await session.scalar(
        sa.select(TaskQaSession).where(
            TaskQaSession.session_id == created.json()["session_id"]
        )
    )
    assert row.context["issue_id"] is None
