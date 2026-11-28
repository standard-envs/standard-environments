"""A comparison's verdict following its real jobs through the score drain."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from run_groups_api_support import USER, _comparison, _versioned_codex_launch
from test_campaign_cells import _finish, _grading, _land, _replacement, _trial

from ge_api.analysis_targets import (
    AnalysisStatus,
    AnalysisTarget,
    IssueState,
    MeasuredVerdict,
)
from ge_api.db.tables import (
    Analysis,
    ComparisonOrigin,
    ComparisonVerdict,
    CustomBenchmark,
    ImprovementIssue,
    JobSubmission,
    RunGroup,
    RunGroupJob,
    Task,
)
from ge_api.services.analyses import AnalysisTargetSpec
from ge_api.services.comparison_verdict_reads import (
    measured_by_issue,
    measured_for_analysis,
)
from ge_api.services.comparison_verdicts import (
    _siblings,
    measure_comparison,
    reconcile_comparisons,
)
from ge_api.services.custom_benchmarks import append_owned_tasks
from ge_api.services.improvement_issues import issue_context, readable_issue
from ge_api.testing import as_user
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

VERSIONS = ("0.156.1", "0.155.0", "0.154.0")
OTHER = "dev-reviewer"
ADMIN = "dev-admin"


def _principal() -> Principal:
    """The launcher, as the services read them."""
    return Principal(user_id=USER, role=Role.CONTRIBUTOR)


async def _launched(client, session, fake_catalogs, *, tasks=3, arms=2):
    """A launched comparison: its id and each arm's jobs by task, baseline first."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=tasks
    )
    runs = [{"harness_versions": {"codex": version}} for version in VERSIONS[:arms]]
    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(request, "verdicts", *runs),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    return UUID(created.json()["comparison_id"]), await _arms(session, created)


async def _arms(session, created) -> list[list[JobSubmission]]:
    """Each arm's jobs by task, baseline first, from a comparison launch's answer."""
    jobs = []
    for group in created.json()["groups"]:
        rows = await session.scalars(
            sa.select(JobSubmission)
            .join(RunGroupJob, RunGroupJob.job_id == JobSubmission.job_id)
            .where(RunGroupJob.group_id == UUID(group["group_id"]))
            .order_by(JobSubmission.task_id)
        )
        jobs.append(list(rows))
    return jobs


async def _verdicts(
    session, comparison_id
) -> dict[tuple[UUID, str], ComparisonVerdict]:
    """The stored rows by sibling and measure, as committed."""
    rows = await session.scalars(
        sa.select(ComparisonVerdict)
        .where(ComparisonVerdict.comparison_id == comparison_id)
        .execution_options(populate_existing=True)
    )
    return {(row.group_id, row.measure): row for row in rows}


async def _reward(session, comparison_id, group: JobSubmission) -> ComparisonVerdict:
    """The mean-reward row of the sibling *group* holds a job of."""
    group_id = await session.scalar(
        sa.select(RunGroupJob.group_id).where(RunGroupJob.job_id == group.job_id)
    )
    return (await _verdicts(session, comparison_id))[(group_id, "reward")]


async def _land_arm(session, jobs, rewards) -> list:
    """Land one trial per job with the given rewards."""
    return [
        await _land(session, job, reward=reward)
        for job, reward in zip(jobs, rewards, strict=True)
    ]


async def _group_of(session, job: JobSubmission) -> RunGroup:
    """The run group holding *job*."""
    return await session.get(
        RunGroup,
        await session.scalar(
            sa.select(RunGroupJob.group_id).where(RunGroupJob.job_id == job.job_id)
        ),
    )


async def _raised(session, group, state=IssueState.OPEN, **columns):
    """An issue a ready analysis of *group* raised on its benchmark."""
    now = datetime.now(UTC)
    analysis = Analysis(
        analysis_id=uuid4(),
        target_kind=AnalysisTarget.RUN_GROUP,
        group_id=group.group_id,
        producer="run-analysis@0.12.0",
        status=AnalysisStatus.READY,
        manifest_digest="sha256:" + "a" * 64,
        file_count=1,
        unpacked_bytes=1,
        ended_at=now,
        **({"submitted_by": USER} | columns),
    )
    session.add(analysis)
    await session.flush()
    issue = ImprovementIssue(
        issue_id=uuid4(),
        dataset_id=group.dataset_id,
        custom_benchmark_id=group.custom_benchmark_id,
        origin_analysis_id=analysis.analysis_id,
        suggestion_id="s1",
        suggestion={"change": "ask first"},
        tasks=[],
        state=state,
        first_seen_at=now,
        last_seen_at=now,
    )
    session.add(issue)
    await session.commit()
    return issue


async def _issue(session, comparison_id, group_job, state=IssueState.OPEN):
    """An issue on the comparison's dataset, named as its origin."""
    group = await _group_of(session, group_job)
    issue = await _raised(session, group, state)
    session.add(
        ComparisonOrigin(
            comparison_id=comparison_id,
            baseline_group_id=group.group_id,
            analysis_id=issue.origin_analysis_id,
            issue_id=issue.issue_id,
        )
    )
    await session.commit()
    return issue


async def _launch_with_origin(client, session, fake_catalogs, build_origin):
    """A second comparison on the first's benchmark, naming what *build_origin* returns
    for that first group; answers the new comparison's id."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=2
    )
    runs = [{"harness_versions": {"codex": version}} for version in VERSIONS[:2]]
    first = await client.post(
        "/run-groups/comparisons",
        json=_comparison(request, "first", *runs),
        headers=as_user(USER),
    )
    assert first.status_code == 202, first.text
    group = await session.get(RunGroup, UUID(first.json()["groups"][0]["group_id"]))
    second = await client.post(
        "/run-groups/comparisons",
        json={
            **_comparison(request, "second", *runs),
            "origin": await build_origin(group),
        },
        headers=as_user(USER),
    )
    assert second.status_code == 202, second.text
    return UUID(second.json()["comparison_id"])


async def test_a_verdict_lands_with_the_last_job_and_not_before(
    client, session, users, fake_catalogs
) -> None:
    """A part-finished comparison must show nothing rather than a partial verdict."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)

    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit[:2], [0.7, 0.8])
    assert await _verdicts(session, comparison_id) == {}

    await _land(session, edit[2], reward=0.75)

    row = await _reward(session, comparison_id, edit[0])
    assert row.verdict == MeasuredVerdict.IMPROVED
    assert row.tasks == 3 and row.wins == 3 and row.losses == 0
    assert row.baseline_group_id == await session.scalar(
        sa.select(RunGroupJob.group_id).where(RunGroupJob.job_id == base[0].job_id)
    )


async def test_the_baseline_is_the_first_arm_launched_whatever_lands_first(
    client, session, users, fake_catalogs
) -> None:
    """Finish order must not flip which arm the deltas are measured against."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)

    await _land_arm(session, edit, [0.7, 0.8, 0.75])
    await _land_arm(session, base, [0.2, 0.3, 0.1])

    row = await _reward(session, comparison_id, edit[0])
    assert row.delta > 0


async def test_a_failed_arm_task_leaves_too_few_tasks(
    client, session, users, fake_catalogs
) -> None:
    """Only scored tasks pair, so one failure can leave nothing to compare."""
    comparison_id, (base, edit) = await _launched(
        client, session, fake_catalogs, tasks=2
    )

    await _land_arm(session, base, [0.2, 0.3])
    await _land(session, edit[0], reward=0.9)
    await _finish(session, edit[1], RunStatus.FAILED)

    row = await _reward(session, comparison_id, edit[0])
    assert row.verdict == MeasuredVerdict.TOO_FEW
    assert row.tasks == 1 and row.delta is None


async def test_a_regrade_recomputes_the_verdict(
    client, session, users, fake_catalogs
) -> None:
    """A grading job writes new rewards, so the old verdict must not survive it."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    trials = await _land_arm(session, edit, [0.7, 0.8, 0.75])
    before = await _reward(session, comparison_id, edit[0])
    assert before.verdict == MeasuredVerdict.IMPROVED
    original = before.delta

    regrades = [
        await _grading(session, job, trial)
        for job, trial in zip(edit, trials, strict=True)
    ]
    for grading in regrades:
        await _land(session, grading, reward=0.25)

    row = await _reward(session, comparison_id, edit[0])
    assert row.delta < original
    assert row.verdict != MeasuredVerdict.IMPROVED


# Review finding (passes on the base commit, so it proves no fix) does not hold as a
# defect: it is the coverage PR 2773's review found missing, and it fails once
# `_mark_member_boards` stops following comparisons.
async def test_a_member_write_remeasures_a_regrade_its_transaction_left_queued(
    client, session, users, fake_catalogs
) -> None:
    """PR 2773 review: a member write projects with its follow deferred to after the
    marks, so the comparison its projected regrade belongs to is measured there too."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    trials = await _land_arm(session, edit, [0.7, 0.8, 0.75])
    before = await _reward(session, comparison_id, edit[0])
    assert before.verdict == MeasuredVerdict.IMPROVED
    original = before.delta
    task = await session.get(Task, base[0].task_id)
    owner = task.contributor_id
    draft = CustomBenchmark(
        owner_id=owner,
        name=f"draft-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(draft)
    for job, trial in zip(edit, trials, strict=True):
        grading = await _grading(session, job, trial)
        await _trial(session, grading, reward=0.25)
        grading.status = grading.terminal_status = RunStatus.SUCCEEDED
    # Uncommitted, the regrades' score rows wait in this transaction for its drain.
    await session.flush()

    await append_owned_tasks(
        session,
        Principal(user_id=owner, role=Role.CONTRIBUTOR),
        draft.benchmark_id,
        [(task.task_id, task.digest)],
    )

    row = await _reward(session, comparison_id, edit[0])
    assert row.delta < original
    assert row.verdict != MeasuredVerdict.IMPROVED


async def test_a_retry_replaces_the_failed_trial_in_the_verdict(
    client, session, users, fake_catalogs
) -> None:
    """A retried task counts once, by its replacement, and waits for it to land."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit[:2], [0.7, 0.8])
    failed = await _trial(session, edit[2], reward=None, exception="AgentTimeoutError")
    replacement = await _replacement(session, edit[2], failed)
    assert await _verdicts(session, comparison_id) == {}

    await _finish(session, edit[2], RunStatus.FAILED)
    assert await _verdicts(session, comparison_id) == {}
    await _land(session, replacement, reward=0.75)

    row = await _reward(session, comparison_id, edit[0])
    assert row.tasks == 3 and row.verdict == MeasuredVerdict.IMPROVED


async def test_cost_is_read_lower_is_better_from_the_stored_metric(
    client, session, users, fake_catalogs
) -> None:
    """Cost takes its direction from the registry row: a cheaper arm reads improved."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    for jobs, costs in ((base, [2.0, 2.2, 2.1]), (edit, [1.0, 1.3, 1.1])):
        for job, cost in zip(jobs, costs, strict=True):
            trial = await _trial(session, job, reward=0.5)
            trial.cost_usd = cost
            trial.cost_measurement_source = CostMeasurementSource.ATIF_FINAL_METRICS
            await _finish(session, job)

    rows = await _verdicts(session, comparison_id)
    (cost,) = [row for (_, key), row in rows.items() if key == "cost_usd"]
    assert cost.verdict == MeasuredVerdict.IMPROVED and cost.delta < 0


async def test_pass_at_k_is_its_own_line_over_the_mean_reward(
    client, session, users, fake_catalogs
) -> None:
    """Pass@0.5 is read off each task's mean, beside reward, never in place of it."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)

    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])

    rows = await _verdicts(session, comparison_id)
    assert {key for _, key in rows} == {"reward", "pass@0.5", "cost_usd"}
    (line,) = [row for (_, key), row in rows.items() if key == "pass@0.5"]
    assert line.delta == 1.0


async def test_an_improvement_resolves_the_issue_the_comparison_came_from(
    client, session, users, fake_catalogs
) -> None:
    """The loop closes here: a measured gain resolves the issue it set out to fix."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    issue = await _issue(session, comparison_id, base[0])

    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])

    await session.refresh(issue)
    assert issue.state == IssueState.RESOLVED


async def test_a_regression_reopens_a_resolved_issue(
    client, session, users, fake_catalogs
) -> None:
    """A later comparison can undo a resolution, so state follows the evidence."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    issue = await _issue(session, comparison_id, base[0], IssueState.RESOLVED)

    await _land_arm(session, base, [0.7, 0.8, 0.75])
    await _land_arm(session, edit, [0.2, 0.3, 0.1])

    await session.refresh(issue)
    assert issue.state == IssueState.OPEN


async def test_a_regrade_of_an_older_comparison_leaves_the_newer_result_standing(
    client, session, users, fake_catalogs
) -> None:
    """The comparison launched last has the last word on an issue both of them test."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=3
    )
    runs = [{"harness_versions": {"codex": version}} for version in VERSIONS[:2]]
    older, newer = [
        await client.post(
            "/run-groups/comparisons",
            json=_comparison(request, key, *runs),
            headers=as_user(USER),
        )
        for key in ("older", "newer")
    ]
    old_base, old_edit = await _arms(session, older)
    new_base, new_edit = await _arms(session, newer)
    issue = await _issue(session, UUID(older.json()["comparison_id"]), old_base[0])
    later = await _group_of(session, new_base[0])
    # The suite's requests share one transaction; each launch has its own in production.
    later.created_at += timedelta(hours=1)
    session.add(
        ComparisonOrigin(
            comparison_id=UUID(newer.json()["comparison_id"]),
            baseline_group_id=later.group_id,
            issue_id=issue.issue_id,
        )
    )
    await session.commit()

    await _land_arm(session, old_base, [0.7, 0.8, 0.75])
    trials = await _land_arm(session, old_edit, [0.2, 0.3, 0.1])
    await _land_arm(session, new_base, [0.2, 0.3, 0.1])
    await _land_arm(session, new_edit, [0.7, 0.8, 0.75])
    await session.refresh(issue)
    assert issue.state == IssueState.RESOLVED

    await _land(session, await _grading(session, old_edit[0], trials[0]), reward=0.15)

    await session.refresh(issue)
    assert issue.state == IssueState.RESOLVED


async def test_a_regrade_that_changes_no_verdict_leaves_the_issue_alone(
    client, session, users, fake_catalogs
) -> None:
    """An analyst may have spoken since; the same result is not new evidence."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    issue = await _issue(session, comparison_id, base[0])
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    trials = await _land_arm(session, edit, [0.7, 0.8, 0.75])
    await session.refresh(issue)
    assert issue.state == IssueState.RESOLVED
    issue.state = IssueState.OPEN
    await session.commit()

    await _land(session, await _grading(session, edit[0], trials[0]), reward=0.72)

    assert (await _reward(session, comparison_id, edit[0])).delta is not None
    await session.refresh(issue)
    assert issue.state == IssueState.OPEN


async def test_too_few_tasks_leaves_the_issue_where_it_stood(
    client, session, users, fake_catalogs
) -> None:
    """Too few tasks says nothing, so it must not move a resolved issue either way."""
    comparison_id, (base, edit) = await _launched(
        client, session, fake_catalogs, tasks=1
    )
    issue = await _issue(session, comparison_id, base[0], IssueState.RESOLVED)

    await _land_arm(session, base, [0.2])
    await _land_arm(session, edit, [0.9])

    await session.refresh(issue)
    assert issue.state == IssueState.RESOLVED


async def test_an_arm_that_lost_tasks_leaves_the_issue_where_it_stood(
    client, session, users, fake_catalogs
) -> None:
    """An arm's finished tasks can show a gain while its failed ones hide a loss."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    issue = await _issue(session, comparison_id, base[0])

    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit[:2], [0.7, 0.8])
    await _finish(session, edit[2], RunStatus.FAILED)
    await measure_comparison(session, comparison_id)
    await session.commit()

    assert (await _reward(session, comparison_id, edit[0])).tasks == 2
    await session.refresh(issue)
    assert issue.state == IssueState.OPEN


async def test_a_dismissed_issue_stays_dismissed(
    client, session, users, fake_catalogs
) -> None:
    """A person's dismissal outranks a measurement."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    issue = await _issue(session, comparison_id, base[0], IssueState.DISMISSED)

    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])

    await session.refresh(issue)
    assert issue.state == IssueState.DISMISSED


async def test_a_sibling_that_did_not_gain_keeps_the_issue_open(
    client, session, users, fake_catalogs
) -> None:
    """One gaining sibling is not enough: every arm has to gain to resolve an issue."""
    comparison_id, (base, good, flat) = await _launched(
        client, session, fake_catalogs, arms=3
    )
    issue = await _issue(session, comparison_id, base[0])

    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, good, [0.7, 0.8, 0.75])
    await _land_arm(session, flat, [0.1, 0.4, 0.1])

    await session.refresh(issue)
    assert issue.state == IssueState.OPEN


async def test_a_launch_records_the_issue_and_analysis_it_names(
    client, session, users, fake_catalogs
) -> None:
    """The origin row is what lets a verdict find its issue once the jobs land."""
    raised = {}

    async def origin(group):
        """Raise an issue on the first arm and name it with its report."""
        raised["issue"] = await _raised(session, group)
        return {
            "issue_id": str(raised["issue"].issue_id),
            "analysis_id": str(raised["issue"].origin_analysis_id),
        }

    comparison_id = await _launch_with_origin(client, session, fake_catalogs, origin)

    row = await session.get(ComparisonOrigin, comparison_id)
    assert row.issue_id == raised["issue"].issue_id
    assert row.analysis_id == raised["issue"].origin_analysis_id
    assert row.baseline_group_id == (await _siblings(session, comparison_id))[0]


async def test_an_origin_the_launcher_cannot_read_is_dropped_and_the_launch_stands(
    client, session, users, fake_catalogs
) -> None:
    """An unreadable origin is dropped without a refusal, so the launch still runs."""

    async def origin(group):
        """Name an owner-only issue of another user."""
        hidden = await _raised(session, group, submitted_by=OTHER, owner_only=True)
        return {
            "issue_id": str(hidden.issue_id),
            "analysis_id": str(hidden.origin_analysis_id),
        }

    comparison_id = await _launch_with_origin(client, session, fake_catalogs, origin)

    assert await session.get(ComparisonOrigin, comparison_id) is None


async def test_an_issue_of_another_benchmark_is_not_an_origin(
    client, session, users, fake_catalogs
) -> None:
    """A verdict may only move an issue of the benchmark these runs were on."""

    async def origin(group):
        """Name an issue moved onto a different benchmark."""
        issue = await _raised(session, group)
        elsewhere = CustomBenchmark(
            owner_id=USER,
            name="elsewhere",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        session.add(elsewhere)
        await session.flush()
        issue.dataset_id, issue.custom_benchmark_id = None, elsewhere.benchmark_id
        await session.commit()
        return {"issue_id": str(issue.issue_id)}

    comparison_id = await _launch_with_origin(client, session, fake_catalogs, origin)

    assert await session.get(ComparisonOrigin, comparison_id) is None


async def test_a_rerun_keeps_its_sources_origin(
    client, session, users, fake_catalogs
) -> None:
    """A rerun measures the same change, so its verdict lands on the same issue."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    issue = await _issue(session, comparison_id, base[0])
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])

    rerun = await client.post(
        f"/run-groups/{(await _group_of(session, base[0])).group_id}/rerun",
        json={"idempotency_key": "again"},
        headers=as_user(USER),
    )

    assert rerun.status_code == 202, rerun.text
    again = UUID(rerun.json()["comparison_id"])
    assert again != comparison_id
    row = await session.get(ComparisonOrigin, again)
    assert row.issue_id == issue.issue_id
    assert row.baseline_group_id == (await _siblings(session, again))[0]


async def test_the_verdict_route_answers_each_sibling_mean_reward_first(
    client, session, users, fake_catalogs
) -> None:
    """Pages render rows in route order, so mean reward has to come first."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])
    group = await _group_of(session, base[0])

    read = await client.get(
        f"/run-groups/{group.group_id}/verdicts", headers=as_user(USER)
    )

    assert read.status_code == 200, read.text
    rows = read.json()
    assert [row["measure"] for row in rows] == ["reward", "pass@0.5", "cost_usd"]
    assert rows[0]["label"] == "Mean reward"
    assert rows[0]["comparison_id"] == str(comparison_id)
    assert rows[0]["verdict"] == "improved"


async def test_a_group_nobody_else_reads_keeps_its_verdicts(
    client, session, users, fake_catalogs
) -> None:
    """A reader who cannot read the group gets a 404, not an empty verdict list."""
    _, (base, edit) = await _launched(client, session, fake_catalogs)
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])
    group = await _group_of(session, base[0])

    read = await client.get(
        f"/run-groups/{group.group_id}/verdicts", headers=as_user(OTHER)
    )

    assert read.status_code == 404


async def test_a_reader_of_both_groups_sees_no_verdict_over_a_trial_hidden_from_them(
    client, session, users, fake_catalogs
) -> None:
    """A verdict is computed from both arms' trials; one hidden trial withholds it."""
    _, (base, edit) = await _launched(client, session, fake_catalogs)
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    trials = await _land_arm(session, edit, [0.7, 0.8, 0.75])
    group = await _group_of(session, base[0])
    route = f"/run-groups/{group.group_id}/verdicts"
    shown = await client.get(route, headers=as_user(ADMIN))
    assert shown.status_code == 200, shown.text
    assert shown.json() != []

    trials[0].owner_only = True
    await session.commit()

    read = await client.get(route, headers=as_user(ADMIN))

    assert read.status_code == 200, read.text
    assert read.json() == []


async def test_a_hidden_sibling_withholds_the_readable_siblings_verdicts(
    client, session, users, fake_catalogs
) -> None:
    """Holm adjusts each sibling's p by the others', so a readable sibling's number
    carries a hidden one's p and the whole family is withheld."""
    comparison_id, (base, shown, hidden) = await _launched(
        client, session, fake_catalogs, arms=3
    )
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, shown, [0.7, 0.8, 0.75])
    trials = await _land_arm(session, hidden, [0.72, 0.82, 0.77])
    rows = await _verdicts(session, comparison_id)
    readable = (await _group_of(session, shown[0])).group_id
    private = (await _group_of(session, hidden[0])).group_id
    # The hidden sibling's smaller p, doubled, is the shown sibling's adjusted p.
    assert rows[(readable, "reward")].p_holm == rows[(private, "reward")].p_holm
    trials[0].owner_only = True
    await session.commit()
    route = f"/run-groups/{(await _group_of(session, base[0])).group_id}/verdicts"

    read = await client.get(route, headers=as_user(ADMIN))

    assert read.status_code == 200, read.text
    assert read.json() == []


async def test_an_issue_shows_no_verdict_whose_family_holds_an_unread_sibling(
    client, session, users, fake_catalogs
) -> None:
    """The issue panel's rows come from the same family, so they are withheld too."""
    comparison_id, (base, shown, hidden) = await _launched(
        client, session, fake_catalogs, arms=3
    )
    issue = await _issue(session, comparison_id, base[0])
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, shown, [0.7, 0.8, 0.75])
    await _land_arm(session, hidden, [0.72, 0.82, 0.77])
    (await _group_of(session, hidden[0])).submitted_by = OTHER
    await session.commit()

    measured = await measured_by_issue(session, _principal(), [issue.issue_id])

    assert measured == {}


async def test_an_analysis_stages_no_verdict_whose_family_holds_an_unread_sibling(
    client, session, users, fake_catalogs
) -> None:
    """An analysis's own comparisons read through the same family check."""
    comparison_id, (base, shown, hidden) = await _launched(
        client, session, fake_catalogs, arms=3
    )
    group = await _group_of(session, base[0])
    report = (await _raised(session, group)).origin_analysis_id
    session.add(
        ComparisonOrigin(
            comparison_id=comparison_id,
            baseline_group_id=group.group_id,
            analysis_id=report,
        )
    )
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, shown, [0.7, 0.8, 0.75])
    await _land_arm(session, hidden, [0.72, 0.82, 0.77])
    (await _group_of(session, hidden[0])).submitted_by = OTHER
    await session.commit()

    assert await measured_for_analysis(session, _principal(), report) == []


async def test_an_issue_shows_the_verdict_measured_on_it(
    client, session, users, fake_catalogs
) -> None:
    """An issue's view carries every measure of the comparison launched from it."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    issue = await _issue(session, comparison_id, base[0])
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])

    view = await readable_issue(session, _principal(), issue.issue_id)

    assert {row.measure for row in view.measured} == {"reward", "pass@0.5", "cost_usd"}
    assert view.measured[0].comparison_id == comparison_id


async def test_a_reader_of_only_the_issue_sees_no_verdict_of_runs_they_cannot_read(
    client, session, users, fake_catalogs
) -> None:
    """A verdict shows both arms' numbers, so it needs both arms readable."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    issue = await _issue(session, comparison_id, base[0])
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])
    edited = await _group_of(session, edit[0])
    edited.submitted_by = OTHER
    await session.commit()

    measured = await measured_by_issue(session, _principal(), [issue.issue_id])

    assert measured == {}


async def test_the_next_analysis_is_handed_the_measured_verdict_beside_the_issue(
    client, session, users, fake_catalogs
) -> None:
    """The analyst must see the app's number so it cannot contradict it unread."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    issue = await _issue(session, comparison_id, base[0])
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])
    group = await _group_of(session, edit[0])

    staged = await issue_context(
        session,
        _principal(),
        AnalysisTargetSpec(kind=AnalysisTarget.RUN_GROUP, group_id=group.group_id),
        previous_analysis_id=None,
        recommendations=None,
    )

    (known,) = staged["known_issues"]
    assert known["id"] == f"issue:{issue.issue_id}"
    assert known["measured"][0]["label"] == "Mean reward"
    assert known["measured"][0]["verdict"] == "improved"
    assert known["measured"][0]["group_id"]


async def test_a_picked_issues_verdict_stands_on_its_suggestion(
    client, session, users, fake_catalogs
) -> None:
    """A suggestion picked from an issue carries that issue's verdict with it."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    issue = await _issue(session, comparison_id, base[0])
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])
    group = await _group_of(session, edit[0])

    staged = await issue_context(
        session,
        _principal(),
        AnalysisTargetSpec(kind=AnalysisTarget.RUN_GROUP, group_id=group.group_id),
        previous_analysis_id=issue.origin_analysis_id,
        recommendations={"schema": 1, "suggestions": [{"id": "s1", "change": "x"}]},
    )

    assert staged["suggestions"][0]["measured"][0]["verdict"] == "improved"


async def test_a_launch_from_a_report_alone_hands_its_verdict_to_the_next_analysis(
    client, session, users, fake_catalogs
) -> None:
    """With no issue to stand beside, the verdict sits at the top of the context."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    group = await _group_of(session, base[0])
    report = (await _raised(session, group)).origin_analysis_id
    session.add(
        ComparisonOrigin(
            comparison_id=comparison_id,
            baseline_group_id=group.group_id,
            analysis_id=report,
        )
    )
    await session.commit()
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])

    staged = await issue_context(
        session,
        _principal(),
        AnalysisTargetSpec(
            kind=AnalysisTarget.RUN_GROUP,
            group_id=(await _group_of(session, edit[0])).group_id,
        ),
        previous_analysis_id=report,
        recommendations={"schema": 1, "suggestions": []},
    )

    assert staged["measured"][0]["label"] == "Mean reward"


async def test_the_reconcile_measures_what_a_drain_missed(
    client, session, users, fake_catalogs
) -> None:
    """The sweep is the safety net for a drain that died, and it writes only once."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])
    await session.execute(sa.delete(ComparisonVerdict))
    await session.commit()

    assert await reconcile_comparisons(session) == 1

    assert await _verdicts(session, comparison_id) != {}
    assert await reconcile_comparisons(session) == 0


async def test_the_reconcile_leaves_a_running_comparison_alone(
    client, session, users, fake_catalogs
) -> None:
    """A sweep over a running comparison must not write a partial verdict."""
    comparison_id, (base, _edit) = await _launched(client, session, fake_catalogs)
    await _land_arm(session, base, [0.2, 0.3, 0.1])

    assert await reconcile_comparisons(session) == 0
    assert await measure_comparison(session, comparison_id) is False
