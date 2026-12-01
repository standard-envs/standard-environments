"""Run-group visibility inventory and fail-closed projections."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from analyses_api_support import GZIP, _report
from custom_benchmark_rounds_api_support import (
    ADMIN,
    STRANGER,
)
from custom_benchmark_rounds_api_support import (
    _benchmark as _custom_benchmark,
)
from custom_benchmark_rounds_api_support import (
    _group as _custom_group,
)
from group_void_rerun_support import _api_trial, _group_with_voids, _shared_job, _slots
from run_group_summary_support import _row
from run_groups_api_support import USER
from run_groups_api_support import _benchmark as _task_set
from test_run_audience_keys import READER
from test_run_groups_cohort_api import _finished_groups, _private_benchmark

from ge_api.db.tables import (
    GcpZoneStockout,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupJob,
    RunGroupPlacementDecision,
    RunGroupSummary,
    RunGroupSummaryAsk,
    Task,
    Trial,
    TrialReward,
)
from ge_api.db.tables.jobs import REPLACE_GRADING
from ge_api.services.jobs import may_grade
from ge_api.services.run_group_visibility import (
    group_trial_data_readable_to,
    trial_data_visible_to_group_list,
)
from ge_api.services.run_groups import (
    RunGroupNotFound,
    _run_group_reads,
    read_run_group,
    read_run_groups,
)
from ge_api.services.visibility import trial_visible_to
from ge_api.testing import as_user, drain_group_asks
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


async def _group_with_local_source(
    session,
    *,
    rewards=(0.99, 0.1),
    void_count: int = 1,
):
    """A public benchmark group whose source job retains cost and usage evidence."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    task = tasks[0]
    task.visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(
        session, benchmark, tasks, attempts=3, submitted_by=USER
    )
    source_job, source_trials, voids, _slots = await _shared_job(
        session, group, task, rewards=rewards, voids=void_count
    )
    source_job.estimated_usd = Decimal("2.50")
    source = source_trials[0]
    source.harbor_payload = {
        **source.harbor_payload,
        "_ge_retained_metrics": {
            "total_trajectories": 1,
            "observed_trajectories": 1,
            "known_prompt_tokens": 90,
            "prompt_tokens_covered_trajectories": 1,
        },
    }
    await session.flush()
    return group, task, source_job, source, voids


async def _add_local_regrade(
    session,
    task: Task,
    source: Trial,
    *,
    owner_only: bool,
    submitted_at: datetime | None = None,
):
    """A same-owner, same-task replacement allowed by the production regrade rules."""
    submitted_at = submitted_at or datetime.now(UTC)
    replacement = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=source.submitted_by,
        task_id=source.task_id,
        status=RunStatus.SUCCEEDED,
        submitted_at=submitted_at,
        finished_at=submitted_at,
        harbor_job_config={},
        estimated_usd=None,
        retry_of_trial_id=source.trial_id,
        grading_purpose=REPLACE_GRADING,
    )
    session.add(replacement)
    await session.flush()
    session.add(
        Job(
            job_id=replacement.job_id,
            n_total_trials=1,
            n_completed_trials=1,
            harbor_payload={},
        )
    )
    replacement_trial = _api_trial(replacement.job_id, task, 10, void=False)
    replacement_trial.submitted_by = source.submitted_by
    replacement_trial.owner_only = owner_only
    session.add(replacement_trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=replacement_trial.trial_id,
            dimension="reward",
            value=0.8,
            status=RewardStatus.SCORED,
        )
    )
    await session.flush()
    assert replacement.task_id == source.task_id
    assert replacement.submitted_by == source.submitted_by
    return replacement, replacement_trial


async def test_outranked_private_regrade_does_not_hide_readable_group(
    session, users
) -> None:
    """Only the authoritative replacement controls the shared visibility marker."""
    group, task, _source_job, source, _voids = await _group_with_local_source(session)
    owner = Principal(user_id=source.submitted_by, role=Role.CONTRIBUTOR)
    assert await may_grade(session, source, owner, REPLACE_GRADING)
    private_regrade, private_trial = await _add_local_regrade(
        session, task, source, owner_only=True
    )
    await session.flush()
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is False

    readable_regrade, _readable_trial = await _add_local_regrade(
        session,
        task,
        source,
        owner_only=False,
        submitted_at=private_regrade.submitted_at + timedelta(seconds=2),
    )
    assert readable_regrade.task_id == private_regrade.task_id
    assert readable_regrade.submitted_by == private_regrade.submitted_by
    assert private_trial.owner_only is True
    await session.flush()
    await drain_group_asks(session)

    assert (await _row(session, group.group_id)).trial_data_visible is True


async def test_unreadable_source_with_readable_regrade_withholds_all_derived_data(
    session, users
) -> None:
    """A readable replacement cannot launder its hidden source's retained fields."""
    group, task, source_job, source, voids = await _group_with_local_source(session)
    source.owner_only = True
    _replacement, replacement_trial = await _add_local_regrade(
        session, task, source, owner_only=False
    )
    assert replacement_trial.owner_only is False
    await session.flush()
    [live] = await _run_group_reads(session, (group,))
    assert live.trial_data_visible is False
    assert live.attempts.scored_count is None
    assert live.cost_usd is None
    assert live.retained_metrics is None
    assert live.children[0].outcomes is None
    assert live.children[0].void_trials == []
    assert str(source.trial_id) not in str(live.model_dump(mode="json"))
    assert "TaskImageBuildError" not in str(live.model_dump(mode="json"))
    await drain_group_asks(session)
    row = await _row(session, group.group_id)

    assert row.trial_data_visible is False
    assert row.summary["attempts"]["scored_count"] is None
    assert row.summary["cost_usd"] is None
    assert row.summary["retained_metrics"] is None
    assert row.detail["children"][0]["outcomes"] is None
    assert row.detail["children"][0]["void_trials"] == []
    assert str(source.trial_id) not in str(row.detail)
    assert all(str(trial.trial_id) not in str(row.detail) for trial in voids)
    assert "TaskImageBuildError" not in str(row.detail)
    assert source_job.estimated_usd == Decimal("2.50")


async def test_purged_source_with_readable_regrade_withholds_all_derived_data(
    session, users
) -> None:
    """A purged replaced source still gates cost and retained usage in the summary."""
    group, task, source_job, source, voids = await _group_with_local_source(
        session, rewards=(0.99,), void_count=0
    )
    source.owner_only = True
    _replacement, replacement_trial = await _add_local_regrade(
        session, task, source, owner_only=False
    )
    source_job.purged_at = datetime.now(UTC)
    await session.flush()
    assert await trial_data_visible_to_group_list(
        session, group, trial_ids={replacement_trial.trial_id}
    )
    [live] = await _run_group_reads(session, (group,))
    assert live.trial_data_visible is False
    assert live.attempts.scored_count is None
    assert live.cost_usd is None
    assert live.retained_metrics is None
    assert live.children[0].outcomes is None
    assert live.children[0].void_trials == []
    assert str(source.trial_id) not in str(live.model_dump(mode="json"))
    assert "TaskImageBuildError" not in str(live.model_dump(mode="json"))
    await drain_group_asks(session)
    row = await _row(session, group.group_id)

    assert row.trial_data_visible is False
    assert row.summary["attempts"]["scored_count"] is None
    assert row.summary["cost_usd"] is None
    assert row.summary["retained_metrics"] is None
    assert row.detail["children"][0]["outcomes"] is None
    assert row.detail["children"][0]["void_trials"] == []
    assert str(source.trial_id) not in str(row.detail)
    assert all(str(trial.trial_id) not in str(row.detail) for trial in voids)
    assert "TaskImageBuildError" not in str(row.detail)


async def test_owner_only_trial_with_null_submitter_withholds_shared_group(
    client, session, users
) -> None:
    """A NULL owner id fails closed for the synthetic dataset operator audience."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="owner-only-null-submitter"
    )
    trials[0].owner_only = True
    trials[0].submitted_by = None
    await session.flush()
    await drain_group_asks(session)

    row = await _row(session, group_id)
    assert row.trial_data_visible is False
    assert row.summary["attempts"]["scored_count"] is None
    assert row.detail["children"][0]["outcomes"] is None


async def test_a_trial_turned_owner_only_withholds_a_stored_visible_row(
    session, users
) -> None:
    """The trials trigger re-asks for a group whose stored row's trial turns private."""
    group, _task, _job, source, _voids = await _group_with_local_source(
        session, rewards=(0.99,), void_count=0
    )
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is True

    source.owner_only = True
    await session.flush()
    await drain_group_asks(session)

    row = await _row(session, group.group_id)
    assert row.trial_data_visible is False
    assert row.summary["cost_usd"] is None
    assert row.detail["children"][0]["outcomes"] is None


@pytest.mark.parametrize("cache_state", ["missing", "unusable"])
async def test_dataset_list_fallback_withholds_null_owner_trial(
    client, session, users, cache_state
) -> None:
    """A REST fallback masks the same data as an absent or unusable stored row."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key=f"dataset-fallback-{cache_state}"
    )
    trials[0].owner_only = True
    trials[0].submitted_by = None
    await session.flush()
    await drain_group_asks(session)
    if cache_state == "missing":
        await session.execute(
            sa.delete(RunGroupSummary).where(RunGroupSummary.group_id == group_id)
        )
    else:
        row = await _row(session, group_id)
        row.summary = {**row.summary, "progress": "broken"}
    await session.flush()
    group = await session.get(RunGroup, group_id)
    assert group is not None

    response = await client.get(
        f"/run-groups?dataset_id={group.dataset_id}", headers=as_user(ADMIN)
    )

    assert response.status_code == 200, response.text
    [read] = response.json()["items"]
    assert read["trial_data_visible"] is False
    assert read["attempts"]["scored_count"] is None
    assert read["children"][0]["outcomes"] is None


async def test_dataset_list_fallback_applies_shared_mask_to_recalculation(
    client, session, users, monkeypatch
) -> None:
    """A false recalc marker cannot return the principal=None payload unchanged."""
    from ge_api.services import run_group_summaries

    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="dataset-fallback-recalculation-mask"
    )
    trials[0].owner_only = True
    await session.flush()
    await drain_group_asks(session)
    group = await session.get(RunGroup, group_id)
    assert group is not None
    [unredacted] = await _run_group_reads(
        session,
        (group,),
        principal=Principal(user_id=USER, role=Role.CONTRIBUTOR),
    )
    assert unredacted.trial_data_visible is True
    await session.execute(
        sa.delete(RunGroupSummary).where(RunGroupSummary.group_id == group_id)
    )
    await session.flush()

    original_recalc = run_group_summaries._run_group_reads

    async def recalc_without_mask(_session, groups, *, principal=None):
        """Expose the fallback's false marker without applying its required mask."""
        if group_id not in {row.group_id for row in groups}:
            return await original_recalc(_session, groups, principal=principal)
        assert principal is None
        return [unredacted.model_copy(update={"trial_data_visible": False})]

    monkeypatch.setattr(run_group_summaries, "_run_group_reads", recalc_without_mask)
    response = await client.get(
        f"/run-groups?dataset_id={group.dataset_id}", headers=as_user(ADMIN)
    )

    assert response.status_code == 200, response.text
    [read] = response.json()["items"]
    assert read["trial_data_visible"] is False
    assert read["attempts"]["scored_count"] is None
    assert read["children"][0]["outcomes"] is None


@pytest.mark.parametrize(
    "private_job_config",
    [{"owner_only": True}, {"skill_overlay": {"owner_only": True}}],
    ids=["job-owner-only", "private-skill-overlay"],
)
async def test_private_job_evidence_withholds_the_group_summary(
    session, users, private_job_config
) -> None:
    """Making a job private after its group's row is stored asks for the group again,
    and the new row withholds it even though its Trial.owner_only bit is false."""
    group, _task, source_job, source, _voids = await _group_with_local_source(
        session, rewards=(0.99,), void_count=0
    )
    source.owner_only = False
    await session.flush()
    await drain_group_asks(session)
    visible = await _row(session, group.group_id)
    assert visible.trial_data_visible is True
    assert visible.summary["retained_metrics"] is not None
    assert visible.detail["children"][0]["outcomes"] is not None

    source_job.harbor_job_config = {
        **source_job.harbor_job_config,
        **private_job_config,
    }
    await session.flush()
    await drain_group_asks(session)

    row = await _row(session, group.group_id)
    assert row.trial_data_visible is False
    assert row.summary["cost_usd"] is None
    assert row.summary["retained_metrics"] is None
    assert row.detail["children"][0]["outcomes"] is None


@pytest.mark.parametrize(
    "private_job_config",
    [{"owner_only": True}, {"skill_overlay": {"owner_only": True}}],
    ids=["job-owner-only", "private-skill-overlay"],
)
async def test_a_private_job_whose_submitter_is_gone_stays_hidden(
    session, users, private_job_config
) -> None:
    """A deleted account nulls its job's submitter, and that job's trials stay hidden
    from every other reader and audience instead of passing as an unknown owner."""
    group, _task, source_job, source, _voids = await _group_with_local_source(
        session, rewards=(0.99,), void_count=0
    )
    source.owner_only = False
    source_job.harbor_job_config = {
        **source_job.harbor_job_config,
        **private_job_config,
    }
    await session.flush()

    async def visible(principal: Principal | None, **audience) -> bool | None:
        """The trial predicate's answer on the source trial for one reader."""
        return await session.scalar(
            sa.select(trial_visible_to(principal, **audience)).where(
                Trial.trial_id == source.trial_id
            )
        )

    assert await visible(Principal(user_id=USER, role=Role.CONTRIBUTOR)) is True
    source_job.submitted_by = None
    await session.flush()

    assert await visible(Principal(user_id=READER, role=Role.CONTRIBUTOR)) is False
    assert await visible(Principal(user_id=ADMIN, role=Role.ADMIN)) is False
    assert await visible(Principal(user_id="", role=Role.ADMIN)) is False
    assert await visible(None, benchmark_id=group.custom_benchmark_id) is False


async def test_visitor_trial_read_requires_a_public_task(session, users) -> None:
    """The anonymous trial predicate does not admit a private task's evidence."""
    _group, task, _job, source, _voids = await _group_with_local_source(
        session, rewards=(0.99,), void_count=0
    )
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    visible = await session.scalar(
        sa.select(trial_visible_to(None)).where(Trial.trial_id == source.trial_id)
    )

    assert visible is False


async def test_withheld_group_redacts_execution_state_and_progress(
    client, session, users
) -> None:
    """A hidden trial also hides child status, VM phase, progress and elapsed time."""
    group_id, job, _task, trials = await _group_with_voids(
        client, session, key="withheld-execution-state"
    )
    job.status = RunStatus.RUNNING
    job.terminal_status = None
    job.finished_at = None
    trials[0].owner_only = True
    await session.flush()
    assert job.status is RunStatus.RUNNING
    group = await session.get(RunGroup, group_id)
    assert group is not None
    [full] = await _run_group_reads(
        session, (group,), principal=Principal(user_id=USER, role=Role.CONTRIBUTOR)
    )
    assert full.children[0].status is RunStatus.RUNNING
    assert full.children[0].stage is not None
    assert full.children[0].phase == "agent"
    assert full.progress.running_count > 0
    assert full.elapsed_seconds is not None
    await session.flush()

    [live] = await _run_group_reads(session, (group,))

    assert live.trial_data_visible is False
    assert live.children[0].status is None
    assert live.children[0].stage is None
    assert live.children[0].phase is None
    assert all(value is None for value in live.progress.model_dump().values())
    assert live.elapsed_seconds is None
    session.add(RunGroupSummaryAsk(group_id=group_id))
    await session.flush()
    await drain_group_asks(session)
    row = await _row(session, group_id)
    assert row.detail["children"][0]["status"] is None
    assert row.detail["children"][0]["stage"] is None
    assert row.detail["children"][0]["phase"] is None
    assert all(value is None for value in row.summary["progress"].values())
    assert row.summary["elapsed_seconds"] is None
    assert row.summary["has_nonterminal_child"] is False
    assert row.summary["has_analyzable_slots"] is False

    # STA-67: a failed child's trace fields are trial-derived, so a withheld read
    # blanks them with the error they describe.
    task = await session.get(Task, job.task_id)
    assert task is not None
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name="trial-failed",
        task_id=task.task_id,
        task_name=task.name,
        agent_name="nop",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={ATTEMPT_FAILURE_KEY: {"message": "grader refused to score"}},
    )
    session.add(trial)
    await session.flush()
    job.status = RunStatus.FAILED
    job.terminal_status = RunStatus.FAILED
    job.last_error = "grader refused to score"
    job.failure_stage = "grader"
    job.failure_reason = "verifier_not_scored"
    await session.flush()
    [failed] = await _run_group_reads(
        session, (group,), principal=Principal(user_id=USER, role=Role.CONTRIBUTOR)
    )
    assert failed.children[0].error == "grader refused to score"
    assert failed.children[0].failure_stage == "grader"
    assert failed.children[0].failure_reason == "verifier_not_scored"
    assert failed.children[0].failure_trial_id == trial.trial_id
    await session.flush()
    [withheld] = await _run_group_reads(session, (group,))
    assert withheld.root_error is None
    assert withheld.root_error_task_id is None
    assert withheld.children[0].error is None
    assert withheld.children[0].failure_stage is None
    assert withheld.children[0].failure_reason is None
    assert withheld.children[0].failure_trial_id is None
    session.add(RunGroupSummaryAsk(group_id=group_id))
    await session.flush()
    await drain_group_asks(session)
    row = await _row(session, group_id)
    assert row.summary["root_error"] is None
    assert row.detail["children"][0]["failure_stage"] is None
    assert row.detail["children"][0]["failure_reason"] is None
    assert row.detail["children"][0]["failure_trial_id"] is None


async def test_withheld_lineage_route_uses_a_non_owner_reader(
    client, session, users
) -> None:
    """A public benchmark reader with no trial access gets no lineage outcomes."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    tasks[0].visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    _job, trials, _voids, _slots = await _shared_job(
        session, group, tasks[0], rewards=(0.5,), voids=0
    )
    trials[0].owner_only = True
    trials[0].submitted_by = STRANGER
    await session.flush()

    response = await client.get(
        f"/run-groups/{group.group_id}/lineage", headers=as_user(READER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["items"] == []
    assert response.json()["total"] == 0


@pytest.mark.parametrize(
    "private_job_config",
    [{"owner_only": True}, {"skill_overlay": {"owner_only": True}}],
    ids=["job-owner-only", "private-skill-overlay"],
)
async def test_a_trialless_private_job_withholds_the_group(
    session, users, private_job_config
) -> None:
    """A running job with no Trial row yet gets the job-level check a trial would."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    task = tasks[0]
    task.visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=USER,
        task_id=task.task_id,
        status=RunStatus.RUNNING,
        harbor_job_config={},
        estimated_usd=None,
    )
    session.add(job)
    await session.flush()
    session.add(
        RunGroupJob(group_id=group.group_id, task_id=task.task_id, job_id=job.job_id)
    )
    await _slots(session, group, task, job, 1)
    reader = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)

    async def readable() -> bool:
        """The stored-read predicate's verdict for the reader."""
        return bool(
            await session.scalar(
                sa.select(group_trial_data_readable_to(reader)).where(
                    RunGroup.group_id == group.group_id
                )
            )
        )

    assert await trial_data_visible_to_group_list(session, group) is True
    assert await readable() is True

    job.harbor_job_config = {**job.harbor_job_config, **private_job_config}
    await session.flush()
    await drain_group_asks(session)

    assert (await _row(session, group.group_id)).trial_data_visible is False
    assert await trial_data_visible_to_group_list(session, group) is False
    assert (
        await trial_data_visible_to_group_list(session, group, principal=reader)
        is False
    )
    assert await readable() is False
    [shared] = await _run_group_reads(session, (group,))
    [live] = await _run_group_reads(session, (group,), principal=reader)
    for read in (shared, live):
        assert read.trial_data_visible is False
        assert read.children[0].status is None
        assert read.progress.running_count is None


async def test_a_withheld_group_hides_its_stockout_and_quota_pacing(
    client, session, users
) -> None:
    """Both badges exist only once the group's work is placed, so a reader who may
    not open its trials learns neither that it runs nor how large its wave is."""
    group_id, job, _task, trials = await _group_with_voids(
        client, session, key="withheld-placement-badges"
    )
    job.status = RunStatus.RUNNING
    job.terminal_status = None
    job.finished_at = None
    session.add(
        RunGroupPlacementDecision(
            group_id=group_id,
            candidate_index=0,
            region="us-central1",
            zone="us-central1-a",
            machine_type="n2-standard-4",
            quota_paced_metric="CPUS",
            quota_paced_headroom=8.0,
            quota_paced_limit=24.0,
            quota_paced_wave_size=2,
            quota_paced_group_size=4,
        )
    )
    session.add(
        GcpZoneStockout(
            zone="us-central1-a",
            machine_type="n2-standard-4",
            reason_code="ZONE_RESOURCE_POOL_EXHAUSTED",
        )
    )
    await session.flush()
    group = await session.get(RunGroup, group_id)
    assert group is not None
    owner = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    [full] = await _run_group_reads(session, (group,), principal=owner)
    assert full.stockout is not None
    assert full.quota_paced is not None
    trials[0].owner_only = True
    await session.flush()

    [shared] = await _run_group_reads(session, (group,))
    [still_full] = await _run_group_reads(session, (group,), principal=owner)
    await drain_group_asks(session)
    row = await _row(session, group_id)

    assert shared.trial_data_visible is False
    assert shared.stockout is None
    assert shared.quota_paced is None
    assert row.summary["stockout"] is None
    assert row.summary["quota_paced"] is None
    assert still_full.trial_data_visible is True
    assert still_full.stockout is not None
    assert still_full.quota_paced is not None


async def test_a_recalculated_list_row_masks_what_its_stored_row_masks(
    client, session, users, monkeypatch
) -> None:
    """A list reader gets the same values whether the group's stored row is current
    or missing and recalculated for the shared audience."""
    from ge_api.services import run_group_summaries

    group_id, _job, _task, _trials = await _group_with_voids(
        client, session, key="recalculated-reader-mask"
    )
    await drain_group_asks(session)
    group = await session.get(RunGroup, group_id)
    assert group is not None
    assert (await _row(session, group_id)).trial_data_visible is True
    # Stands in for a reader who cannot open a trial the shared audience can; no
    # fixture makes one (reachability unproven).
    monkeypatch.setattr(
        run_group_summaries,
        "group_trial_data_readable_to",
        lambda _principal, _group=RunGroup: sa.false(),
    )

    async def listed() -> dict:
        """The reader's one list item for the group's dataset."""
        response = await client.get(
            f"/run-groups?dataset_id={group.dataset_id}", headers=as_user(ADMIN)
        )
        assert response.status_code == 200, response.text
        [read] = response.json()["items"]
        return read

    stored = await listed()
    await session.execute(
        sa.delete(RunGroupSummary).where(RunGroupSummary.group_id == group_id)
    )
    await session.flush()
    recalculated = await listed()

    assert stored["trial_data_visible"] is False
    assert stored["attempts"]["scored_count"] is None
    assert recalculated == stored


async def test_a_withheld_groups_analyses_stay_hidden_from_its_shared_reader(
    client, session, users, tmp_path: Path
) -> None:
    """An analysis is derived from the group's trials, so a shared reader who may not
    open one of them lists and opens none of the group's analyses."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    tasks[0].visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    _job, trials, _voids, _slots = await _shared_job(
        session, group, tasks[0], rewards=(0.5,), voids=0
    )
    await session.commit()
    published = await client.post(
        f"/analyses?group_id={group.group_id}&producer=run-analysis",
        content=_report(tmp_path / "r"),
        headers={**as_user(USER), **GZIP},
    )
    assert published.status_code == 201, published.text
    url = f"/analyses/{published.json()['analysis_id']}"
    listing = f"/analyses?group_id={group.group_id}"
    reader = as_user(READER)
    assert (await client.get(url, headers=reader)).status_code == 200
    assert len((await client.get(listing, headers=reader)).json()) == 1

    trials[0].owner_only = True
    trials[0].submitted_by = STRANGER
    await session.commit()

    for path in (url, f"{url}/files/content?path=SUMMARY.md"):
        assert (await client.get(path, headers=reader)).status_code == 404
    assert (await client.get(listing, headers=reader)).json() == []
    assert (await client.get(url, headers=as_user(USER))).status_code == 200


async def test_a_cohort_lists_no_group_whose_trials_its_reader_cannot_open(
    client, session, users
) -> None:
    """A cohort member tells its reader that the group finished fully graded, so a
    group holding a trial that reader may not open stays out of the cohort."""
    _, tasks = await _task_set(session, count=1)
    benchmark_id = await _private_benchmark(
        session, tasks, owner="dev-admin", name="Withheld cohort"
    )
    published = await client.post(
        f"/custom-benchmarks/{benchmark_id}/publish", headers=as_user("dev-admin")
    )
    assert published.status_code == 200, published.text
    groups = await _finished_groups(
        client, session, benchmark_id, tasks, (USER, "dev-admin"), key="withheld"
    )
    mine, theirs = groups[USER], groups["dev-admin"]
    reader = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    async def members() -> set[str]:
        """The group ids USER's cohort lists."""
        cohort = await client.get(f"/run-groups/{mine}/cohort", headers=as_user(USER))
        assert cohort.status_code == 200, cohort.text
        return {member["group_id"] for member in cohort.json()["members"]}

    async def readable() -> bool:
        """Whether USER may open every trial behind the other account's group."""
        query = sa.select(group_trial_data_readable_to(reader)).where(
            RunGroup.group_id == UUID(theirs)
        )
        return bool(await session.scalar(query))

    assert await readable() is True
    assert await members() == {mine, theirs}

    await session.execute(
        sa.update(Trial)
        .where(Trial.submitted_by == "dev-admin")
        .values(owner_only=True)
    )
    await session.commit()

    assert await readable() is False
    assert await members() == {mine}
    through_theirs = f"/run-groups/{theirs}/cohort"
    assert (await client.get(through_theirs, headers=as_user(USER))).status_code == 409
    owner = await client.get(through_theirs, headers=as_user("dev-admin"))
    assert owner.status_code == 200, owner.text
    assert theirs in {member["group_id"] for member in owner.json()["members"]}


@pytest.mark.parametrize("landing", ["before_first", "after_first", "after_second"])
@pytest.mark.parametrize("batched", [False, True])
async def test_a_hidden_regrade_beside_the_grant_lookup_never_reaches_the_reader(
    session, users, monkeypatch, batched, landing
) -> None:
    """A hidden regrade committed before either grant lookup withholds the read, and
    one committed after the second is absent, because the values come between them."""
    from ge_api.services import run_groups

    group, task, _source_job, source, _voids = await _group_with_local_source(session)
    await session.commit()
    reader = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)

    async def read():
        """The reader's one read of the group, by the single or the batched path."""
        if batched:
            [result] = await read_run_groups(session, [group.group_id], reader)
            return result
        return await read_run_group(session, group.group_id, reader)

    before = await read()
    assert before.trial_data_visible is True
    lookup = run_groups._evidence_readable_groups
    landed = []
    calls = []

    async def regrade():
        """Commit an owner-only regrade of the source, which the reader cannot open."""
        _job, trial = await _add_local_regrade(session, task, source, owner_only=True)
        await session.commit()
        landed.append(trial)

    async def lookup_with_regrade(*args, **kwargs):
        """Run the real grant lookup with the regrade landing at the *landing* point."""
        calls.append(None)
        if landing == "before_first" and len(calls) == 1:
            await regrade()
        readable = await lookup(*args, **kwargs)
        if (landing, len(calls)) in {("after_first", 1), ("after_second", 2)}:
            await regrade()
        return readable

    monkeypatch.setattr(run_groups, "_evidence_readable_groups", lookup_with_regrade)
    during = await read()
    monkeypatch.setattr(run_groups, "_evidence_readable_groups", lookup)

    [hidden] = landed
    assert len(calls) == 2
    assert (await read()).trial_data_visible is False
    assert str(hidden.trial_id) not in str(during.model_dump(mode="json"))
    if landing == "after_second":
        assert during == before
    else:
        assert during.trial_data_visible is False
        assert during.attempts.scored_count is None


@pytest.mark.parametrize("path", ["single", "batched", "shared"])
async def test_a_hidden_regrade_replaced_during_the_calculation_still_withholds(
    session, users, monkeypatch, path
) -> None:
    """The values use a hidden regrade that a readable one replaces before the second
    lookup; the first lookup saw the hidden one, so the read is withheld."""
    from ge_api.services import run_groups

    group, task, _source_job, source, _voids = await _group_with_local_source(session)
    hidden_job, hidden = await _add_local_regrade(
        session, task, source, owner_only=True
    )
    await session.commit()
    reader = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)

    async def read():
        """The read by *path*: single, batched, or the shared summary's calculation."""
        if path == "batched":
            [result] = await read_run_groups(session, [group.group_id], reader)
            return result
        if path == "shared":
            [result] = await _run_group_reads(session, (group,))
            return result
        return await read_run_group(session, group.group_id, reader)

    assert (await read()).trial_data_visible is False
    calculate = run_groups._calculated_reads

    async def calculate_then_replace(*args, **kwargs):
        """Calculate with the hidden regrade current, then commit a readable one."""
        reads = await calculate(*args, **kwargs)
        await _add_local_regrade(
            session,
            task,
            source,
            owner_only=False,
            submitted_at=hidden_job.submitted_at + timedelta(seconds=2),
        )
        await session.commit()
        return reads

    monkeypatch.setattr(run_groups, "_calculated_reads", calculate_then_replace)
    during = await read()
    monkeypatch.setattr(run_groups, "_calculated_reads", calculate)

    assert (await read()).trial_data_visible is True
    assert during.trial_data_visible is False
    assert during.attempts.scored_count is None
    assert str(hidden.trial_id) not in str(during.model_dump(mode="json"))


async def test_a_reader_without_a_grant_is_refused_before_any_value_is_calculated(
    session, users, monkeypatch
) -> None:
    """An ungranted reader's single or batched read gets the 404 before any values are
    calculated, even when the batch also names a group it can read."""
    from ge_api.services import run_groups

    readable, *_ = await _group_with_local_source(session)
    benchmark, tasks = await _custom_benchmark(session, count=1)
    private = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    await _shared_job(session, private, tasks[0], rewards=(0.99,), voids=0)
    await session.flush()
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    calculated: list[UUID] = []
    calculate = run_groups._calculated_reads

    async def recorded(session, groups, **kwargs):
        """Record each group whose values are calculated, then calculate them."""
        calculated.extend(group.group_id for group in groups)
        return await calculate(session, groups, **kwargs)

    monkeypatch.setattr(run_groups, "_calculated_reads", recorded)
    with pytest.raises(RunGroupNotFound):
        await read_run_group(session, private.group_id, stranger)
    with pytest.raises(RunGroupNotFound):
        await read_run_groups(session, [readable.group_id, private.group_id], stranger)
    assert calculated == []
    read = await read_run_group(session, readable.group_id, stranger)
    assert read.group_id == readable.group_id
    assert calculated == [readable.group_id]


async def test_an_ungranted_reader_gets_the_missing_groups_404(
    session, users, caplog
) -> None:
    """An ungranted reader gets the same error text as for an id that names no group,
    and no log line."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    await _shared_job(session, group, tasks[0], rewards=(0.99,), voids=0)
    await session.flush()
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    missing = uuid4()

    caplog.set_level("DEBUG", logger="ge_api")
    for read in (read_run_group, read_run_groups):
        for group_id in (group.group_id, missing):
            asked = group_id if read is read_run_group else [group_id]
            with pytest.raises(RunGroupNotFound) as raised:
                await read(session, asked, stranger)
            assert str(raised.value) == f"no run group {group_id}"
    assert not [r for r in caplog.records if str(group.group_id) in r.getMessage()]


@pytest.mark.parametrize("mid_read", ["purged", "superseded"])
@pytest.mark.parametrize("path", ["single", "batched"])
async def test_admin_read_withholds_when_regrade_purged_or_superseded_mid_read(
    session,
    users,
    monkeypatch,
    tmp_path: Path,
    bundle_storage,
    path: str,
    mid_read: str,
) -> None:
    """An admin read snapshots trial visibility before calculating totals, so a private
    regrade purged or superseded during `_calculated_reads` still withholds the read."""
    from ge_api.services import run_groups
    from ge_api.services.bundles import ingest_bundle
    from ge_api.services.jobs import retry_grading_job
    from ge_api.services.owned_run_deletion import (
        delete_owned_runs,
        preview_owned_deletion,
    )
    from ge_api.services.results import ingest_job_result
    from ge_api.testing import local_trial_dir, ship_local_run, write_bundle
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings
    from ge_core.models.market import CredentialSource

    owner = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    admin = Principal(user_id=ADMIN, role=Role.ADMIN)
    group, task, source_job, source, _voids = await _group_with_local_source(
        session, rewards=(0.99,), void_count=0
    )
    if mid_read == "superseded":
        bundle = await ingest_bundle(
            session,
            bundle_storage,
            owner,
            write_bundle(tmp_path / "bundle", name=f"{task.org}/{task.name}"),
        )
        task.archive_digest = bundle.task.archive_digest
        bundle.task.visibility = TaskVisibility.BENCHMARK
        source_job.environment = "docker"
        source_job.harbor_job_config = {"agents": [{"name": "nop"}]}
        source.harbor_payload = {
            **source.harbor_payload,
            "agent_result": {"completed": True},
        }
        trial_dir = local_trial_dir(tmp_path / "runs", source_job, source.trial_name)
        (trial_dir / "agent").mkdir(parents=True)
        (trial_dir / "agent" / "trajectory.json").write_text("[]")
        (trial_dir / "artifacts").mkdir()
        (trial_dir / "artifacts" / "manifest.json").write_text("[]")
        (trial_dir / "config.json").write_text("{}")
        (trial_dir / "result.json").write_text("{}")
        await ship_local_run(session, source_job, bundle_storage)

    hidden_job, hidden = await _add_local_regrade(
        session,
        task,
        source,
        owner_only=True,
        submitted_at=datetime.now(UTC) - timedelta(seconds=10),
    )
    hidden_job.environment = "docker"
    await session.commit()

    async def read():
        """Read *group* as an admin by the single or batched `_granted_reads` path."""
        if path == "batched":
            [result] = await read_run_groups(session, [group.group_id], admin)
            return result
        return await read_run_group(session, group.group_id, admin)

    before = await read()
    assert before.trial_data_visible is False
    assert before.attempts.scored_count is None
    calculate = run_groups._calculated_reads

    async def calculate_then_mutate(*args, **kwargs):
        """Calculate while the private regrade is active, then purge or supersede it."""
        reads = await calculate(*args, **kwargs)
        if mid_read == "purged":
            preview = await preview_owned_deletion(session, USER, [hidden_job.job_id])
            deleted = await delete_owned_runs(
                session,
                USER,
                preview["preview_token"],
                live_relay_store=None,
                data_root=tmp_path,
            )
            assert deleted["deleted_job_ids"] == [hidden_job.job_id]
        else:
            replacement = await retry_grading_job(
                session,
                source.trial_id,
                meter=NoopCostMeter(MeterSettings()),
                principal=owner,
                storage=bundle_storage,
                task_id=task.task_id,
                may_spend_owner_keys=False,
            )
            finished = hidden_job.submitted_at + timedelta(seconds=2)
            trial_id = uuid4()
            await ingest_job_result(
                session,
                replacement.job_id,
                {
                    "id": str(uuid4()),
                    "started_at": finished.isoformat(),
                    "finished_at": finished.isoformat(),
                    "n_total_trials": 1,
                    "trial_results": [
                        {
                            "id": str(trial_id),
                            "task_name": task.name,
                            "trial_name": f"regrade-{trial_id}",
                            "agent_info": {
                                "name": "nop",
                                "version": "1.0.0",
                                "model_info": {"name": "nop", "provider": "openai"},
                            },
                            "agent_result": {
                                "n_input_tokens": 10,
                                "n_cache_tokens": 0,
                                "n_output_tokens": 10,
                                "cost_usd": None,
                            },
                            "agent_execution": {
                                "started_at": finished.isoformat(),
                                "finished_at": finished.isoformat(),
                            },
                            "verifier_result": {"rewards": {"reward": 0.6}},
                            "verifier_environment_mode": "separate",
                            "exception_info": None,
                            "started_at": finished.isoformat(),
                            "finished_at": finished.isoformat(),
                        }
                    ],
                },
                submitted_by=USER,
                credential_source=CredentialSource.BYO_API_KEY,
            )
            replacement.status = RunStatus.SUCCEEDED
            replacement.finished_at = finished
            replacement.submitted_at = finished
            await session.commit()
        return reads

    monkeypatch.setattr(run_groups, "_calculated_reads", calculate_then_mutate)
    during = await read()
    monkeypatch.setattr(run_groups, "_calculated_reads", calculate)

    assert during.trial_data_visible is False
    assert during.attempts.scored_count is None
    assert str(hidden.trial_id) not in str(during.model_dump(mode="json"))
    assert (await read()).trial_data_visible is True
