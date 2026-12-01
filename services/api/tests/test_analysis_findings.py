"""An analyst's conclusions become rows: a filed report's attempts, misses, issues and
verdicts, projected once from the files its plugin declares."""

from __future__ import annotations

import csv
import io
import json
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from analyses_api_support import OWNER, _custom_run_group, _job
from custom_benchmark_rounds_api_support import _benchmark, _group, _trial
from test_plugin_results import _stored

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget, IssueState
from ge_api.db.tables import (
    Analysis,
    AnalysisAttempt,
    AnalysisJob,
    AnalysisMiss,
    ImprovementIssue,
    IssueVerdict,
    RunGroup,
)
from ge_api.services.analysis_findings import (
    FindingsUnreadable,
    backfill_findings,
    keep_findings,
    project_findings,
)
from ge_api.services.plugin_results import file_plugin_result
from ge_api.testing import worker_sessions
from ge_core.adapters.cloud_run_jobs import ExecutionState
from ge_core.plugin_exec import PluginResult

pytestmark = pytest.mark.usefixtures("users")

REPO = Path(__file__).resolve().parents[3]
FIXTURES = REPO / "packages" / "plugins" / "run-analysis" / "tests" / "fixtures"
#: A report production filed on 2026-10-27: task and run suggestions, with no verdicts.
FILED = json.loads(
    (FIXTURES / "analyses" / "cc51d981" / "recommendations.json").read_text("utf-8")
)
#: `ra_report.CSV_COLUMNS`, the columns of every results file.
RESULT_COLUMNS = [
    "benchmark_id",
    "capability_key",
    "capability_label",
    "task_id",
    "task_name",
    "harness",
    "model",
    "configuration",
    "round",
    "run_group_id",
    "attempt_number",
    "job_id",
    "trial_id",
    "started_at",
    "outcome",
    "reward",
    "passed",
    "pass_rule",
    "task_status",
    "platform_signal",
    "error_type",
    "failure_mode",
    "strengths",
    "weaknesses",
    "what_changed",
    "improvement",
    "analysis_path",
    "attempt_path",
    "observations",
]


def _results(*lines: dict[str, str]) -> bytes:
    """A results file with *lines*, in the columns `ra_report` writes."""
    text = io.StringIO()
    writer = csv.DictWriter(text, RESULT_COLUMNS, restval="")
    writer.writeheader()
    writer.writerows(lines)
    return text.getvalue().encode()


def _report(
    *,
    results: bytes = b"",
    misses: list[dict] | None = None,
    suggestions: list[dict] | None = None,
    verdicts: list[dict] | None = None,
    previous: UUID | None = None,
) -> dict[str, bytes]:
    """A report as run-analysis publishes it."""
    return {
        "SUMMARY.md": b"# Run analysis\n",
        "results.csv": results or _results(),
        "findings.json": json.dumps({"schema": 1, "misses": misses or []}).encode(),
        "recommendations.json": json.dumps(
            {
                "schema": 1,
                "previous_analysis_id": str(previous) if previous else None,
                "suggestions": suggestions or [],
                "verdicts": verdicts or [],
            }
        ).encode(),
    }


async def _filed(
    session,  # noqa: ANN001
    api_app,  # noqa: ANN001
    tmp_path: Path,
    report: dict[str, bytes],
    *,
    group: RunGroup | None = None,
    previous: UUID | None = None,
) -> Analysis:
    """An analysis of *group*, else of chosen jobs, filed from a run with *report*."""
    analysis = Analysis(
        target_kind=AnalysisTarget.RUN_GROUP if group else AnalysisTarget.JOBS,
        group_id=group.group_id if group else None,
        previous_analysis_id=previous,
        producer="run-analysis@0.12.0",
        submitted_by=OWNER,
        status=AnalysisStatus.QUEUED,
        agent="codex",
        execution="projects/p/locations/l/jobs/run-analysis/executions/e",
    )
    session.add(analysis)
    await session.flush()
    await file_plugin_result(
        session,
        api_app.state.services.storage,
        analysis.analysis_id,
        state=ExecutionState.SUCCEEDED,
        message=None,
        result=PluginResult(
            exit_code=0, report=await _stored(api_app, tmp_path / uuid4().hex, report)
        ),
    )
    await session.commit()
    return analysis


async def _project(session, api_app, analysis: Analysis) -> None:  # noqa: ANN001
    """Project *analysis* as the worker does, then read what it wrote."""
    await project_findings(
        worker_sessions(session), api_app.state.services.storage, analysis.analysis_id
    )
    await session.refresh(analysis)


async def _issues(session, analysis: Analysis) -> dict[str, ImprovementIssue]:  # noqa: ANN001
    """The issues *analysis* raised, by suggestion id."""
    rows = await session.scalars(
        sa.select(ImprovementIssue)
        .where(ImprovementIssue.origin_analysis_id == analysis.analysis_id)
        .execution_options(populate_existing=True)
    )
    return {row.suggestion_id: row for row in rows}


async def test_a_filed_report_becomes_attempts_misses_and_issues(
    session, api_app, tmp_path: Path
) -> None:
    """Every declared file lands, a task suggestion names its task, a run suggestion its
    tasks, and a whole-run one none; a trial no longer here is kept as unknown."""
    group = await _custom_run_group(session, OWNER)
    task_id, job_id = uuid4(), uuid4()
    analysis = await _filed(
        session,
        api_app,
        tmp_path,
        _report(
            results=_results(
                {
                    "capability_key": "coding",
                    "task_id": str(task_id),
                    "task_name": "code-review-team/ge-x543",
                    "harness": "codex",
                    "model": "gpt-6-luna",
                    "run_group_id": str(group.group_id),
                    "job_id": str(job_id),
                    "trial_id": str(uuid4()),
                    "outcome": "failed",
                    "reward": "0.25",
                    "error_type": "AgentTimeoutError",
                },
                {"task_name": "code-review-team/ge-d07", "outcome": "not run"},
            ),
            misses=[
                {
                    "task_id": str(task_id),
                    "task": "code-review-team/ge-x543",
                    "configuration": "codex · gpt-6-luna · medium",
                    "cause": "examined_not_tested",
                    "habit": "Read the validator and ran nothing",
                }
            ],
            suggestions=FILED["suggestions"],
        ),
        group=group,
    )

    await _project(session, api_app, analysis)

    attempts = (
        await session.scalars(
            sa.select(AnalysisAttempt)
            .where(AnalysisAttempt.analysis_id == analysis.analysis_id)
            .order_by(AnalysisAttempt.position)
        )
    ).all()
    assert [row.task_name for row in attempts] == [
        "code-review-team/ge-x543",
        "code-review-team/ge-d07",
    ]
    first, second = attempts
    assert (first.reward, first.group_id, first.job_id) == (
        0.25,
        group.group_id,
        job_id,
    )
    assert (first.task_id, first.capability_key) == (task_id, "coding")
    assert (first.harness, first.model) == ("codex", "gpt-6-luna")
    assert first.error_type == "AgentTimeoutError"
    assert first.trial_id is None
    assert (second.reward, second.outcome) == (None, "not run")
    miss = await session.scalar(
        sa.select(AnalysisMiss).where(AnalysisMiss.analysis_id == analysis.analysis_id)
    )
    assert miss is not None
    assert (miss.cause, miss.habit) == (
        "examined_not_tested",
        "Read the validator and ran nothing",
    )
    issues = await _issues(session, analysis)
    assert set(issues) == {item["id"] for item in FILED["suggestions"]}
    for item in FILED["suggestions"]:
        issue = issues[item["id"]]
        assert issue.state == IssueState.OPEN
        assert issue.suggestion == item
        assert issue.custom_benchmark_id == group.custom_benchmark_id
        assert issue.dataset_id is None
        assert issue.first_seen_at == issue.last_seen_at == analysis.ended_at
        named = item.get("tasks", [item["task"]])
        assert issue.tasks == named


async def test_a_retried_projection_writes_nothing_twice(
    session, api_app, tmp_path: Path
) -> None:
    """The mark lands with the rows, so a second pass finds nothing to do."""
    group = await _custom_run_group(session, OWNER)
    analysis = await _filed(
        session,
        api_app,
        tmp_path,
        _report(
            results=_results({"task_name": "a", "outcome": "passed"}),
            misses=[{"cause": "unreachable"}],
            suggestions=FILED["suggestions"],
        ),
        group=group,
    )

    await _project(session, api_app, analysis)
    await _project(session, api_app, analysis)

    for table in (AnalysisAttempt, AnalysisMiss):
        count = await session.scalar(sa.select(sa.func.count()).select_from(table))
        assert count == 1
    assert len(await _issues(session, analysis)) == len(FILED["suggestions"])
    assert analysis.findings_at is not None


def _verdict(issue: ImprovementIssue, verdict: str, configuration: str = "a") -> dict:
    """A verdict on a staged issue, as a task analysis writes it into its report."""
    return {
        "id": f"issue:{issue.issue_id}",
        "task": "code-review-team/ge-x543",
        "configuration": configuration,
        "verdict": verdict,
        "evidence": f"{verdict}: the next run read the validator",
    }


SUGGESTION = {
    "id": "run:1",
    "task": "whole run",
    "tasks": [],
    "where": "run_setup",
    "change": "Keep the cache warm",
    "expect": "Less input",
}


@pytest.mark.parametrize(
    ("said", "before", "after"),
    [
        (["improved"], IssueState.OPEN, IssueState.RESOLVED),
        (["no_change"], IssueState.RESOLVED, IssueState.OPEN),
        (["worse"], IssueState.RESOLVED, IssueState.OPEN),
        (["cant_tell"], IssueState.OPEN, IssueState.OPEN),
        (["cant_tell"], IssueState.RESOLVED, IssueState.RESOLVED),
        (["improved", "no_change"], IssueState.OPEN, IssueState.OPEN),
        (["improved", "cant_tell"], IssueState.OPEN, IssueState.RESOLVED),
        (["no_change"], IssueState.DISMISSED, IssueState.DISMISSED),
        (["improved"], IssueState.DISMISSED, IssueState.DISMISSED),
    ],
)
async def test_a_verdict_sets_the_issues_state(
    session,  # noqa: ANN001
    api_app,  # noqa: ANN001
    tmp_path: Path,
    said: list[str],
    before: IssueState,
    after: IssueState,
) -> None:
    """Still there opens it, improved resolves it, `cant_tell` moves nothing, a report
    saying both keeps it open, and a dismissed issue stays dismissed."""
    group = await _custom_run_group(session, OWNER)
    raised = await _filed(
        session, api_app, tmp_path, _report(suggestions=[SUGGESTION]), group=group
    )
    await _project(session, api_app, raised)
    issue = (await _issues(session, raised))["run:1"]
    issue.state = before
    await session.commit()

    judged = await _filed(
        session,
        api_app,
        tmp_path,
        _report(
            verdicts=[
                _verdict(issue, verdict, f"config-{n}")
                for n, verdict in enumerate(said)
            ]
        ),
        group=await _sibling(session, group),
    )
    await _project(session, api_app, judged)

    await session.refresh(issue)
    assert issue.state == after
    trail = (
        await session.scalars(
            sa.select(IssueVerdict).where(IssueVerdict.issue_id == issue.issue_id)
        )
    ).all()
    assert sorted(row.verdict for row in trail) == sorted(said)
    assert {row.analysis_id for row in trail} == {judged.analysis_id}
    assert issue.last_seen_at == (
        judged.ended_at if set(said) & {"no_change", "worse"} else raised.ended_at
    )


async def _sibling(session, group: RunGroup) -> RunGroup:  # noqa: ANN001
    """A second run group on *group*'s benchmark."""
    other = await _custom_run_group(session, OWNER)
    other.custom_benchmark_id = group.custom_benchmark_id
    await session.commit()
    return other


async def test_a_follow_up_judges_the_earlier_reports_suggestion_by_its_own_id(
    session, api_app, tmp_path: Path
) -> None:
    """A report that followed another names that report's ids, as older reports do."""
    group = await _custom_run_group(session, OWNER)
    raised = await _filed(
        session, api_app, tmp_path, _report(suggestions=[SUGGESTION]), group=group
    )
    await _project(session, api_app, raised)

    judged = await _filed(
        session,
        api_app,
        tmp_path,
        _report(
            verdicts=[{"id": "run:1", "verdict": "improved", "evidence": "Input fell"}],
            previous=raised.analysis_id,
        ),
        group=await _sibling(session, group),
        previous=raised.analysis_id,
    )
    await _project(session, api_app, judged)

    assert (await _issues(session, raised))["run:1"].state == IssueState.RESOLVED


async def test_a_verdict_naming_another_benchmarks_issue_moves_nothing(
    session, api_app, tmp_path: Path
) -> None:
    """A report is agent-written: it can only reach its own benchmark's issues."""
    raised = await _filed(
        session,
        api_app,
        tmp_path,
        _report(suggestions=[SUGGESTION]),
        group=await _custom_run_group(session, OWNER),
    )
    await _project(session, api_app, raised)
    issue = (await _issues(session, raised))["run:1"]

    judged = await _filed(
        session,
        api_app,
        tmp_path,
        _report(verdicts=[_verdict(issue, "improved")]),
        group=await _custom_run_group(session, OWNER),
    )
    await _project(session, api_app, judged)

    await session.refresh(issue)
    assert issue.state == IssueState.OPEN
    count = await session.scalar(sa.select(sa.func.count()).select_from(IssueVerdict))
    assert count == 0


async def test_jobs_outside_any_group_keep_their_attempts_and_raise_no_issue(
    session, api_app, tmp_path: Path
) -> None:
    """An issue lives on a benchmark or dataset; chosen jobs with neither raise none."""
    analysis = await _filed(
        session,
        api_app,
        tmp_path,
        _report(
            results=_results({"task_name": "a", "outcome": "passed"}),
            suggestions=[SUGGESTION],
        ),
    )
    job = await _job(session, OWNER)
    session.add(AnalysisJob(analysis_id=analysis.analysis_id, job_id=job.job_id))
    await session.commit()

    await _project(session, api_app, analysis)

    count = await session.scalar(
        sa.select(sa.func.count()).select_from(AnalysisAttempt)
    )
    assert count == 1
    assert await _issues(session, analysis) == {}


async def test_jobs_partly_outside_a_group_raise_no_issue(
    session, api_app, tmp_path: Path
) -> None:
    """One grouped job does not make a report on other jobs that benchmark's concern."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    grouped, _ = await _trial(session, group, tasks[0])
    loose = await _job(session, OWNER)
    analysis = await _filed(
        session, api_app, tmp_path, _report(suggestions=[SUGGESTION])
    )
    session.add_all(
        AnalysisJob(analysis_id=analysis.analysis_id, job_id=job.job_id)
        for job in (grouped, loose)
    )
    await session.commit()

    await _project(session, api_app, analysis)

    assert await _issues(session, analysis) == {}


async def test_an_unreadable_findings_file_leaves_the_report_unprojected(
    session, api_app, tmp_path: Path
) -> None:
    """The report stays filed and can be projected again once the cause is fixed."""
    group = await _custom_run_group(session, OWNER)
    analysis = await _filed(
        session,
        api_app,
        tmp_path,
        {**_report(), "findings.json": b"[not json"},
        group=group,
    )

    with pytest.raises(FindingsUnreadable, match=r"findings\.json"):
        await project_findings(
            worker_sessions(session),
            api_app.state.services.storage,
            analysis.analysis_id,
        )

    await session.refresh(analysis)
    assert analysis.findings_at is None


async def test_keeping_findings_leaves_a_bad_report_filed_and_says_why(
    session, api_app, tmp_path: Path, caplog
) -> None:
    """Filing and upload call this, so a bad findings file never fails a good report."""
    group = await _custom_run_group(session, OWNER)
    analysis = await _filed(
        session,
        api_app,
        tmp_path,
        {**_report(), "findings.json": b"[not json"},
        group=group,
    )

    await keep_findings(
        worker_sessions(session), api_app.state.services.storage, analysis.analysis_id
    )

    await session.refresh(analysis)
    assert analysis.status == AnalysisStatus.READY and analysis.findings_at is None
    assert "findings not kept" in caplog.text


async def test_a_lost_object_never_fails_a_report_already_filed(
    session, api_app, tmp_path: Path, monkeypatch, caplog
) -> None:
    """Filing and upload have committed by now, so a storage error is only logged."""
    group = await _custom_run_group(session, OWNER)
    analysis = await _filed(session, api_app, tmp_path, _report(), group=group)
    storage = api_app.state.services.storage

    def missing(digest: str, **_: object) -> None:
        """What the storage adapters do when the object is gone."""
        raise FileNotFoundError(f"no object for {digest}")

    monkeypatch.setattr(storage, "open_reader", missing)

    await keep_findings(worker_sessions(session), storage, analysis.analysis_id)

    await session.refresh(analysis)
    assert analysis.findings_at is None
    assert "findings not kept" in caplog.text


async def test_the_backfill_carries_on_past_a_lost_object(
    session, api_app, tmp_path: Path, monkeypatch
) -> None:
    """One report's storage error is named and the reports after it still land."""
    group = await _custom_run_group(session, OWNER)
    lost = await _filed(session, api_app, tmp_path, _report(), group=group)
    kept = await _filed(
        session,
        api_app,
        tmp_path,
        _report(suggestions=[SUGGESTION]),
        group=await _sibling(session, group),
    )
    kept.ended_at = lost.ended_at + timedelta(minutes=5)
    await session.commit()
    storage = api_app.state.services.storage
    real = storage.open_reader
    failures_left = [FileNotFoundError("no object")]

    def fails_once(digest: str, **kwargs: object) -> object:
        """Lose the first object read, then read as usual."""
        if failures_left:
            raise failures_left.pop()
        return real(digest, **kwargs)

    monkeypatch.setattr(storage, "open_reader", fails_once)

    read, failures = await backfill_findings(worker_sessions(session), storage)

    assert read == 2
    assert [line.split(":")[0] for line in failures] == [str(lost.analysis_id)]
    assert "run:1" in await _issues(session, kept)


async def test_the_backfill_leaves_an_uploaded_report_alone(
    session, api_app, tmp_path: Path
) -> None:
    """An upload has no execution, and stays a report whichever path reaches it."""
    group = await _custom_run_group(session, OWNER)
    uploaded = await _filed(
        session, api_app, tmp_path, _report(suggestions=[SUGGESTION]), group=group
    )
    uploaded.execution = None
    await session.commit()

    read, failures = await backfill_findings(
        worker_sessions(session), api_app.state.services.storage
    )

    assert (read, failures) == (0, [])
    await session.refresh(uploaded)
    assert uploaded.findings_at is None


async def test_a_suggestion_whose_text_is_not_text_raises_no_issue(
    session, api_app, tmp_path: Path
) -> None:
    """Issues show as text, so one malformed row must not break every reader's list."""
    group = await _custom_run_group(session, OWNER)
    bad = {**SUGGESTION, "id": "run:2", "where": 3}
    analysis = await _filed(
        session, api_app, tmp_path, _report(suggestions=[SUGGESTION, bad]), group=group
    )

    await _project(session, api_app, analysis)

    assert list(await _issues(session, analysis)) == [SUGGESTION["id"]]


async def test_an_issue_keeps_none_of_a_reports_own_measured_numbers(
    session, api_app, tmp_path: Path
) -> None:
    """Measured means the app compared the runs, and a stored issue reaches every later
    analysis, so a report's own numbers stop here."""
    group = await _custom_run_group(session, OWNER)
    claimed = {**SUGGESTION, "measured": [{"verdict": "improved", "tasks": 12}]}
    analysis = await _filed(
        session, api_app, tmp_path, _report(suggestions=[claimed]), group=group
    )

    await _project(session, api_app, analysis)

    stored = (await _issues(session, analysis))[SUGGESTION["id"]].suggestion
    assert "measured" not in stored
    assert stored["change"] == SUGGESTION["change"]


async def test_the_backfill_reads_oldest_first_and_names_what_it_could_not_read(
    session, api_app, tmp_path: Path
) -> None:
    """A later report's verdict needs the issue an earlier report raised, so filing
    order holds; a report that cannot be read is listed and the rest still land."""
    group = await _custom_run_group(session, OWNER)
    raised = await _filed(
        session, api_app, tmp_path, _report(suggestions=[SUGGESTION]), group=group
    )
    judged = await _filed(
        session,
        api_app,
        tmp_path,
        _report(
            verdicts=[{"id": "run:1", "verdict": "improved", "evidence": "Input fell"}]
        ),
        group=await _sibling(session, group),
        previous=raised.analysis_id,
    )
    bad = await _filed(
        session,
        api_app,
        tmp_path,
        {**_report(), "findings.json": b"[not json"},
        group=group,
    )
    # Filed in one breath here, so the clock is set the way filing order would.
    judged.ended_at = raised.ended_at + timedelta(minutes=5)
    bad.ended_at = raised.ended_at + timedelta(minutes=10)
    await session.commit()

    read, failures = await backfill_findings(
        worker_sessions(session), api_app.state.services.storage
    )

    assert read == 3
    assert [line.split(":")[0] for line in failures] == [str(bad.analysis_id)]
    assert (await _issues(session, raised))["run:1"].state == IssueState.RESOLVED
