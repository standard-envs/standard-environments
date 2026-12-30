"""Deleted executions stay out of shared group evidence and paged history."""

from collections import namedtuple
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from selected_reads_support import passes, selected_rows
from sqlalchemy.sql import visitors
from test_run_group_skill_overlay_visibility import (
    OWNER_ID,
    _group,
    _patch_calc_helpers,
    _Result,
)

from ge_api.db.tables import (
    CampaignTask,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSummary,
    Task,
    Trial,
    TrialReward,
)
from ge_api.services import (
    display_purge,
    run_group_retries,
    run_group_visibility,
    run_groups,
)
from ge_api.services import run_group_summaries as summaries
from ge_api.services.group_trial_outcomes import JobTrialOutcomes
from ge_api.services.run_group_visibility import (
    _contributing_trials,
    _trialless_jobs_select,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

PURGED = datetime(2026, 12, 23, tzinfo=UTC)


def _executions(
    group: RunGroup, *jobs: JobSubmission
) -> list[RunGroupAttemptExecution]:
    """Give each job its own initial execution in the group."""
    return [
        RunGroupAttemptExecution(
            group_id=group.group_id,
            job_id=job.job_id,
            slot_id=uuid4(),
            task_id=job.task_id,
            attempt_number=0,
        )
        for job in jobs
    ]


@pytest.mark.parametrize("with_trials", [False, True])
def test_only_remaining_jobs_contribute_to_shared_evidence(with_trials: bool) -> None:
    """Keep an unreadable survivor for checking and drop the deleted job."""
    group = RunGroup(group_id=uuid4(), submitted_by="owner")
    live = JobSubmission(job_id=uuid4(), task_id=uuid4(), purged_at=None)
    removed = JobSubmission(job_id=uuid4(), task_id=uuid4(), purged_at=PURGED)
    rows: list[Any] = [live, removed, *_executions(group, live, removed)]
    if with_trials:
        trial = Trial(job_id=live.job_id, trial_id=uuid4(), owner_only=True)
        rows.extend([trial, Trial(job_id=removed.job_id, trial_id=uuid4())])
        union = _contributing_trials(group_ids=[group.group_id], include_purged=False)
        sources: Any = union.selects[0]
        source = sources.get_final_froms()[0].element
        # One slot per job here, so the source's DISTINCT has no work to do.
        query = (
            sa.select(*source.selected_columns)
            .select_from(*source.get_final_froms())
            .where(source.whereclause)
        )
        expected = trial.trial_id
    else:
        query = _trialless_jobs_select(group_ids=[group.group_id])
        expected = live.job_id

    assert selected_rows(query, rows) == [(group.group_id, expected)]
    live.purged_at = PURGED
    assert selected_rows(query, rows) == []


class Jobs(NamedTuple):
    """Two executions of the same task, with the first launch job deleted."""

    group: RunGroup
    removed: JobSubmission
    live: JobSubmission


@pytest.fixture
def jobs() -> Jobs:
    """The deleted job sorts first when choosing the task's representative."""
    group = RunGroup(**vars(_group()))
    group.n_attempts = group.planned_trial_count = 2
    task_id = uuid4()
    removed = JobSubmission(
        job_id=UUID(int=1), task_id=task_id, status=RunStatus.FAILED, purged_at=PURGED
    )
    live = JobSubmission(
        job_id=UUID(int=2), task_id=task_id, status=RunStatus.SUCCEEDED
    )
    return Jobs(group, removed, live)


RECIPIENT = Principal(user_id="recipient", role=Role.CONTRIBUTOR)
OWNER = Principal(user_id=OWNER_ID, role=Role.CONTRIBUTOR)
OPERATOR = Principal(user_id="operator", role=Role.ADMIN)


@pytest.mark.parametrize("viewer", [RECIPIENT, OWNER, OPERATOR])
@pytest.mark.parametrize("purged", [True, False])
async def test_history_counts_only_jobs_the_page_can_show(
    monkeypatch: pytest.MonkeyPatch, jobs: Jobs, viewer: Principal, purged: bool
) -> None:
    """A retry names its predecessor only for readers who can see that execution."""
    group, removed, live = jobs
    group.n_attempts = group.planned_trial_count = 1
    if not purged:
        removed.purged_at = None
    first, retry = _executions(group, removed, live)
    retry.slot_id = first.slot_id
    retry.attempt_number = 1
    retry.predecessor_attempt_number = 0
    retry.predecessor_job_id = removed.job_id
    rows = [removed, live, first, retry]

    def history(query: Any) -> _Result:
        """Evaluate the page predicate and the predecessor projection on each row."""
        previous = query.column_descriptions[-1]["expr"]
        page: list[object] = []
        for execution, job in ((first, removed), (retry, live)):
            if not passes((execution, job), query):
                continue
            if isinstance(previous, sa.Case):
                [(condition, value)] = previous.whens
                selection = sa.select(value).where(condition)
            else:
                selection = sa.select(previous)
            found = selected_rows(selection, [execution, live, removed])
            predecessor = found[0][0] if found else None
            page.append(
                (
                    execution,
                    0,
                    0,
                    0,
                    job,
                    1,
                    live.job_id,
                    False,
                    False,
                    True,
                    predecessor,
                )
            )
        return _Result(page)

    session = AsyncMock()
    session.get.return_value = group
    session.scalars.return_value = [group]
    session.scalar.side_effect = lambda query: selected_rows(query, rows)[0][0]
    session.execute.side_effect = history
    monkeypatch.setattr(
        run_group_retries, "can_see_run_group", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        run_group_retries,
        "read_job_trial_outcomes",
        AsyncMock(
            return_value={job.job_id: JobTrialOutcomes() for job in (removed, live)}
        ),
    )
    (
        page,
        total,
        cursor,
    ) = await run_group_retries.list_run_group_attempt_execution_history(
        session, group.group_id, viewer, limit=1, cursor=None
    )
    hidden = purged and viewer == RECIPIENT
    assert total == (1 if hidden else 2)
    assert [entry.job_id for entry in page] == [
        live.job_id if hidden else removed.job_id
    ]
    assert cursor == (None if hidden else (0, 0, 0, 0))
    page, _, _ = await run_group_retries.list_run_group_attempt_execution_history(
        session, group.group_id, viewer, limit=2, cursor=None
    )
    assert page[-1].job_id == live.job_id
    assert page[-1].predecessor_job_id == (None if hidden else removed.job_id)


def test_a_batch_keeps_deleted_jobs_only_in_the_readers_own_group() -> None:
    """A shared group's child must not inherit another group's audit access."""
    own, shared = uuid4(), uuid4()
    job = JobSubmission(job_id=uuid4(), purged_at=PURGED)
    execution = RunGroupAttemptExecution(group_id=shared, job_id=job.job_id)
    query = sa.select(RunGroupAttemptExecution.job_id).where(
        run_groups._shown_job(RunGroupAttemptExecution.group_id, (own,))
    )
    assert not passes((execution, job), query)
    execution.group_id = own
    assert passes((execution, job), query)
    execution.group_id = shared
    job.purged_at = None
    assert passes((execution, job), query)


def _selected(query: Any, group: RunGroup, job: JobSubmission) -> bool:
    """Supply the group and single-slot counts of the fixture's joined subqueries."""

    def slot(element: Any, **kw: Any) -> Any:
        """Each job occupies one current slot of this group."""
        if isinstance(element, sa.Column) and element.key == "group_id":
            return sa.literal(group.group_id)
        if getattr(element, "key", None) == "slot_count":
            return sa.literal(1)
        return None

    where = visitors.replacement_traverse(query.whereclause, {}, slot)
    return passes(job, sa.select(JobSubmission).where(where))


_Child = namedtuple(
    "_Child",
    "group_id task_id org name version sequence representative_job_id current_job_id "
    "current_job_task_id status terminal_status last_error failure_stage "
    "failure_reason environment external_ref wait_reason",
)


def _calculation(jobs: Jobs, query: Any) -> _Result:
    """Return child, spend and outcome rows selected by the calculator's job filters."""
    group, removed, live = jobs
    columns = query.selected_columns
    rows: list[object] = []
    if "current_job_id" in columns:
        initial, _current = columns.representative_job_id.element.clauses
        candidates = [
            j.job_id
            for j in (removed, live)
            if _selected(initial.table.element, group, j)
        ]
        for job in (removed, live):
            if _selected(query, group, job):
                rows.append(
                    _Child(
                        group.group_id,
                        job.task_id,
                        "org",
                        "task",
                        1,
                        None,
                        min(candidates, default=job.job_id),
                        job.job_id,
                        job.task_id,
                        job.status,
                        job.status,
                        None,
                        None,
                        None,
                        "docker",
                        None,
                        None,
                    )
                )
    elif "retained_metrics" in columns:
        lineage = columns.job_id.table.element
        for job, cost, tokens in ((removed, 7, 100), (live, 5, 30)):
            if _selected(lineage, group, job):
                rows.append(
                    SimpleNamespace(
                        group_id=group.group_id,
                        task_id=job.task_id,
                        job_id=job.job_id,
                        cost_usd=cost,
                        retained_metrics={
                            "total_trajectories": 1,
                            "observed_trajectories": 1,
                            "known_prompt_tokens": tokens,
                            "prompt_tokens_covered_trajectories": 1,
                        },
                        source_agent_job_id=None,
                        partial_trial_cost=False,
                        started_at=None,
                        finished_at=None,
                        harbor_evals=None,
                        is_metric_authority=True,
                    )
                )
    elif "job_id" in columns and "task_id" in columns:
        outcomes = columns.job_id.table.element
        metric_jobs = outcomes.selected_columns.job_id.table.element
        if isinstance(metric_jobs, sa.CompoundSelect):
            metric_jobs = metric_jobs.selects[0].selected_columns.job_id.table.element
        for job in (removed, live):
            if _selected(metric_jobs, group, job):
                rows.append(
                    (
                        group.group_id,
                        job.task_id,
                        job.job_id,
                        int(job is live),
                        0,
                        0,
                        int(job is removed),
                        0,
                        0,
                    )
                )
    return _Result(rows)


@pytest.mark.parametrize("purged", [True, False])
async def test_controls_keep_the_audit_cost_out_of_shared_storage(
    monkeypatch: pytest.MonkeyPatch, jobs: Jobs, purged: bool
) -> None:
    """Calculate the actor's answer and the shared row from the same execution data."""
    group, removed, live = jobs
    if not purged:
        removed.purged_at = None
    _patch_calc_helpers(monkeypatch)
    monkeypatch.setattr(
        summaries, "trial_data_visible_to_group_list", AsyncMock(return_value=True)
    )
    stored = RunGroupSummary(group_id=group.group_id)
    session = AsyncMock()
    rows = {
        (RunGroup, group.group_id): group,
        (RunGroupSummary, group.group_id): stored,
    }
    session.get.side_effect = lambda model, key, **kw: rows[model, key]
    session.scalar.side_effect = lambda query: any(
        passes(job, query.selected_columns[0].element.element)
        for job in (removed, live)
    )
    session.execute.side_effect = lambda query: _calculation(jobs, query)
    session.add = MagicMock()
    answer = await summaries.store_answer(session, group.group_id, OWNER)
    assert answer.cost_usd == 12
    assert (
        answer.retained_metrics and answer.retained_metrics.known_prompt_tokens == 130
    )
    assert answer.children[0].job_id == removed.job_id
    assert answer.children[0].current_job_id is None
    assert answer.attempts.failed_count == 1
    assert stored.summary["cost_usd"] == (5 if purged else 12)
    assert stored.summary["retained_metrics"]["known_prompt_tokens"] == (
        30 if purged else 130
    )
    assert stored.summary["attempts"]["failed_count"] == (0 if purged else 1)
    assert stored.summary["attempts"]["scored_count"] == 1
    [child] = stored.detail["children"]
    assert child["job_id"] == str(live.job_id if purged else removed.job_id)
    assert child["current_job_id"] == (str(live.job_id) if purged else None)


@pytest.mark.parametrize("viewer", [RECIPIENT, OWNER, OPERATOR])
@pytest.mark.parametrize("purged", [True, False])
async def test_detail_uses_audit_totals_after_purge(
    monkeypatch: pytest.MonkeyPatch, jobs: Jobs, viewer: Principal, purged: bool
) -> None:
    """A later group page bypasses the stored survivor totals for audit readers."""
    group, removed, live = jobs
    if not purged:
        removed.purged_at = None
    _patch_calc_helpers(monkeypatch)
    stored = RunGroupSummary(group_id=group.group_id)
    session = AsyncMock()
    session.get.return_value = stored
    session.execute.side_effect = lambda query: _calculation(jobs, query)
    [shared] = await run_groups._calculated_reads(session, (group,), principal=None)
    await summaries.store_run_group(
        session, group, shared, shared_trial_data_visible=True
    )

    def has_purge(element: Any, **kw: Any) -> Any:
        """Evaluate the join's purge predicate on the group's two jobs."""
        if isinstance(element, sa.Exists):
            return sa.literal(
                any(passes(job, element.element.element) for job in (removed, live))
            )
        return None

    def detail(query: Any) -> _Result:
        """Apply the actual outer join before returning the summary or a cache miss."""
        if "RunGroupSummary" not in {c["name"] for c in query.column_descriptions}:
            return _calculation(jobs, query)
        match = visitors.replacement_traverse(
            query.get_final_froms()[0].onclause, {}, has_purge
        )
        hit = passes((group, stored), sa.select(RunGroup).where(match))
        if not purged or viewer == RECIPIENT:
            assert hit
        return _Result([(group, stored if hit else None, PURGED)])

    session.execute.side_effect = detail
    monkeypatch.setattr(
        summaries,
        "evidence_readable_group_ids",
        AsyncMock(return_value={group.group_id}),
    )
    monkeypatch.setattr(summaries, "open_groups", AsyncMock(return_value=[group]))
    read = await summaries.read_stored_run_group(session, group.group_id, viewer)
    assert read.cost_usd == (5 if purged and viewer == RECIPIENT else 12)


async def test_display_purge_discards_affected_summary(jobs: Jobs) -> None:
    """The deletion transaction drops the affected group and leaves other rows alone."""
    group, removed, live = jobs
    other = uuid4()
    stored = {group.group_id, other}
    member = RunGroupJob(
        group_id=group.group_id, task_id=removed.task_id, job_id=removed.job_id
    )
    unrelated = RunGroupJob(group_id=other, task_id=live.task_id, job_id=live.job_id)

    def apply(query: Any) -> list[Any]:
        """Run the deletion's direct group membership arm against the fixture rows."""
        if isinstance(query, sa.Delete) and query.table.compare(
            RunGroupSummary.__table__
        ):
            predicate: Any = query.whereclause
            affected = predicate.right.element
            direct = affected.selected_columns.group_id.table.element.selects[0]
            membership = direct.selected_columns.job_id.table.element
            stored.difference_update(
                row[0] for row in selected_rows(membership, [member, unrelated])
            )

        return []

    session: Any = SimpleNamespace(execute=AsyncMock(side_effect=apply))
    await display_purge.delete_job_displays(session, removed.job_id)
    assert stored == {other}


async def test_purging_a_replacement_invalidates_the_original_group() -> None:
    """Both the lock and deletion must cover the source of an external replacement."""
    job_id = uuid4()
    session = AsyncMock()
    await summaries.discard_job_summaries(session, job_id)
    lock, drop = (call.args[0] for call in session.execute.await_args_list)
    assert isinstance(drop, sa.Delete)
    for query in (lock, drop):
        sql = str(query.compile(compile_kwargs={"literal_binds": True}))
        assert "trials.trial_id = job_submissions.retry_of_trial_id" in sql
        assert "job_submissions.grading_purpose" in sql
        assert "run_group_attempt_executions.job_id" in sql
        assert job_id.hex in sql.replace("-", "")


def test_regrade_can_still_find_a_deleted_source(jobs: Jobs) -> None:
    """A replacement follows its source trial even after the source job is gone."""
    group, removed, live = jobs
    trial = Trial(job_id=removed.job_id, trial_id=uuid4())
    live.retry_of_trial_id = trial.trial_id
    live.grading_purpose = "replace"
    rows = [removed, live, trial, *_executions(group, removed)]
    arms = _contributing_trials(group_ids=[group.group_id], include_purged=False)
    replacement: Any = arms.selects[1]
    source = replacement.get_final_froms()[0].left.left.element
    linked = (
        sa.select(*source.selected_columns)
        .select_from(*source.get_final_froms())
        .where(source.whereclause)
    )
    assert selected_rows(linked, rows) == [(group.group_id, live.retry_of_trial_id)]


async def test_external_grade_counts_without_its_deleted_execution(
    monkeypatch: pytest.MonkeyPatch, jobs: Jobs
) -> None:
    """Keep the current slot's complete replacement score without its source spend."""
    group, removed, grade = jobs
    group.n_attempts = group.planned_trial_count = 1
    slot = RunGroupAttemptSlot(
        slot_id=uuid4(),
        group_id=group.group_id,
        task_id=removed.task_id,
        target_ordinal=0,
        sample_ordinal=0,
    )
    source = Trial(job_id=removed.job_id, trial_id=uuid4())
    grade.retry_of_trial_id = source.trial_id
    grade.grading_purpose = "replace"
    graded = Trial(job_id=grade.job_id, trial_id=uuid4(), grade_status="complete")
    [execution] = _executions(group, removed)
    execution.slot_id = slot.slot_id
    rows = [
        slot,
        execution,
        RunGroupAttemptCurrentExecution(
            slot_id=slot.slot_id, job_id=removed.job_id, attempt_number=0
        ),
        removed,
        source,
        grade,
        graded,
        TrialReward(
            trial_id=graded.trial_id, dimension="reward", status="scored", value=1
        ),
    ]
    _patch_calc_helpers(monkeypatch)
    monkeypatch.setattr(
        run_group_visibility, "authoritative_trial", lambda trial: sa.true()
    )

    def having(element: Any, **kw: Any) -> Any:
        """Evaluate the last-purge rule for a group with one execution."""
        if isinstance(element, sa.Function) and element.name == "bool_and":
            return next(iter(element.clauses))
        if isinstance(element, sa.Exists):
            query = element.element.element.join(
                RunGroupAttemptExecution,
                RunGroupAttemptExecution.slot_id == RunGroupAttemptSlot.slot_id,
            )
            return sa.literal(bool(selected_rows(query, rows)))
        return None

    def outcomes(query: Any) -> _Result:
        """Run the grade arm of the actual outcome query for this empty lineage."""
        columns = query.selected_columns
        if "job_id" in columns and query._group_by_clauses:
            jobs_query = (
                columns.job_id.table.element.selected_columns.job_id.table.element
            )
            if isinstance(jobs_query, sa.CompoundSelect):
                found = selected_rows(jobs_query.selects[1], rows)
                return _Result([(*row, 1, 0, 0, 0, 0, 0) for row in found])
        return _Result([])

    session = AsyncMock()
    session.execute.side_effect = outcomes
    gone = run_group_visibility._all_purged(group_ids=[group.group_id])
    for status, scored in (("complete", 1), ("incomplete", 0)):
        graded.grade_status = status
        hidden = visitors.replacement_traverse(
            sa.and_(*gone._having_criteria), {}, having
        )
        assert passes(removed, sa.select(JobSubmission).where(hidden)) is (scored == 0)
        [read] = await run_groups._calculated_reads(session, (group,), principal=None)
        assert read.attempts.scored_count == scored
        assert read.cost_usd is None and read.children == []


@pytest.mark.parametrize("viewer", [OWNER, OPERATOR])
@pytest.mark.parametrize("purged", [True, False])
async def test_newer_version_rerun_keeps_the_failure_out_of_shared_storage(
    monkeypatch: pytest.MonkeyPatch, jobs: Jobs, viewer: Principal, purged: bool
) -> None:
    """A purge removes a failed task from the campaign notice but keeps its rerun."""
    group, failed, _ = jobs
    group.campaign_id = uuid4()
    group.launch_request = {
        "run": {"agents": ["nop"], "sandbox": {"provider": "docker"}}
    }
    if not purged:
        failed.purged_at = None
    [execution] = _executions(group, failed)
    current = RunGroupAttemptCurrentExecution(
        slot_id=execution.slot_id, job_id=failed.job_id, attempt_number=0
    )
    newer = Task(task_id=uuid4(), org="org", name="task", version=2)

    def settled(element: Any, **kw: Any) -> Any:
        """No pending retry or group cancellation for this failed slot."""
        if isinstance(element, sa.Function) and element.name == "coalesce":
            return sa.literal(False)
        return None

    def eligible(query: Any) -> _Result:
        """Apply the slot filter to a version-one failure with no regrade."""
        where = visitors.replacement_traverse(query.whereclause, {}, settled)
        if passes((failed, execution, current), sa.select(JobSubmission).where(where)):
            return _Result([(execution.slot_id, False, "org", "task", 1)])
        return _Result([])

    session = AsyncMock()
    session.execute.side_effect = eligible
    session.scalars.side_effect = lambda query: (
        [newer.task_id]
        if query.column_descriptions[0]["entity"] is CampaignTask
        else []
    )
    monkeypatch.setattr(
        run_group_retries, "_void_rerun_pairs", AsyncMock(return_value={})
    )
    monkeypatch.setattr(run_group_retries, "_regrade_holds_slot", sa.false)
    monkeypatch.setattr(run_group_retries, "load_launchable", AsyncMock())
    monkeypatch.setattr(
        run_group_retries,
        "_runnable_newest_members",
        AsyncMock(return_value=([newer], {("org", "task"): newer})),
    )
    monkeypatch.setattr(summaries, "owner_principal", AsyncMock(return_value=OWNER))
    notice = await summaries._newer_versions(session, group)
    assert notice == ([] if purged else [newer.task_id])
    offered = await run_group_retries.newer_version_task_ids(session, group, viewer)
    assert offered == [newer.task_id]
