"""Run-group visibility inventory and fail-closed projections."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_group_summary_support import ASK_COLUMN_CHANGES, _asked, _migration
from run_groups_api_support import USER, _benchmark
from test_custom_benchmark_rounds_api import (
    ADMIN,
    OWNER,
    STRANGER,
)
from test_custom_benchmark_rounds_api import (
    _benchmark as _custom_benchmark,
)
from test_custom_benchmark_rounds_api import (
    _group as _custom_group,
)
from test_group_void_rerun import _api_trial, _group_with_voids, _shared_job, _slots
from test_run_audience_keys import READER, VIEWERS
from test_run_list_rows import _both_reads

from ge_api.db.tables import (
    CustomBenchmark,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    RunGroupSummary,
    RunGroupSummaryAsk,
    Task,
    TaskRunReturn,
    Trial,
    TrialReward,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare, CustomBenchmarkTask
from ge_api.db.tables.identity import User
from ge_api.db.tables.jobs import REPLACE_GRADING
from ge_api.db.tables.tasks import GENERATED_ORIGIN_APPROVED
from ge_api.services import run_group_summaries as summaries
from ge_api.services.jobs import may_grade
from ge_api.services.run_group_visibility import (
    _group_list_audience,
    group_trial_data_readable_to,
    trial_data_visible_to_group_list,
)
from ge_api.services.run_groups import _run_group_reads, read_run_group
from ge_api.services.score_projection import project_family
from ge_api.services.sync_reads import (
    GroupListSelection,
    SyncResource,
    readable_group_lists,
)
from ge_api.services.visibility import trial_visible_to
from ge_api.testing import as_user, drain_group_asks
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


async def _row(session, group_id: UUID) -> RunGroupSummary:
    """The group's persisted summary after queued work has flushed."""
    await session.flush()
    row = await session.get(RunGroupSummary, group_id, populate_existing=True)
    assert row is not None
    return row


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


async def _group_with_external_private_regrade(session, *, seed: str):
    """A private-benchmark group with a scored regrade on an external private fork."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    source_task = tasks[0]
    source_task.visibility = TaskVisibility.PRIVATE
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    _job, source_trials, _voids, _slots = await _shared_job(
        session, group, source_task, rewards=(0.5,), voids=0
    )

    _dataset_id, parents = await _benchmark(session, count=1)
    parent = parents[0]
    parent.visibility = TaskVisibility.BENCHMARK
    fork = Task(
        org=parent.org,
        name=f"{seed}-{uuid4().hex}",
        version=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title=parent.title,
        domain=parent.domain,
        state=ReviewState.DRAFT,
        provenance=parent.provenance,
        forked_from_digest=parent.digest,
        visibility=TaskVisibility.PRIVATE,
    )
    access_benchmark, access_tasks = await _custom_benchmark(session, count=1)
    access_benchmark.visibility = "public"
    access_benchmark.published_at = datetime.now(UTC)
    access_benchmark.published_by = ADMIN
    access_member = await session.scalar(
        sa.select(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == access_benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == access_tasks[0].task_id,
        )
    )
    assert access_member is not None
    session.add(fork)
    await session.flush()
    access_member.task_id = fork.task_id
    access_member.task_digest = fork.digest

    replacement = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=fork.task_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
        estimated_usd=None,
        retry_of_trial_id=source_trials[0].trial_id,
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
    regrade_trial = _api_trial(replacement.job_id, fork, 1, void=False)
    session.add(regrade_trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=regrade_trial.trial_id,
            dimension="reward",
            value=0.75,
            status=RewardStatus.SCORED,
        )
    )
    await session.flush()
    return group, parent, fork, access_member


async def test_a_new_benchmark_reader_cannot_read_stale_trial_data(
    session, users
) -> None:
    """A safe shared row stays withheld when a new sharee arrives."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.owner_id = ADMIN
    (await session.get(User, "dev-dev")).role = Role.CONTRIBUTOR
    group = await _custom_group(session, benchmark, tasks, submitted_by=ADMIN)
    _job, trials, _voids, _slots = await _shared_job(
        session, group, tasks[0], rewards=(0.99,), voids=0
    )
    trials[0].submitted_by = ADMIN
    trials[0].owner_only = True
    await session.flush()
    [full] = await _run_group_reads(session, (group,))
    await summaries.store_run_group(session, group, full)
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).summary["attempts"][
        "scored_count"
    ] is None

    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            can_edit=False,
            granted_by=ADMIN,
        )
    )
    await session.flush()
    reader = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)

    stored = await summaries.read_stored_run_group(session, group.group_id, reader)
    listed, total = await summaries.list_run_groups(
        session,
        reader,
        dataset_id=None,
        custom_benchmark_id=benchmark.benchmark_id,
        limit=10,
        offset=0,
    )
    owner = await summaries.read_stored_run_group(
        session, group.group_id, Principal(user_id=ADMIN, role=Role.ADMIN)
    )
    allowed = await readable_group_lists(
        session,
        reader,
        [GroupListSelection(custom_benchmark_id=benchmark.benchmark_id)],
    )

    assert stored.attempts.scored_count is None
    assert total == 1
    assert listed[0].attempts.scored_count is None
    assert owner.attempts.scored_count == 1
    assert SyncResource(kind="run_group_withheld", id=group.group_id) in allowed
    assert await _asked(session, group.group_id) == 0

    row = await _row(session, group.group_id)
    assert row.summary["attempts"]["scored_count"] is None
    assert row.detail["children"][0]["outcomes"] is None


async def test_a_private_benchmark_share_keeps_common_trial_values_visible(
    session, users
) -> None:
    """The owner and a read-share holder both open ordinary private-task trials."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    task = tasks[0]
    task.visibility = TaskVisibility.PRIVATE
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    _job, trials, _voids, _slots = await _shared_job(
        session, group, task, rewards=(0.99,), voids=0
    )
    trials[0].submitted_by = OWNER
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.flush()
    [full] = await _run_group_reads(session, (group,))
    await summaries.store_run_group(session, group, full)
    await drain_group_asks(session)

    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    grantee = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    owner_read = await read_run_group(session, group.group_id, owner)
    grantee_read = await read_run_group(session, group.group_id, grantee)
    row = await _row(session, group.group_id)

    assert row.trial_data_visible is True
    assert owner_read.attempts.scored_count == 1
    assert grantee_read.attempts.scored_count == 1
    assert await _asked(session, group.group_id) == 0


async def test_a_dataset_group_withholds_owner_only_trials_from_operators(
    client, session, users
) -> None:
    """A dataset group row is safe for admins who cannot open its owner-only trial."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="dataset-owner-only-trial"
    )
    trials[0].owner_only = True
    await session.flush()
    group = await session.get(RunGroup, group_id)
    [full] = await _run_group_reads(session, (group,))
    await summaries.store_run_group(session, group, full)
    await drain_group_asks(session)

    operator = Principal(user_id=ADMIN, role=Role.ADMIN)
    live = await read_run_group(session, group_id, operator)
    stored = await summaries.read_stored_run_group(session, group_id, operator)
    row = await _row(session, group_id)

    assert row.trial_data_visible is False
    assert live.attempts.scored_count is None
    assert stored.attempts.scored_count is None


async def test_a_public_benchmark_reader_gets_no_values_from_an_owner_only_trial(
    session, users
) -> None:
    """Public benchmark membership does not make owner-only evidence readable."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    task = tasks[0]
    task.visibility = TaskVisibility.BENCHMARK
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    group = await _custom_group(
        session, benchmark, tasks, attempts=2, submitted_by=USER
    )
    job, trials, _voids, _slots = await _shared_job(
        session, group, task, rewards=(0.99, 0.1), voids=0
    )
    hidden, visible = trials
    hidden.owner_only = True
    for trial, tokens in ((hidden, 90), (visible, 5)):
        trial.harbor_payload = {
            **trial.harbor_payload,
            "_ge_retained_metrics": {
                "total_trajectories": 1,
                "observed_trajectories": 1,
                "known_prompt_tokens": tokens,
                "prompt_tokens_covered_trajectories": 1,
            },
        }
    await session.flush()
    await project_family(session, task.org, task.name)

    owner_live_run, owner_stored_run = await _both_reads(
        session, VIEWERS["benchmark owner"], job.job_id
    )
    assert owner_stored_run == owner_live_run
    assert owner_live_run["best_reward"] == 0.99
    owner_principal = VIEWERS["benchmark owner"]
    assert owner_principal is not None
    owner_live_group = await read_run_group(session, group.group_id, owner_principal)
    assert owner_live_group.children[0].outcomes.scored == 2
    assert owner_live_group.retained_metrics.known_prompt_tokens == 95
    await summaries.store_run_group(session, group, owner_live_group)
    shared_row = await _row(session, group.group_id)
    assert shared_row.summary["attempts"]["complete_count"] is None
    assert shared_row.summary["attempts"]["scored_count"] is None
    assert shared_row.summary["trial_data_visible"] is False
    assert shared_row.detail["children"][0]["outcomes"] is None
    assert shared_row.detail["children"][0]["void_trials"] == []
    owner_stored_group = await summaries.read_stored_run_group(
        session, group.group_id, owner_principal
    )
    assert owner_stored_group.children[0].outcomes.scored == 2
    assert owner_stored_group.retained_metrics.known_prompt_tokens == 95
    for name in ("benchmark grantee", "grant-less account"):
        live_run, stored_run = await _both_reads(session, VIEWERS[name], job.job_id)
        assert stored_run == live_run, name
        assert live_run["best_reward"] == 0.1, name
        principal = VIEWERS[name]
        assert principal is not None
        live_group = await read_run_group(session, group.group_id, principal)
        stored_group = await summaries.read_stored_run_group(
            session, group.group_id, principal
        )
        for read in (live_group, stored_group):
            assert read.attempts.complete_count is None, name
            assert read.attempts.scored_count is None, name
            assert read.attempts.total_count == 2, name
            assert read.children[0].outcomes is None, name
            assert read.children[0].void_trials == [], name
            assert read.leaderboard_unrecorded == [], name
            assert read.retained_metrics is None, name
            assert read.cost_usd is None, name
            assert read.harbor_aggregates == [], name


async def test_group_list_visibility_uses_one_query_regardless_of_share_count(
    session, users
) -> None:
    """The shared-row audience check uses one synthetic reader, not each sharee."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    _job, trials, _voids, _slots = await _shared_job(
        session, group, tasks[0], rewards=(0.99,), voids=0
    )
    await drain_group_asks(session)

    sharee_ids = [f"summary-sharee-{uuid4().hex}" for _ in range(4)]
    session.add_all(
        User(user_id=user_id, role=Role.CONTRIBUTOR) for user_id in sharee_ids
    )
    await session.flush()
    session.add_all(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=user_id,
            granted_by=OWNER,
            can_edit=False,
        )
        for user_id in sharee_ids[:1]
    )
    await session.flush()
    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many):
        """Count audience reads without including fixture writes."""
        if statement.lstrip().startswith(("SELECT", "WITH")):
            statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        one_share = await trial_data_visible_to_group_list(session, group)
        one_share_queries = len(statements)
        statements.clear()
        session.add_all(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=user_id,
                granted_by=OWNER,
                can_edit=False,
            )
            for user_id in sharee_ids[1:]
        )
        await session.flush()
        many_shares = await trial_data_visible_to_group_list(session, group)
        many_share_queries = len(statements)
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)

    assert one_share is True
    assert many_shares is True
    assert one_share_queries == many_share_queries == 1
    assert await _asked(session, group.group_id) == 0


async def test_dataset_group_uses_operator_audience_after_task_goes_private(
    client, session, users
) -> None:
    """Dataset summaries use the identity-free operator audience for private tasks."""
    group_id, _job, task, _trials = await _group_with_voids(
        client, session, key="dataset-private-task-audience"
    )
    await drain_group_asks(session)
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    group = await session.get(RunGroup, group_id)

    audience, benchmark_id = _group_list_audience(group)
    assert audience is not None
    assert (audience.user_id, audience.role) == ("", Role.ADMIN)
    assert benchmark_id is None
    assert await _asked(session, group_id) == 1
    await drain_group_asks(session)

    assert (await _row(session, group_id)).trial_data_visible is True


async def test_refresh_checks_shared_trial_visibility_once(session, users) -> None:
    """A summary refresh reuses its calculator's visibility verdict when storing."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    await _shared_job(session, group, tasks[0], rewards=(0.5,), voids=0)
    await drain_group_asks(session)
    session.add(RunGroupSummaryAsk(group_id=group.group_id))
    await session.flush()

    visibility_statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many):
        """Count SQL statements that check a contributing trial's visibility."""
        if "trials.owner_only" in statement.lower():
            visibility_statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        assert await summaries.refresh_group(session, group.group_id)
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)

    assert len(visibility_statements) == 1


async def test_none_principal_recalculation_uses_the_shared_withheld_view(
    client, session, users
) -> None:
    """A background calculation never stores values hidden from the shared audience."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="none-principal-withheld"
    )
    trials[0].owner_only = True
    await session.flush()
    group = await session.get(RunGroup, group_id)

    [read] = await _run_group_reads(session, (group,))

    assert read.trial_data_visible is False
    assert read.attempts.scored_count is None
    assert read.children[0].void_trials == []


async def test_list_cache_miss_keeps_group_owner_values_whole(
    client, session, users
) -> None:
    """A group owner keeps whole values when a missing list row is recalculated."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="list-owner-withheld"
    )
    trials[0].owner_only = True
    group = await session.get(RunGroup, group_id)
    await session.execute(
        sa.delete(RunGroupSummary).where(RunGroupSummary.group_id == group_id)
    )

    response = await client.get(
        f"/run-groups?dataset_id={group.dataset_id}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    [read] = response.json()["items"]
    assert read["trial_data_visible"] is True
    assert read["attempts"]["scored_count"] == 2
    [shared] = await _run_group_reads(session, (group,))
    assert shared.trial_data_visible is False
    await summaries.store_run_group(session, group, shared)
    stored_response = await client.get(
        f"/run-groups?dataset_id={group.dataset_id}", headers=as_user(USER)
    )
    assert stored_response.status_code == 200, stored_response.text
    [stored_read] = stored_response.json()["items"]
    assert stored_read["trial_data_visible"] is True
    assert stored_read["attempts"]["scored_count"] == 2
    direct = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert direct.status_code == 200, direct.text
    assert direct.json()["trial_data_visible"] is True
    assert direct.json()["attempts"]["scored_count"] == 2
    assert (
        read["children"][0]["void_trials"]
        == direct.json()["children"][0]["void_trials"]
    )
    assert (
        stored_read["children"][0]["void_trials"]
        == direct.json()["children"][0]["void_trials"]
    )


async def test_list_never_widens_the_shared_row_for_a_trial_owner(
    client, session, users
) -> None:
    """A personal trial grant does not widen the public benchmark's shared list row."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    tasks[0].visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    _job, trials, _voids, _slots = await _shared_job(
        session, group, tasks[0], rewards=(0.75,), voids=0
    )
    trials[0].owner_only = True
    trials[0].submitted_by = STRANGER
    await session.flush()
    [personal] = await _run_group_reads(
        session,
        (group,),
        principal=Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
    )
    [shared] = await _run_group_reads(session, (group,))
    await summaries.store_run_group(session, group, shared)

    response = await client.get(
        f"/run-groups?custom_benchmark_id={benchmark.benchmark_id}",
        headers=as_user(STRANGER),
    )

    assert personal.trial_data_visible is True
    assert response.status_code == 200, response.text
    [listed] = response.json()["items"]
    assert listed["trial_data_visible"] is False
    assert listed["attempts"]["scored_count"] is None


async def test_withheld_list_api_strips_error_and_trial_identifiers(
    client, session, users
) -> None:
    """The list API withholds root and child error text and every trial id."""
    group_id, job, _task, trials = await _group_with_voids(
        client, session, key="withheld-list-error-fields"
    )
    job.status = RunStatus.FAILED
    job.terminal_status = RunStatus.FAILED
    job.last_error = "private root failure"
    trials[0].owner_only = True
    group = await session.get(RunGroup, group_id)
    await session.execute(
        sa.delete(RunGroupSummary).where(RunGroupSummary.group_id == group_id)
    )

    response = await client.get(
        f"/run-groups?dataset_id={group.dataset_id}", headers=as_user(ADMIN)
    )

    assert response.status_code == 200, response.text
    [read] = response.json()["items"]
    assert read["trial_data_visible"] is False
    assert read["root_error"] is None
    assert read["root_error_trial_id"] is None
    assert read["children"][0]["error"] is None
    assert read["children"][0]["void_trials"] == []
    assert "private root failure" not in response.text
    assert all(str(trial.trial_id) not in response.text for trial in trials)


async def test_removing_a_benchmark_member_recalculates_the_group_marker(
    session, users
) -> None:
    """A public member removal asks a group whose external regrade used that task."""
    group, _parent, _fork, member = await _group_with_external_private_regrade(
        session, seed="membership-marker-invalidation"
    )
    await session.flush()
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is True

    await session.delete(member)
    await session.flush()
    assert await _asked(session, group.group_id) == 1
    await drain_group_asks(session)

    assert (await _row(session, group.group_id)).trial_data_visible is False


async def test_benchmark_publication_recalculates_groups_with_external_regrades(
    session, users
) -> None:
    """Changing a benchmark asks groups whose regrade reads one of its members."""
    group, _parent, _fork, access_member = await _group_with_external_private_regrade(
        session, seed="publication-marker-invalidation"
    )
    access_benchmark = await session.get(CustomBenchmark, access_member.benchmark_id)
    await session.flush()
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is True

    access_benchmark.visibility = "private"
    access_benchmark.published_at = None
    await session.flush()
    assert await _asked(session, group.group_id) == 1
    await drain_group_asks(session)

    assert (await _row(session, group.group_id)).trial_data_visible is False


async def test_task_run_return_changes_recalculate_the_group_marker(
    session, users
) -> None:
    """Returning and unreturning an external regrade's fork asks its group row."""
    group, parent, fork, member = await _group_with_external_private_regrade(
        session, seed="task-return-marker-invalidation"
    )
    await session.delete(member)
    await session.flush()
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is False

    returned = TaskRunReturn(
        fork_task_id=fork.task_id,
        fork_digest=fork.digest,
        parent_task_id=parent.task_id,
        parent_org=parent.org,
        parent_name=parent.name,
        parent_version=parent.version,
    )
    session.add(returned)
    await session.flush()
    assert await _asked(session, group.group_id) == 1
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is True

    await session.delete(returned)
    await session.flush()
    assert await _asked(session, group.group_id) == 1
    await drain_group_asks(session)

    assert (await _row(session, group.group_id)).trial_data_visible is False


async def test_parent_visibility_change_recalculates_returned_regrade_marker(
    session, users
) -> None:
    """A returned replacement's parent visibility change asks its stored group."""
    group, parent, fork, member = await _group_with_external_private_regrade(
        session, seed="returned-regrade-parent-visibility"
    )
    await session.delete(member)
    parent.visibility = TaskVisibility.PRIVATE
    await session.flush()
    returned = await session.get(TaskRunReturn, fork.task_id)
    if returned is None:
        returned = TaskRunReturn(
            fork_task_id=fork.task_id,
            fork_digest=fork.digest,
            parent_task_id=parent.task_id,
            parent_org=parent.org,
            parent_name=parent.name,
            parent_version=parent.version,
        )
        session.add(returned)
    await session.flush()
    task_groups = _migration(ASK_COLUMN_CHANGES[-1])._TASK_GROUPS
    affected = await session.scalars(
        sa.text(
            f"SELECT group_id FROM ({task_groups.replace('task_key', ':task_key')}) "
            "AS affected(group_id)"
        ).bindparams(task_key=parent.task_id)
    )
    assert group.group_id in set(affected)
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is False

    # Keep the return row fixed: only the parent task's reader set changes.
    parent.visibility = TaskVisibility.BENCHMARK
    await session.flush()
    assert await _asked(session, group.group_id) == 1
    await drain_group_asks(session)

    assert (await _row(session, group.group_id)).trial_data_visible is True


async def test_group_page_batches_trial_visibility_queries(session, users) -> None:
    """A multi-group page checks one reader's trial access in one SQL query."""
    benchmark, tasks = await _custom_benchmark(session, count=2)
    groups = [
        await _custom_group(session, benchmark, [task], submitted_by=USER)
        for task in tasks
    ]
    for group, task in zip(groups, tasks, strict=True):
        await _shared_job(session, group, task, rewards=(0.5,), voids=0)
    await drain_group_asks(session)

    visibility_statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many):
        """Count the SQL predicates that inspect trial privacy for the page."""
        if "trials.owner_only" in statement.lower():
            visibility_statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        reads = await _run_group_reads(
            session,
            tuple(groups),
            principal=Principal(user_id=ADMIN, role=Role.ADMIN),
        )
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)

    assert len(reads) == 2
    assert all(read.trial_data_visible for read in reads)
    assert len(visibility_statements) == 1


async def test_stored_group_visibility_is_correlated_to_its_group(
    session, users
) -> None:
    """A hidden group stays withheld without changing another group's visibility."""
    benchmark, tasks = await _custom_benchmark(session, count=2)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    for task in tasks:
        task.visibility = TaskVisibility.BENCHMARK

    readable_group = await _custom_group(
        session, benchmark, tasks[:1], submitted_by=USER
    )
    await _shared_job(session, readable_group, tasks[0], rewards=(0.5,), voids=0)
    hidden_group = await _custom_group(session, benchmark, tasks[1:], submitted_by=USER)
    _job, hidden_trials, _voids, _slots = await _shared_job(
        session, hidden_group, tasks[1], rewards=(0.5,), voids=0
    )
    hidden_trials[0].owner_only = True
    hidden_trials[0].submitted_by = OWNER
    await session.flush()

    admin = Principal(user_id=ADMIN, role=Role.ADMIN)
    hidden_trial_is_unreadable = await session.scalar(
        sa.select(
            sa.exists().where(
                Trial.trial_id == hidden_trials[0].trial_id,
                ~trial_visible_to(admin),
            )
        )
    )
    assert hidden_trial_is_unreadable
    hidden_trial_is_group_contributor = await session.scalar(
        sa.select(
            sa.exists().where(
                RunGroupAttemptExecution.group_id == hidden_group.group_id,
                RunGroupAttemptExecution.job_id == hidden_trials[0].job_id,
            )
        )
    )
    assert hidden_trial_is_group_contributor
    source_trial_ids = await session.scalars(
        sa.select(Trial.trial_id)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.job_id == Trial.job_id,
        )
        .where(RunGroupAttemptExecution.group_id == hidden_group.group_id)
    )
    assert hidden_trials[0].trial_id in set(source_trial_ids)
    readable_rows = await session.execute(
        summaries._joined(group_trial_data_readable_to(admin)).where(
            RunGroup.group_id == readable_group.group_id
        )
    )
    hidden_rows = await session.execute(
        summaries._joined(group_trial_data_readable_to(admin)).where(
            RunGroup.group_id == hidden_group.group_id
        )
    )

    readable_row = readable_rows.one()
    hidden_row = hidden_rows.one()
    assert readable_row[3] is True
    assert hidden_row[3] is False


async def test_a_hidden_regrade_replacement_withholds_the_shared_group_row(
    session, users
) -> None:
    """A private regrade hides its row from a sharee,
    not an operator who can read it."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    task = tasks[0]
    task.visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(
        session, benchmark, tasks, attempts=1, submitted_by=USER
    )
    _job, trials, _voids, _slots = await _shared_job(
        session, group, task, rewards=(0.7,), voids=0
    )
    source = trials[0]
    owner = VIEWERS["benchmark owner"]
    reader = VIEWERS["benchmark grantee"]
    admin = VIEWERS["operator"]
    assert owner is not None and reader is not None and admin is not None

    private_task = Task(
        org=task.org,
        name=f"private-regrade-{uuid4().hex}",
        version=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title="Private regrade task",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(private_task)
    await session.flush()

    await summaries.store_run_group(
        session, group, await read_run_group(session, group.group_id, owner)
    )
    assert (await _row(session, group.group_id)).summary["attempts"][
        "scored_count"
    ] == 1

    replacement = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=private_task.task_id,
        status=RunStatus.SUCCEEDED,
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
    hidden = _api_trial(replacement.job_id, private_task, 8, void=False)
    hidden.submitted_by = OWNER
    session.add(hidden)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=hidden.trial_id,
            dimension="reward",
            value=0.8,
            status=RewardStatus.SCORED,
        )
    )
    await session.flush()

    await summaries.store_run_group(
        session, group, await read_run_group(session, group.group_id, owner)
    )
    shared_row = await _row(session, group.group_id)
    assert shared_row.summary["attempts"]["scored_count"] is None
    assert shared_row.summary["trial_data_visible"] is False
    assert shared_row.detail["children"][0]["outcomes"] is None
    live = await read_run_group(session, group.group_id, reader)
    assert live.attempts.scored_count is None
    admin_read = await summaries.read_stored_run_group(session, group.group_id, admin)
    assert admin_read.trial_data_visible is True
    assert admin_read.attempts.scored_count == 1
    assert admin_read.children[0].outcomes.scored == 1


async def test_a_task_visibility_change_asks_for_run_group_summary(
    session, users
) -> None:
    """Publishing a regrade's successor task reveals it to a public audience."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    task = tasks[0]
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    task.visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    _job, trials, _voids, _slots = await _shared_job(
        session, group, task, rewards=(0.99,), voids=0
    )
    private_task = Task(
        org=task.org,
        name=f"private-regrade-{uuid4().hex}",
        version=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title="Private regrade task",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(private_task)
    await session.flush()
    replacement = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=private_task.task_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
        estimated_usd=None,
        retry_of_trial_id=trials[0].trial_id,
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
    regrade_trial = _api_trial(replacement.job_id, private_task, 8, void=False)
    regrade_trial.submitted_by = OWNER
    session.add(regrade_trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=regrade_trial.trial_id,
            dimension="reward",
            value=0.8,
            status=RewardStatus.SCORED,
        )
    )
    await session.flush()

    await summaries.store_run_group(
        session,
        group,
        await read_run_group(
            session, group.group_id, Principal(user_id=ADMIN, role=Role.ADMIN)
        ),
    )
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is False

    private_task.state = ReviewState.ACCEPTED
    private_task.visibility = TaskVisibility.LISTED
    await session.flush()
    assert await _asked(session, group.group_id) == 1

    await drain_group_asks(session)

    row = await _row(session, group.group_id)
    assert row.trial_data_visible is True
    assert row.summary["attempts"]["scored_count"] is not None


async def test_a_generated_origin_change_asks_for_run_group_summary(
    session, users
) -> None:
    """Approving a generated task asks its groups to recompute."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    task = tasks[0]
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    await _shared_job(session, group, task, rewards=(0.99,), voids=0)
    await drain_group_asks(session)
    assert await _asked(session, group.group_id) == 0

    visibility, state = task.visibility, task.state
    task.generated_origin = GENERATED_ORIGIN_APPROVED
    await session.flush()

    assert (task.visibility, task.state) == (visibility, state)
    assert await _asked(session, group.group_id) == 1
