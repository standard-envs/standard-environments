"""Run-group visibility inventory and fail-closed projections."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy as sa
from run_group_summary_support import _row
from run_groups_api_support import USER
from test_custom_benchmark_rounds_api import (
    ADMIN,
    STRANGER,
)
from test_custom_benchmark_rounds_api import (
    _benchmark as _custom_benchmark,
)
from test_custom_benchmark_rounds_api import (
    _group as _custom_group,
)
from test_group_void_rerun import _api_trial, _group_with_voids, _shared_job, _slots
from test_run_audience_keys import READER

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
from ge_api.services.run_groups import _run_group_reads
from ge_api.services.visibility import trial_visible_to
from ge_api.testing import as_user, drain_group_asks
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
    """Job-level privacy applies even when its Trial.owner_only bit is false."""
    group, _task, source_job, source, _voids = await _group_with_local_source(
        session, rewards=(0.99,), void_count=0
    )
    source.owner_only = False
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
