"""A group Regrade on a newer task version, and the slot a regrade holds."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    USER,
    _comparison,
    _versioned_codex_launch,
    schedule_automatic_run_group_retries,
)
from test_run_groups_api_regrade import (  # noqa: F401  (stored_bundle is a fixture)
    _fail,
    _group,
    _keep_trial,
    _next_version,
    _regrade,
    _state,
    _two_regraded_slots,
    stored_bundle,
)

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    Task,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.run_group_retries import automatic_retry_due
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus


@pytest.mark.parametrize(
    "own", ["taskless", "newer", "taskless root", "view only", "library"]
)
async def test_regrade_grades_the_newest_version_its_root_may_run_as_the_press_does(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
    own,
) -> None:
    """The group press grades the newest version of its root's task in the group's
    benchmark the owner may run, and a Library dataset's run its own version."""
    key = f"regrade-other-{own.replace(' ', '-')}"
    group_id, tasks, _, roots, regrades = await _two_regraded_slots(
        client,
        session,
        tmp_path,
        stored_bundle,
        bundle_storage,
        key,
        benchmark=own != "library",
    )
    kept = []
    for job, task in zip(regrades, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        kept.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    first = tasks[0]
    newer = await _next_version(session, first, key)
    await session.flush()
    withheld: dict[str, int] = {}
    graded = newer.task_id
    if own == "library":
        # A Library dataset's task list never moves, so the owner's newer version
        # does not grade its run, as Use latest version never reruns it.
        graded = first.task_id
    elif own == "taskless":
        kept[0].task_id = None
    elif own == "newer":
        kept[0].task_id = newer.task_id
    elif own == "view only":
        # Another contributor's private version, shared with the owner without Edit.
        newer.contributor_id = "dev-reviewer"
        newer.visibility = TaskVisibility.PRIVATE
        benchmark = CustomBenchmark(
            owner_id="dev-reviewer",
            name="View only",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        session.add(benchmark)
        await session.flush()
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=newer.task_id,
                task_digest=newer.digest,
            )
        )
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=USER,
                granted_by="dev-reviewer",
                can_edit=False,
            )
        )
        kept[0].task_id = newer.task_id
        graded = first.task_id  # a View grant reads the version but never runs it
    else:
        roots[0].task_id = None
        withheld = {"no task None": 1}
    await session.flush()

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, f"{key}-again")

    assert state["regrade_skipped_details"] == withheld
    assert state["regradable_count"] == 2 - len(withheld)
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 2 - len(withheld), response.text
    assert response.json()["skipped_details"] == withheld
    queued = [
        await session.get(JobSubmission, UUID(job_id))
        for job_id in response.json()["replacement_job_ids"]
    ]
    if not withheld:
        by_root = {job.retry_of_trial_id: job.task_id for job in queued}
        assert by_root[roots[0].trial_id] == graded


@pytest.mark.parametrize(
    "case, on_newest",
    [
        ("moves to the newest", True),
        ("newest, no trial", True),
        ("older one withheld", True),
        ("library", False),
        ("older, no trial", False),
        ("owner may not run", False),
        ("left the benchmark", False),
        ("rolled back", False),
    ],
)
async def test_retry_state_says_newest_only_when_every_counted_slot_gets_it(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
    monkeypatch,
    case,
    on_newest,
) -> None:
    """`regrade_on_newest`, the row's "on the newest version": false when a counted
    slot grades any version but its benchmark's newest, or its task left it."""
    key = f"regrade-says-{case.replace(',', '').replace(' ', '-')}"
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=2,
        key=key,
        archive=stored_bundle,
        benchmark=case != "library",
    )
    first = tasks[0]
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        if task is first and case.endswith("no trial"):
            _on_batch(job, monkeypatch)  # kept its output and left no trial
            continue
        recorded = not (task is first and case == "older one withheld")
        await _keep_trial(
            session, job, task, tmp_path, bundle_storage, agent_result=recorded
        )
    if case in ("moves to the newest", "older, no trial"):
        await _next_version(session, first, key)
    elif case in ("owner may not run", "older one withheld"):
        newer = await _next_version(session, first, key)
        newer.contributor_id = "dev-reviewer"
        newer.visibility = TaskVisibility.PRIVATE
    elif case == "left the benchmark":
        await session.execute(
            sa.delete(CustomBenchmarkTask).where(
                CustomBenchmarkTask.task_id == first.task_id
            )
        )
    elif case == "rolled back":
        # Made current on an earlier import: the run's version is above the member's.
        member = await _next_version(session, first, key)
        first.version = member.version + 1
    await session.flush()

    state = await _state(client, group_id)

    assert state["regradable_count"] == (1 if case == "older one withheld" else 2)
    assert state["regrade_on_newest"] is on_newest


async def test_regrade_grades_a_fixed_version_on_its_slot_without_a_new_run(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
) -> None:
    """A task its benchmark fixed in a newer version: Regrade grades its kept agent
    output on that version on its slot, starts no run, replays, and Cancel stops it."""
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=2,
        key="regrade-fixed",
        archive=stored_bundle,
        benchmark=True,
    )
    trials = []
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        trials.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    fixed = await _next_version(session, tasks[0], "regrade-fixed")
    await session.flush()
    count = sa.select(sa.func.count()).select_from(JobSubmission)
    groups = sa.select(sa.func.count()).select_from(RunGroup)
    jobs_before, groups_before = (
        await session.scalar(count),
        await session.scalar(groups),
    )

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, "regrade-fixed-1")
    replay = await _regrade(client, group_id, "regrade-fixed-1")

    assert (state["regradable_count"], state["regrade_skipped_details"]) == (2, {})
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 2, response.text
    queued = {
        job.retry_of_trial_id: job
        for job in [
            await session.get(JobSubmission, UUID(job_id))
            for job_id in response.json()["replacement_job_ids"]
        ]
    }
    on_fix, on_slot = queued[trials[0].trial_id], queued[trials[1].trial_id]
    assert (on_fix.task_id, on_slot.task_id) == (fixed.task_id, tasks[1].task_id)
    for job in (on_fix, on_slot):
        assert job.harbor_job_config["source_jobs"] == [
            {"action": "regrade", "type": "local", "path": None}
        ]
    # The fix's regrade is its slot's current run; the slot keeps its own version.
    rows = await session.execute(
        sa.select(
            RunGroupAttemptCurrentExecution.job_id,
            RunGroupAttemptExecution.task_id,
        ).join(
            RunGroupAttemptExecution,
            sa.and_(
                RunGroupAttemptExecution.slot_id
                == RunGroupAttemptCurrentExecution.slot_id,
                RunGroupAttemptExecution.attempt_number
                == RunGroupAttemptCurrentExecution.attempt_number,
            ),
        )
    )
    current = {job_id: task_id for job_id, task_id in rows}
    assert current == {
        on_fix.job_id: tasks[0].task_id,
        on_slot.job_id: tasks[1].task_id,
    }
    # An exact-run link opens a job under the task it ran, never the slot's version.
    read = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    lineage = await client.get(f"/run-groups/{group_id}/lineage", headers=as_user(USER))
    assert read.status_code == lineage.status_code == 200, (read.text, lineage.text)
    links = {
        (child["current_job_id"], child["current_job_task_id"])
        for child in read.json()["children"]
    }
    ran = {(item["job_id"], item["job_task_id"]) for item in lineage.json()["items"]}
    for job in (on_fix, on_slot):
        assert (str(job.job_id), str(job.task_id)) in links & ran
    assert replay.status_code == 202, replay.text
    assert replay.json()["replayed"] is True
    assert sorted(replay.json()["replacement_job_ids"]) == sorted(
        response.json()["replacement_job_ids"]
    )
    assert await session.scalar(count) == jobs_before + 2
    assert await session.scalar(groups) == groups_before
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code in (200, 202), cancelled.text
    await session.refresh(on_fix)
    assert on_fix.cancel_requested_at is not None


def _on_batch(job: JobSubmission, monkeypatch) -> None:
    """Move *job* to the gcpbatch lane as its terminal ingest leaves it, and admit
    any version there on the source's machine."""
    job.environment = "gcpbatch"
    job.output_dir = None
    job.retained_output_ref = f"cas:sha256:{'a' * 64}:{job.job_id}"
    job.sandbox_project_id = "ge-sandbox"
    job.sandbox_region = "us-central1"
    job.sandbox_machine_type = "e2-standard-4"
    job.sandbox_disk_gib = 50

    async def resolve(selection, *, task, **_kwargs):
        """The gcpbatch admission of *task* on the machine the selection names."""
        return "gcpbatch", {
            "project_id": selection.project_id,
            "region": selection.region,
            "machine_type": selection.machine_type,
            "disk_gb": selection.disk_gb,
        }

    monkeypatch.setattr("ge_api.services.sandbox.resolve_sandbox", resolve)


@pytest.mark.parametrize("lane", ["docker", "gcpbatch"])
async def test_an_automatic_retry_of_a_fixed_version_regrade_grades_that_version(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
    monkeypatch,
    lane,
) -> None:
    """A slot's regrade on a fixed version that fails at grading retries that regrade,
    on that version, trial and lane, never the slot's old version or its agent run."""
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=1,
        key=f"regrade-retry-fix-{lane}",
        archive=stored_bundle,
        retries=2,
        benchmark=True,
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    if lane == "gcpbatch":
        _on_batch(jobs[0], monkeypatch)
    fixed = await _next_version(session, tasks[0], f"regrade-retry-fix-{lane}")
    await session.flush()
    pressed = await _regrade(client, group_id, f"regrade-retry-fix-{lane}-1")
    assert pressed.status_code == 202, pressed.text
    regrade = await session.get(
        JobSubmission, UUID(pressed.json()["replacement_job_ids"][0])
    )
    assert regrade is not None and regrade.task_id == fixed.task_id
    assert regrade.environment == lane
    _fail(regrade, stage="grader", reason="grader_capacity_unavailable")
    regrade.failure_retryable = True  # a registry reason the scheduler retries

    await schedule_automatic_run_group_retries(
        session,
        now=datetime.now(UTC),
        limit=10,
        source_job_ids=[regrade.job_id],
        storage=bundle_storage,
    )

    retry = await session.scalar(
        sa.select(JobSubmission)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.job_id == JobSubmission.job_id,
        )
        .where(RunGroupAttemptExecution.predecessor_job_id == regrade.job_id)
    )
    assert retry is not None
    assert (retry.task_id, retry.retry_of_trial_id) == (fixed.task_id, trial.trial_id)
    assert (retry.environment, retry.grading_purpose) == (
        regrade.environment,
        regrade.grading_purpose,
    )
    assert retry.source_evidence_digest == regrade.source_evidence_digest
    assert retry.source_agent_job_id == jobs[0].job_id
    assert retry.retained_output_ref == regrade.retained_output_ref
    assert (retry.sandbox_machine_type, retry.sandbox_disk_gib) == (
        regrade.sandbox_machine_type,
        regrade.sandbox_disk_gib,
    )
    for key in ("tasks", "source_jobs", "agents", "n_attempts"):
        assert retry.harbor_job_config.get(key) == regrade.harbor_job_config.get(key)


async def test_a_slot_whose_trial_a_regrade_graded_is_no_longer_failed(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
) -> None:
    """While a regrade off the slot grades its trial, and once it scores, Retry failed,
    its estimate and Regrade leave that slot alone and act on the other failure."""
    from ge_api.db.tables import TrialReward

    group_id, tasks, jobs = await _group(
        client, session, count=2, key="regrade-held", archive=stored_bundle
    )
    trials = []
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        job.estimated_usd = 0.5  # priced, so a held slot's share leaves the estimate
        trials.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    trial = trials[0]
    await session.flush()
    before = await _state(client, group_id)
    standalone = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert standalone.status_code == 202, standalone.text
    queued = await session.get(JobSubmission, UUID(standalone.json()["job_id"]))

    running = await _state(client, group_id)
    queued.status = queued.terminal_status = RunStatus.SUCCEEDED
    queued.finished_at = datetime.now(UTC)
    session.add(Job(job_id=queued.job_id, harbor_payload={}, n_total_trials=1))
    graded = Trial(
        trial_id=uuid4(),
        job_id=queued.job_id,
        trial_name=trial.trial_name,
        task_id=queued.task_id,
        task_name=trial.task_name,
        task_digest=trial.task_digest,
        agent_name="nop",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"agent_result": {"completed": True}},
    )
    session.add(graded)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=graded.trial_id, dimension="reward", value=1.0, status="scored"
        )
    )
    await session.flush()
    settled = await _state(client, group_id)
    pressed = await _regrade(client, group_id, "regrade-held-1")

    assert (before["retryable_count"], before["regradable_count"]) == (2, 2)
    counts = ("retryable_count", "regradable_count", "unavailable_count")
    for state in (running, settled):
        assert [state[name] for name in counts] == [1, 1, 0]
        assert state["regrade_skipped_details"] == {}
    held = Decimal(running["retryable_estimated_usd"])
    assert held == Decimal(settled["retryable_estimated_usd"])
    assert held < Decimal(before["retryable_estimated_usd"])
    assert pressed.status_code == 202, pressed.text
    assert pressed.json()["created_count"] == 1, pressed.text
    regrade = await session.get(
        JobSubmission, UUID(pressed.json()["replacement_job_ids"][0])
    )
    assert regrade.retry_of_trial_id == trials[1].trial_id


async def test_a_trial_regrade_of_a_two_slot_run_holds_neither_slot(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
) -> None:
    """A trial names no slot, so regrading a trial of a run that covered two slots
    leaves both of them for Retry failed."""
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=1,
        n_attempts=2,
        key="regrade-two-slot-run",
        archive=stored_bundle,
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    before = await _state(client, group_id)
    standalone = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert standalone.status_code == 202, standalone.text

    after = await _state(client, group_id)

    for state in (before, after):
        assert state["retryable_count"] == 2
    assert after["retryable_estimated_usd"] == before["retryable_estimated_usd"]


async def test_retry_cancelled_group_leaves_a_slot_a_regrade_holds(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
) -> None:
    """A trial-page regrade outlives the group's cancel, so Retry cancelled group and
    the lineage's retry reasons take only the other failure, never the held slot."""
    group_id, tasks, jobs = await _group(
        client, session, count=2, key="regrade-held-cancel", archive=stored_bundle
    )
    trials = []
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        trials.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    await session.flush()
    standalone = await client.post(
        f"/trials/{trials[0].trial_id}/retry-grading", headers=as_user(USER)
    )
    assert standalone.status_code == 202, standalone.text
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text
    lineage = await client.get(f"/run-groups/{group_id}/lineage", headers=as_user(USER))
    assert lineage.status_code == 200, lineage.text
    items = lineage.json()["items"]
    assert {i["job_id"]: i["operator_retry_reason"] for i in items} == {
        str(jobs[0].job_id): None,
        str(jobs[1].job_id): "platform_failure",
    }

    reopened = await client.post(
        f"/run-groups/{group_id}/retry",
        json={"idempotency_key": "regrade-held-cancel-retry", "max_replacements": 2},
        headers=as_user(USER),
    )

    assert reopened.status_code == 202, reopened.text
    replaced = set(
        await session.scalars(
            sa.select(RunGroupAttemptExecution.predecessor_job_id).where(
                RunGroupAttemptExecution.group_id == group_id,
                RunGroupAttemptExecution.predecessor_job_id.is_not(None),
            )
        )
    )
    assert replaced == {jobs[1].job_id}, reopened.text


async def test_automatic_retry_leaves_a_slot_a_regrade_holds(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
) -> None:
    """A grader failure the scheduler would retry is neither due nor pending once the
    trial page's regrade grades its trial, so no agent reruns beside that regrade."""
    from ge_api.services.run_group_retries import automatic_retry_due

    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-due", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_capacity_unavailable")
    jobs[0].failure_retryable = True  # a registry reason the scheduler retries
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    due = sa.select(JobSubmission.job_id).where(automatic_retry_due())
    due_before = set(await session.scalars(due))
    before = await _state(client, group_id)
    standalone = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert standalone.status_code == 202, standalone.text

    due_after = set(await session.scalars(due))
    after = await _state(client, group_id)

    assert jobs[0].job_id in due_before
    assert jobs[0].job_id not in due_after
    assert (before["pending_count"], after["pending_count"]) == (1, 0)


async def test_a_regrade_queued_after_the_due_read_still_holds_its_slot(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
    monkeypatch,
) -> None:
    """A trial-page regrade that lands after the scheduler read a failed slot regrade
    as due, but before its locks, keeps the scheduler from grading that trial again."""
    from ge_api.services import run_group_retries

    group_id, tasks, jobs = await _group(
        client,
        session,
        count=1,
        key="regrade-race",
        archive=stored_bundle,
        retries=2,  # the scheduler may retry the slot's failed regrade
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    pressed = await _regrade(client, group_id, "regrade-race-1")
    assert pressed.status_code == 202, pressed.text
    on_slot = await session.get_one(
        JobSubmission, UUID(pressed.json()["replacement_job_ids"][0])
    )
    _fail(on_slot, stage="grader", reason="grader_capacity_unavailable")
    on_slot.failure_retryable = True  # a registry reason the scheduler retries
    await session.flush()
    queued = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert queued.status_code == 202, queued.text
    regrade = await session.get_one(JobSubmission, UUID(queued.json()["job_id"]))
    regrade.status = RunStatus.FAILED  # out of the way while the scheduler reads
    await session.flush()
    original = run_group_retries._prefetch_source_provenance

    async def queue_the_regrade(db, job_ids, storage, *, reason_codes=None):
        """Read as the pass does, then let the regrade land before its locks."""
        snapshots = await original(db, job_ids, storage, reason_codes=reason_codes)
        regrade.status = RunStatus.PENDING
        await db.flush()
        return snapshots

    monkeypatch.setattr(
        run_group_retries, "_prefetch_source_provenance", queue_the_regrade
    )
    await schedule_automatic_run_group_retries(
        session,
        now=datetime.now(UTC),
        limit=10,
        source_job_ids=[on_slot.job_id],
        storage=bundle_storage,
    )

    retry = await session.scalar(
        sa.select(RunGroupAttemptExecution.job_id).where(
            RunGroupAttemptExecution.predecessor_job_id == on_slot.job_id
        )
    )
    assert regrade.status == RunStatus.PENDING
    assert retry is None, "the scheduler graded a trial a regrade is grading"


async def test_lineage_names_no_retry_reason_for_a_slot_a_regrade_holds(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
) -> None:
    """A slot whose trial the trial page's regrade grades names no operator retry
    reason in its lineage, since Retry failed no longer reruns it."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-lineage", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_capacity_unavailable")
    jobs[0].failure_retryable = True
    # The scheduler gave up on it, as production records, so Retry failed reruns it.
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.job_id == jobs[0].job_id)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    lineage = f"/run-groups/{group_id}/lineage"
    before = await client.get(lineage, headers=as_user(USER))
    standalone = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert standalone.status_code == 202, standalone.text

    after = await client.get(lineage, headers=as_user(USER))

    assert before.status_code == after.status_code == 200, after.text
    assert [i["operator_retry_reason"] for i in before.json()["items"]] == [
        "capacity_unavailable"
    ]
    assert [i["operator_retry_reason"] for i in after.json()["items"]] == [None]


async def test_lineage_keeps_an_execution_whose_version_was_deleted(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
) -> None:
    """Deleting the newer private version a slot's regrade ran clears that job's task,
    and the lineage keeps the execution with no `job_task_id`."""
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=1,
        key="lineage-deleted",
        archive=stored_bundle,
        benchmark=True,
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    fixed = await _next_version(session, tasks[0], "lineage-fixed")
    fixed.contributor_id = USER
    fixed.visibility = TaskVisibility.PRIVATE
    await session.flush()
    pressed = await _regrade(client, group_id, "lineage-deleted-regrade")
    assert pressed.status_code == 202, pressed.text
    regrade_id = UUID(pressed.json()["replacement_job_ids"][0])
    regrade = await session.get(JobSubmission, regrade_id)
    regrade.status = regrade.terminal_status = RunStatus.FAILED
    regrade.finished_at = datetime.now(UTC)
    source_id, slot_task_id = jobs[0].job_id, tasks[0].task_id
    delete = f"/tasks/{fixed.task_id}/delete"
    await session.commit()
    preview = await client.post(f"{delete}/preview", headers=as_user(USER))
    assert preview.status_code == 200, preview.text
    deleted = await client.post(
        delete,
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(USER),
    )
    assert deleted.status_code == 200, deleted.text
    session.expire_all()

    lineage = await client.get(f"/run-groups/{group_id}/lineage", headers=as_user(USER))

    assert lineage.status_code == 200, lineage.text
    ran = {item["job_id"]: item["job_task_id"] for item in lineage.json()["items"]}
    assert ran == {str(source_id): str(slot_task_id), str(regrade_id): None}


async def test_a_compared_runs_regrade_keeps_its_slot_task(
    client,
    session,
    users,
    fake_catalogs,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
) -> None:
    """A comparison on a custom benchmark whose member gained a newer version grades
    the version the sibling ran, so the compared runs stay on one task list."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=1
    )
    task_id = UUID(request("seed")["selection"]["task_ids"][0])
    task = await session.get(Task, task_id)
    task.archive_digest = stored_bundle
    mine = CustomBenchmark(
        owner_id=USER,
        name="compared-regrade-benchmark",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(mine)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=mine.benchmark_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await session.flush()
    body = _comparison(
        request,
        "compared-regrade",
        {"harness_versions": {"codex": "0.156.1"}},
        {"harness_versions": {"codex": "0.154.0"}},
    )
    del body["dataset_id"]
    body["custom_benchmark_id"] = str(mine.benchmark_id)
    body["selection"] = {"mode": "all"}
    created = await client.post(
        "/run-groups/comparisons", json=body, headers=as_user(USER)
    )
    assert created.status_code == 202, created.text
    sibling = created.json()["groups"][0]
    job = await session.get(JobSubmission, UUID(sibling["children"][0]["job_id"]))
    _fail(job, stage="grader", reason="grader_transport")
    await _keep_trial(session, job, task, tmp_path, bundle_storage)
    newer = await _next_version(session, task, "compared-regrade-fix")
    await session.flush()

    state = await _state(client, sibling["group_id"])
    pressed = await _regrade(client, sibling["group_id"], "compared-regrade-press")

    assert (state["regradable_count"], state["regrade_on_newest"]) == (1, False)
    assert pressed.status_code == 202, pressed.text
    (replacement_id,) = pressed.json()["replacement_job_ids"]
    replacement = await session.get(JobSubmission, UUID(replacement_id))
    assert replacement.task_id == task_id != newer.task_id


async def test_a_failed_task_page_regrade_hands_its_slot_to_the_retry_decision(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
) -> None:
    """A slot a task-page regrade held when its run failed is decided when that regrade
    fails, since the regrade's finish names it, not at the next reconcile."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="held-slot", archive=stored_bundle, retries=2
    )
    _fail(jobs[0], stage="grader", reason="grader_capacity_unavailable")
    jobs[0].failure_retryable = True
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()

    async def due() -> bool | None:
        """Whether the slot's failed run awaits its automatic decision now."""
        return await session.scalar(
            sa.select(
                sa.exists().where(
                    JobSubmission.job_id == jobs[0].job_id, automatic_retry_due()
                )
            )
        )

    assert await due()
    queued = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert queued.status_code == 202, queued.text
    regrade = await session.get_one(JobSubmission, UUID(queued.json()["job_id"]))
    assert not await due(), "the queued regrade does not hold the slot"
    _fail(regrade, stage="grader", reason="grader_capacity_unavailable")
    await session.flush()
    assert await due()

    released = await schedule_automatic_run_group_retries(
        session,
        now=datetime.now(UTC),
        limit=10,
        source_job_ids=[regrade.job_id],
        storage=bundle_storage,
    )

    decision = await session.scalar(
        sa.select(RunGroupAttemptExecution.automatic_retry_decision)
        .where(RunGroupAttemptExecution.job_id == jobs[0].job_id)
        .execution_options(populate_existing=True)
    )
    assert released.evaluated == 1, "the released slot waited for the reconcile"
    assert decision is not None
