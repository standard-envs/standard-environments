"""Deleted executions stay out of shared group evidence and paged history."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from selected_reads_support import passes, selected_rows
from test_run_group_skill_overlay_visibility import _group, _sample_read

from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupSummary,
    Trial,
)
from ge_api.services import (
    run_group_retries,
    run_groups,
)
from ge_api.services import run_group_summaries as summaries
from ge_api.services.run_group_visibility import (
    _contributing_trials,
    _trialless_jobs_select,
)
from ge_core.ports.identity import Principal, Role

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


@pytest.mark.parametrize(
    ("viewer", "total"), [("recipient", 1), ("owner", 2), ("operator", 2)]
)
async def test_history_counts_only_jobs_the_page_can_show(
    monkeypatch: pytest.MonkeyPatch, viewer: str, total: int
) -> None:
    """Shared history skips a deleted job. Owners and operators keep it."""
    group = RunGroup(group_id=uuid4(), submitted_by="owner", owner_only=False)
    principal = Principal(
        user_id=viewer, role=Role.ADMIN if viewer == "operator" else Role.CONTRIBUTOR
    )
    live = JobSubmission(job_id=uuid4(), task_id=uuid4(), purged_at=None)
    removed = JobSubmission(job_id=uuid4(), task_id=uuid4(), purged_at=PURGED)
    rows = [live, removed, *_executions(group, live, removed)]
    session: Any = SimpleNamespace(
        get=AsyncMock(return_value=group),
        scalars=AsyncMock(return_value=[group]),
        scalar=AsyncMock(side_effect=lambda query: selected_rows(query, rows)[0][0]),
        execute=AsyncMock(return_value=MagicMock(all=MagicMock(return_value=[]))),
    )
    monkeypatch.setattr(
        run_group_retries, "can_see_run_group", AsyncMock(return_value=True)
    )
    _, found, _ = await run_group_retries.list_run_group_attempt_execution_history(
        session, group.group_id, principal, limit=1, cursor=None
    )
    assert found == total
    page = session.execute.await_args.args[0]
    assert passes((rows[2], live), page)
    assert passes((rows[3], removed), page) is (viewer != "recipient")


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


@pytest.mark.parametrize("purged", [True, False])
async def test_controls_keep_the_audit_cost_out_of_shared_storage(
    monkeypatch: pytest.MonkeyPatch, purged: bool
) -> None:
    """Return the actor's total and store the surviving spend after deletion."""
    group = _group()
    audit = await _sample_read(group)
    audit.cost_usd = 12
    shared = audit.model_copy(update={"cost_usd": 5.0})
    monkeypatch.setattr(summaries, "_run_group_reads", AsyncMock(return_value=[shared]))
    monkeypatch.setattr(
        summaries, "trial_data_visible_to_group_list", AsyncMock(return_value=True)
    )
    stored = RunGroupSummary(group_id=group.group_id)
    session = AsyncMock()
    session.get_one.return_value = group
    session.get.return_value = stored
    session.scalar.return_value = purged
    session.add = MagicMock()
    answer = await summaries.store_answer(session, audit)
    assert answer.cost_usd == 12
    assert stored.summary["cost_usd"] == (5 if purged else 12)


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
