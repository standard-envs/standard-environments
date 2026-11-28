"""Durable issues: who reads them, who sets them aside, and what the next analysis is
handed so the analyst keeps them alive."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from test_analyses_api import DIGEST, OWNER, STRANGER, _custom_run_group
from test_analyze_board_public import _dataset, _round
from test_custom_benchmark_rounds_api import _benchmark, _group, _trial

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget, IssueState
from ge_api.db.tables import (
    Analysis,
    AnalysisAttempt,
    AnalysisInputTrial,
    CompletedRound,
    ImprovementIssue,
    IssueVerdict,
    JobSubmission,
    RunGroup,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.analyses import AnalysisTargetSpec
from ge_api.services.improvement_issues import SAME_RUNS, issue_context
from ge_api.services.sync_reads import SyncResource, readable_resources
from ge_api.services.task_qa_tools import QaTools
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role

pytestmark = pytest.mark.usefixtures("users")

ADMIN = "dev-admin"
SEEN = datetime(2026, 10, 27, tzinfo=UTC)
CHANGE = {"where": "agent_setup", "change": "Test the edge", "expect": "Fewer misses"}


async def _analysis(
    session,  # noqa: ANN001
    group: RunGroup,
    *,
    by: str = OWNER,
    **columns: Any,
) -> Analysis:
    """A ready analysis of *group* launched by *by*."""
    analysis = Analysis(
        analysis_id=uuid4(),
        target_kind=AnalysisTarget.RUN_GROUP,
        group_id=group.group_id,
        producer="run-analysis@0.12.0",
        submitted_by=by,
        status=AnalysisStatus.READY,
        manifest_digest=DIGEST,
        file_count=1,
        unpacked_bytes=1,
        ended_at=SEEN,
        **columns,
    )
    session.add(analysis)
    await session.flush()
    return analysis


async def _issue(
    session,  # noqa: ANN001
    analysis: Analysis,
    group: RunGroup,
    *,
    state: IssueState = IssueState.OPEN,
    reason: str | None = None,
    tasks: list[str] | None = None,
    suggestion_id: str = "run:1",
) -> ImprovementIssue:
    """An issue *analysis* raised on *group*'s benchmark."""
    names = ["reviewer/ge-x540"] if tasks is None else tasks
    issue = ImprovementIssue(
        custom_benchmark_id=group.custom_benchmark_id,
        origin_analysis_id=analysis.analysis_id,
        suggestion_id=suggestion_id,
        suggestion={"id": suggestion_id, "task": "whole run", "tasks": names, **CHANGE},
        tasks=names,
        state=state,
        first_seen_at=SEEN,
        last_seen_at=SEEN,
        dismissed_reason=reason,
    )
    session.add(issue)
    await session.flush()
    return issue


async def _read_by(session, analysis: Analysis, *jobs: JobSubmission) -> None:  # noqa: ANN001
    """The attempts *analysis*'s report read, as projection keeps them."""
    session.add_all(
        AnalysisAttempt(
            analysis_id=analysis.analysis_id, position=position, job_id=job.job_id
        )
        for position, job in enumerate(jobs)
    )
    await session.flush()


async def _sibling(session, group: RunGroup, owner: str = OWNER) -> RunGroup:  # noqa: ANN001
    """A second run group on *group*'s benchmark."""
    other = await _custom_run_group(session, owner)
    other.custom_benchmark_id = group.custom_benchmark_id
    await session.flush()
    return other


def _spec(group: RunGroup) -> AnalysisTargetSpec:
    """A launch on *group*."""
    return AnalysisTargetSpec(kind=AnalysisTarget.RUN_GROUP, group_id=group.group_id)


def _who(user: str = OWNER, role: Role = Role.CONTRIBUTOR) -> Principal:
    """The launcher."""
    return Principal(user_id=user, role=role)


async def test_a_reader_lists_a_benchmarks_issues_with_their_verdict_trail(
    client, session
) -> None:
    """The panel's read: state, tasks, raising run group and verdicts, oldest first."""
    group = await _custom_run_group(session, OWNER)
    raised = await _analysis(session, group)
    issue = await _issue(session, raised, group)
    later = await _analysis(session, await _sibling(session, group))
    later.ended_at = datetime(2026, 10, 29, tzinfo=UTC)
    earlier = await _analysis(session, await _sibling(session, group))
    session.add_all(
        [
            IssueVerdict(
                issue_id=issue.issue_id,
                analysis_id=later.analysis_id,
                position=0,
                verdict="worse",
                evidence="More misses",
                configuration="a",
            ),
            IssueVerdict(
                issue_id=issue.issue_id,
                analysis_id=earlier.analysis_id,
                position=0,
                verdict="no_change",
                evidence="The same miss",
            ),
        ]
    )
    await session.commit()

    response = await client.get(
        f"/improvement-issues?custom_benchmark_id={group.custom_benchmark_id}",
        headers=as_user(OWNER),
    )

    assert response.status_code == 200, response.text
    [body] = response.json()
    assert (body["issue_id"], body["state"]) == (str(issue.issue_id), "open")
    assert body["tasks"] == ["reviewer/ge-x540"]
    assert (body["where"], body["change"]) == ("agent_setup", "Test the edge")
    assert body["group_id"] == str(group.group_id)
    assert body["may_dismiss"] is True
    assert [v["verdict"] for v in body["verdicts"]] == ["no_change", "worse"]


async def test_a_private_reports_issues_and_verdicts_reach_nobody_else(
    client, session
) -> None:
    """An issue follows the report that raised it, and a verdict the report that wrote
    it, so a reader of the issue sees none of a private analysis's trail."""
    shared_group = await _custom_run_group(session, OWNER)
    shared = await _analysis(session, shared_group, by=OWNER)
    issue = await _issue(session, shared, shared_group)
    hidden = await _analysis(
        session, await _sibling(session, shared_group), owner_only=True
    )
    session.add(
        IssueVerdict(
            issue_id=issue.issue_id,
            analysis_id=hidden.analysis_id,
            position=0,
            verdict="improved",
            evidence="From a private overlay",
        )
    )
    await session.commit()
    url = f"/improvement-issues?custom_benchmark_id={shared_group.custom_benchmark_id}"

    stranger = await client.get(url, headers=as_user(STRANGER))
    assert stranger.json() == []
    assert "private" in stranger.headers["cache-control"]
    admin = (await client.get(url, headers=as_user(ADMIN))).json()
    assert [row["verdicts"] for row in admin] == [[]]
    mine = (await client.get(url, headers=as_user(OWNER))).json()
    assert [v["verdict"] for v in mine[0]["verdicts"]] == ["improved"]


async def test_an_issue_hides_with_its_report_once_a_recorded_trial_is_gone(
    client, session
) -> None:
    """An issue is checked as its report is, so once a trial the report read has no row
    left, the admin loses the issue and the group's submitter keeps it."""
    group = await _custom_run_group(session, OWNER)
    report = await _analysis(session, group, by=OWNER)
    await _issue(session, report, group)
    await session.commit()
    url = f"/improvement-issues?custom_benchmark_id={group.custom_benchmark_id}"
    assert len((await client.get(url, headers=as_user(ADMIN))).json()) == 1

    session.add(AnalysisInputTrial(analysis_id=report.analysis_id, trial_id=uuid4()))
    await session.commit()
    assert (await client.get(url, headers=as_user(ADMIN))).json() == []
    assert len((await client.get(url, headers=as_user(OWNER))).json()) == 1


async def test_everyone_a_benchmark_is_shared_with_sees_one_state_and_why(
    client, session
) -> None:
    """A private benchmark's issue, its state and the verdict behind that state reach
    the people the benchmark is shared with."""
    group = await _custom_run_group(session, OWNER)
    raised = await _analysis(session, group, by=OWNER)
    issue = await _issue(session, raised, group, state=IssueState.RESOLVED)
    judged = await _analysis(session, await _sibling(session, group), by=OWNER)
    session.add_all(
        [
            IssueVerdict(
                issue_id=issue.issue_id,
                analysis_id=judged.analysis_id,
                position=0,
                verdict="improved",
                evidence="Fewer misses",
            ),
            CustomBenchmarkShare(
                benchmark_id=group.custom_benchmark_id,
                user_id=STRANGER,
                granted_by=OWNER,
            ),
        ]
    )
    await session.commit()
    url = f"/improvement-issues?custom_benchmark_id={group.custom_benchmark_id}"

    rows = (await client.get(url, headers=as_user(STRANGER))).json()
    assert [row["state"] for row in rows] == ["resolved"]
    assert [v["verdict"] for v in rows[0]["verdicts"]] == ["improved"]


async def test_the_read_names_exactly_one_scope(client) -> None:
    """A list reads one benchmark or dataset."""
    both = f"custom_benchmark_id={uuid4()}&dataset_id={uuid4()}"
    for query in ("", both):
        response = await client.get(
            f"/improvement-issues?{query}", headers=as_user(OWNER)
        )
        assert response.status_code == 422


async def test_the_launcher_or_an_admin_dismisses_an_issue_with_a_reason(
    client, session
) -> None:
    """The reason is kept for later analyses; anyone else cannot, and a stranger who
    cannot read it gets the 404 the report gives them."""
    group = await _custom_run_group(session, OWNER)
    analysis = await _analysis(session, group)
    first = await _issue(session, analysis, group)
    second = await _issue(session, analysis, group, suggestion_id="run:2")
    await session.commit()
    url = f"/improvement-issues/{first.issue_id}/dismiss"
    reason = {"reason": "We tune the skill, not the model"}

    refused = await client.post(url, json=reason, headers=as_user(STRANGER))
    assert refused.status_code == 404
    blank = await client.post(url, json={"reason": ""}, headers=as_user(OWNER))
    assert blank.status_code == 422

    done = await client.post(url, json=reason, headers=as_user(OWNER))
    assert done.status_code == 200, done.text
    assert done.json()["state"] == "dismissed"
    assert done.json()["dismissed_reason"] == reason["reason"]
    await session.refresh(first)
    assert first.dismissed_by == OWNER and first.dismissed_at is not None

    other = await client.post(
        f"/improvement-issues/{second.issue_id}/dismiss",
        json=reason,
        headers=as_user(ADMIN),
    )
    assert other.status_code == 200, other.text


async def test_a_reader_who_did_not_launch_it_cannot_dismiss(
    client, session, monkeypatch
) -> None:
    """Reading a report is not owning it."""
    from ge_api.services import improvement_issues

    group = await _custom_run_group(session, OWNER)
    analysis = await _analysis(session, group)
    issue = await _issue(session, analysis, group)
    await session.commit()
    monkeypatch.setattr(
        improvement_issues,
        "may_cancel",
        lambda _analysis, _principal: False,
    )

    response = await client.post(
        f"/improvement-issues/{issue.issue_id}/dismiss",
        json={"reason": "No"},
        headers=as_user(OWNER),
    )

    assert response.status_code == 403


async def test_the_next_analysis_knows_open_and_resolved_issues_and_owes_no_verdict(
    session,
) -> None:
    """Issues are memory the analyst may add to or skip, so none joins the suggestions
    a run must judge, however many a benchmark holds."""
    group = await _custom_run_group(session, OWNER)
    raised = await _analysis(session, group)
    still_open = await _issue(session, raised, group)
    resolved = await _issue(
        session, raised, group, state=IssueState.RESOLVED, suggestion_id="run:2"
    )

    staged = await issue_context(
        session,
        _who(),
        _spec(await _sibling(session, group)),
        previous_analysis_id=None,
        recommendations=None,
    )

    assert staged is not None
    assert staged["suggestions"] == []
    assert {item["id"]: item["state"] for item in staged["known_issues"]} == {
        f"issue:{still_open.issue_id}": "open",
        f"issue:{resolved.issue_id}": "resolved",
    }


async def test_a_dismissed_issue_is_listed_not_to_raise_with_its_reason(
    session,
) -> None:
    """No verdict is asked for it; the analyst is told why it stays out."""
    group = await _custom_run_group(session, OWNER)
    raised = await _analysis(session, group)
    await _issue(
        session,
        raised,
        group,
        state=IssueState.DISMISSED,
        reason="We tune the skill, not the model",
    )

    staged = await issue_context(
        session,
        _who(),
        _spec(await _sibling(session, group)),
        previous_analysis_id=None,
        recommendations=None,
    )

    assert staged is not None
    assert staged["suggestions"] == []
    assert staged["do_not_raise"] == [
        {
            "tasks": ["reviewer/ge-x540"],
            "where": "agent_setup",
            "change": "Test the edge",
            "reason": "We tune the skill, not the model",
        }
    ]


async def test_rerunning_a_group_lists_its_own_issues_instead_of_judging_them(
    session,
) -> None:
    """The same runs cannot show whether anything changed, as the follow-up rule says,
    and the list keeps the analyst from raising them twice."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    job, _ = await _trial(session, group, tasks[0])
    raised = await _analysis(session, group)
    await _read_by(session, raised, job)
    await _issue(session, raised, group)

    staged = await issue_context(
        session,
        _who(),
        _spec(group),
        previous_analysis_id=None,
        recommendations=None,
    )

    assert staged is not None
    assert staged["known_issues"] == []
    assert [item["reason"] for item in staged["do_not_raise"]] == [SAME_RUNS]


async def test_a_jobs_analysis_of_a_groups_runs_cannot_judge_what_that_group_raised(
    session,
) -> None:
    """The same runs under another target show no change, however they are named."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    job, _ = await _trial(session, group, tasks[0])
    analysis = await _analysis(session, group)
    await _read_by(session, analysis, job)
    await _issue(session, analysis, group)

    staged = await issue_context(
        session,
        _who(),
        AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=(job.job_id,)),
        previous_analysis_id=None,
        recommendations=None,
    )

    assert staged is not None
    assert staged["known_issues"] == []
    assert [item["reason"] for item in staged["do_not_raise"]] == [SAME_RUNS]


async def test_a_group_that_gained_a_run_knows_what_it_raised(session) -> None:
    """Runs the raising report never read can show a change, so it is not held back."""
    benchmark, tasks = await _benchmark(session, count=2)
    group = await _group(session, benchmark, tasks)
    earlier, _ = await _trial(session, group, tasks[0])
    await _trial(session, group, tasks[1])
    analysis = await _analysis(session, group)
    await _read_by(session, analysis, earlier)
    issue = await _issue(session, analysis, group)

    staged = await issue_context(
        session,
        _who(),
        _spec(group),
        previous_analysis_id=None,
        recommendations=None,
    )

    assert staged is not None
    assert [item["id"] for item in staged["known_issues"]] == [
        f"issue:{issue.issue_id}"
    ]


async def test_a_revised_round_knows_what_its_last_revision_raised(session) -> None:
    """A round keeps its id when its members change, and new members are new runs."""
    dataset_id, members, _ = await _dataset(session)
    (_, old_job), (new_trial, _) = await _round(session, members)
    revised = CompletedRound(
        dataset_id=dataset_id,
        config_digest="test-config",
        round_pool="community",
        round_number=1,
        member_trial_ids=[new_trial],
        membership_digest=DIGEST,
        completed_at=SEEN,
        revision=2,
    )
    session.add(revised)
    await session.flush()
    analysis = Analysis(
        analysis_id=uuid4(),
        target_kind=AnalysisTarget.ROUND,
        round_id=revised.round_id,
        round_revision=1,
        producer="run-analysis@0.12.0",
        submitted_by=OWNER,
        status=AnalysisStatus.READY,
        manifest_digest=DIGEST,
        file_count=1,
        unpacked_bytes=1,
        ended_at=SEEN,
    )
    session.add(analysis)
    await session.flush()
    session.add(
        AnalysisAttempt(analysis_id=analysis.analysis_id, position=0, job_id=old_job)
    )
    issue = ImprovementIssue(
        dataset_id=dataset_id,
        origin_analysis_id=analysis.analysis_id,
        suggestion_id="run:1",
        suggestion={"id": "run:1", **CHANGE},
        tasks=[],
        state=IssueState.OPEN,
        first_seen_at=SEEN,
        last_seen_at=SEEN,
    )
    session.add(issue)
    await session.flush()

    staged = await issue_context(
        session,
        _who(),
        AnalysisTargetSpec(kind=AnalysisTarget.ROUND, round_id=revised.round_id),
        previous_analysis_id=None,
        recommendations=None,
    )

    assert staged is not None
    assert [item["id"] for item in staged["known_issues"]] == [
        f"issue:{issue.issue_id}"
    ]


async def test_a_follow_up_judges_what_a_person_picked_and_only_knows_the_rest(
    session,
) -> None:
    """The picked report's suggestions stay owed under their own ids, once each, and an
    issue from any other report is memory beside them."""
    group = await _custom_run_group(session, OWNER)
    raised = await _analysis(session, group)
    await _issue(session, raised, group)
    other = await _analysis(session, group)
    elsewhere = await _issue(session, other, group, suggestion_id="run:7")
    earlier = {
        "schema": 1,
        "suggestions": [{"id": "run:1", **CHANGE}, {"id": "run:9", **CHANGE}],
        "verdicts": [],
        "source_analysis_id": str(raised.analysis_id),
    }

    staged = await issue_context(
        session,
        _who(),
        _spec(await _sibling(session, group)),
        previous_analysis_id=raised.analysis_id,
        recommendations=earlier,
    )

    assert staged is not None
    assert [item["id"] for item in staged["suggestions"]] == ["run:1", "run:9"]
    assert [item["id"] for item in staged["known_issues"]] == [
        f"issue:{elsewhere.issue_id}"
    ]
    assert staged["source_analysis_id"] == str(raised.analysis_id)


async def test_a_dismissed_issue_leaves_the_report_a_person_picked(session) -> None:
    """Dismissing outranks picking: the analyst is told why, and owes it nothing."""
    group = await _custom_run_group(session, OWNER)
    raised = await _analysis(session, group)
    await _issue(session, raised, group, state=IssueState.DISMISSED, reason="No")
    earlier = {
        "schema": 1,
        "suggestions": [{"id": "run:1", **CHANGE}, {"id": "run:9", **CHANGE}],
        "verdicts": [],
    }

    staged = await issue_context(
        session,
        _who(),
        _spec(await _sibling(session, group)),
        previous_analysis_id=raised.analysis_id,
        recommendations=earlier,
    )

    assert staged is not None
    assert [item["id"] for item in staged["suggestions"]] == ["run:9"]
    assert [item["reason"] for item in staged["do_not_raise"]] == ["No"]


async def test_only_what_the_launcher_reads_as_themself_is_handed_on(session) -> None:
    """The new report can reach readers the old one did not: an admin's reach and a
    private overlay's report stay out of it."""
    group = await _custom_run_group(session, OWNER)
    await _issue(session, await _analysis(session, group), group)
    hidden = await _analysis(session, group, owner_only=True)
    await _issue(session, hidden, group, suggestion_id="run:private")
    target = _spec(await _sibling(session, group, ADMIN))

    as_admin = await issue_context(
        session,
        _who(ADMIN, Role.ADMIN),
        target,
        previous_analysis_id=None,
        recommendations=None,
    )
    assert as_admin is None
    own = await issue_context(
        session,
        _who(),
        _spec(await _sibling(session, group)),
        previous_analysis_id=None,
        recommendations=None,
    )
    assert own is not None
    assert [item["id"].split(":")[0] for item in own["known_issues"]] == ["issue"]
    assert len(own["known_issues"]) == 1


async def test_a_target_outside_any_benchmark_is_handed_nothing_new(session) -> None:
    """Chosen jobs in no run group sit on no benchmark, so only what was given stays."""
    earlier: dict[str, Any] = {"schema": 1, "suggestions": []}
    spec = AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=(uuid4(),))

    staged = await issue_context(
        session,
        _who(),
        spec,
        previous_analysis_id=None,
        recommendations=earlier,
    )

    assert staged is earlier


async def test_a_chat_reads_its_benchmarks_issues_and_cites_the_one_it_opens(
    session,
) -> None:
    """Task QA reads through the reader's own rights, and stays on its own benchmark."""
    group = await _custom_run_group(session, OWNER)
    issue = await _issue(session, await _analysis(session, group), group)
    other_group = await _custom_run_group(session, OWNER)
    elsewhere = await _issue(
        session, await _analysis(session, other_group), other_group
    )
    turn = SimpleNamespace(evidence=[], context={})
    tools = QaTools(
        session,
        _who(),
        SimpleNamespace(benchmark_id=group.custom_benchmark_id),
        turn,
        None,
    )

    listed = await tools.issues({})
    assert [row.issue_id for row in listed["issues"]] == [issue.issue_id]
    opened = await tools.issue({"issue_id": str(issue.issue_id)})
    assert opened["issue"]["state"] == "open"
    assert turn.evidence == [opened["source"]]
    assert opened["source"]["kind"] == "improvement_issue"
    with pytest.raises(HTTPException) as refused:
        await tools.issue({"issue_id": str(elsewhere.issue_id)})
    assert refused.value.status_code == 404


async def test_a_chat_on_no_benchmark_has_no_issues(session) -> None:
    """A conversation may name no benchmark; its issue list is empty, not an error."""
    tools = QaTools(
        session,
        _who(),
        SimpleNamespace(benchmark_id=None),
        SimpleNamespace(evidence=[], context={}),
        None,
    )

    assert await tools.issues({}) == {"issues": []}


async def test_a_chat_on_no_benchmark_cannot_open_a_datasets_issue(session) -> None:
    """Such a chat lists no issues, so opening one by its id is outside it too."""
    dataset_id, _, _ = await _dataset(session)
    analysis = await _analysis(session, await _custom_run_group(session, OWNER))
    issue = ImprovementIssue(
        dataset_id=dataset_id,
        origin_analysis_id=analysis.analysis_id,
        suggestion_id="run:1",
        suggestion={"id": "run:1", **CHANGE},
        tasks=[],
        state=IssueState.OPEN,
        first_seen_at=SEEN,
        last_seen_at=SEEN,
    )
    session.add(issue)
    await session.flush()
    tools = QaTools(
        session,
        _who(),
        SimpleNamespace(benchmark_id=None),
        SimpleNamespace(evidence=[], context={}),
        None,
    )

    with pytest.raises(HTTPException) as refused:
        await tools.issue({"issue_id": str(issue.issue_id)})
    assert refused.value.status_code == 404


async def test_zero_serves_an_issue_only_to_a_reader_of_its_report(session) -> None:
    """The replica's rule is the REST read's rule, for an issue on any report."""
    group = await _custom_run_group(session, OWNER)
    issue = await _issue(session, await _analysis(session, group), group)
    asked = [SyncResource(kind="improvement_issue", id=issue.issue_id)]

    assert await readable_resources(session, _who(), asked) == asked
    assert await readable_resources(session, _who(STRANGER), asked) == []


async def test_deleting_the_raising_analysis_deletes_its_issue_and_trail(
    session,
) -> None:
    """Delete the parent and every child goes."""
    group = await _custom_run_group(session, OWNER)
    raised = await _analysis(session, group)
    issue = await _issue(session, raised, group)
    other = await _analysis(session, await _sibling(session, group))
    session.add(
        IssueVerdict(
            issue_id=issue.issue_id,
            analysis_id=other.analysis_id,
            position=0,
            verdict="improved",
            evidence="Fixed",
        )
    )
    await session.flush()

    await session.execute(
        sa.delete(Analysis).where(Analysis.analysis_id == raised.analysis_id)
    )

    for table in (ImprovementIssue, IssueVerdict):
        count = await session.scalar(sa.select(sa.func.count()).select_from(table))
        assert count == 0
