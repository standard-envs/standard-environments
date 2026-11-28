"""Optional review preparation follows completed jobs and repairs bounded cohorts."""

import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
    Task,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.human_reviews import HumanReviewCollection
from ge_api.services.human_review_artifacts import POLICY_VERSION as POLICY
from ge_api.services.human_review_bindings import review_binding
from ge_api.services.run_group_retries import AutomaticRetryBatchResult
from ge_core.ports.runner import RunStatus
from ge_worker import human_reviews
from ge_worker.schedules import housekeeping
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

OWNER = "dev-contributor"
DIGEST = "sha256:" + "a" * 64
METADATA = {
    "metadata": {
        "human_review": {
            "version": 1,
            "method": "n_way_preference",
            "group_by": "task_version",
            "candidates": "selected_trials",
            "min_candidates": 2,
            "reveal": "after_selection",
            "artifact_root": "/logs/artifacts/revision",
            "original": "before.html",
            "revised": "after.html",
            "changes": "changes.json",
            "provenance": "evidence.json",
            "completion": "done.json",
            "completion_field": "state",
            "completion_values": ["finished"],
        }
    }
}


async def _group(session, *, age=1, deployment="reviews", declared=True, states=()):
    """Write inert group membership without launching a runner or fabricating output."""
    key = uuid4().hex
    task = Task(
        org="review-worker",
        name=key,
        digest="sha256:" + key * 2,
        contributor_id=OWNER,
        title="Synthetic worker selection",
        domain="testing",
    )
    benchmark = CustomBenchmark(
        owner_id=OWNER,
        name=key,
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add_all([task, benchmark])
    await session.flush()
    snapshot = review_binding(METADATA, task.digest).snapshot
    created = datetime.now(UTC) - timedelta(minutes=age)
    group = RunGroup(
        group_id=uuid4(),
        custom_benchmark_id=benchmark.benchmark_id,
        dataset_manifest_digest=DIGEST,
        task_set_digest=DIGEST,
        request_digest=DIGEST,
        idempotency_key=key,
        submitted_by=OWNER,
        n_attempts=1,
        selected_task_count=1,
        target_count=2,
        planned_trial_count=2,
        retry_max_retries=0,
        retry_spend_ceiling_usd=0,
        environment="docker",
        deployment=deployment,
        created_at=created,
    )
    job = JobSubmission(
        job_id=uuid4(),
        task_id=task.task_id,
        kind="harbor_run",
        status=RunStatus.SUCCEEDED,
        deployment=deployment,
        harbor_job_config={},
        # Finished before the test's transaction began, as a finish precedes a sweep.
        finished_at=created + timedelta(seconds=30),
    )
    session.add_all([group, job])
    await session.flush()
    session.add(
        RunGroupTask(
            group_id=group.group_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=DIGEST,
            review_snapshot=snapshot if declared else None,
            # A prepared task was attempted and prepared after its job finished.
            review_last_attempted_at=created + timedelta(minutes=1) if states else None,
            review_prepared_at=created + timedelta(minutes=1) if states else None,
        )
    )
    await session.flush()
    session.add(
        RunGroupJob(group_id=group.group_id, task_id=task.task_id, job_id=job.job_id)
    )
    for policy, state in states:
        session.add(
            _round(
                benchmark,
                task,
                snapshot,
                state,
                policy=policy,
                updated_at=created,
                deployment=deployment,
            )
        )
    await session.commit()
    return group, task, job


def _round(
    benchmark, task, snapshot, state, *, policy=POLICY, updated_at=None, deployment
):
    """A benchmark-scoped round as preparation writes it."""
    return HumanReviewCollection(
        collection_id=uuid4(),
        custom_benchmark_id=benchmark.benchmark_id,
        scope_key=f"benchmark:{benchmark.benchmark_id}:deployment:{deployment}",
        task_org=task.org,
        task_name=task.name,
        task_id=task.task_id,
        round_number=1,
        task_digest=task.digest,
        contract_digest=snapshot["digest"],
        contract_snapshot=snapshot["contract"],
        membership_digest=DIGEST,
        inventory_digest=DIGEST,
        artifacts_pending=state == "waiting_for_artifacts",
        renderer_policy_version=policy,
        state=state,
        intended_count=2,
        coverage=[],
        updated_at=updated_at or datetime.now(UTC),
    )


def _sessions(session):
    """Share the fixture's rollback boundary across production-shaped sessions."""
    return async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )


async def test_preparation_keeps_the_submitters_own_role(session, users, monkeypatch):
    """An operator's launch of someone else's benchmark must still be prepared."""
    group, _, _ = await _group(session)
    group.submitted_by = "dev-admin"
    await session.commit()
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    await human_reviews.prepare_reviews(
        _sessions(session), object(), object(), deployment="reviews"
    )
    assert prepare.await_args.args[1].is_admin


async def test_review_helper_forwards_the_protected_evidence_store(
    session, users, monkeypatch
):
    """Retained CLI originals stay readable now that only the worker prepares."""
    await _group(session)
    evidence = object()
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    await human_reviews.prepare_reviews(
        _sessions(session),
        object(),
        object(),
        original_storage=evidence,
        deployment="reviews",
    )
    assert prepare.await_args.kwargs["original_storage"] is evidence


async def test_review_service_forwards_its_existing_secret_store(monkeypatch):
    """Automatic preparation receives the same store already owned by the worker."""
    secrets = object()
    evidence = object()
    job_id = uuid4()
    worker = SimpleNamespace(
        _sessionmaker=object(),
        _services=SimpleNamespace(storage=object(), secrets=secrets),
        _lane_output_storage=object(),
        evidence_storage=evidence,
        deployment="reviews",
    )
    prepare = AsyncMock(return_value=1)
    monkeypatch.setattr(human_reviews, "prepare_reviews", prepare)
    assert await JobService.prepare_human_reviews(worker, job_id=job_id) == 1
    prepare.assert_awaited_once()
    assert prepare.await_args.kwargs.get("secrets") is secrets
    assert prepare.await_args.kwargs["job_id"] == job_id
    assert prepare.await_args.kwargs["original_storage"] is evidence


async def test_review_helper_forwards_its_secret_store(session, users, monkeypatch):
    """Each selected task receives the supplied store for credential scrub context."""
    group, task, _ = await _group(session)
    secrets = object()
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    assert (
        await human_reviews.prepare_reviews(
            _sessions(session),
            object(),
            object(),
            deployment="reviews",
            secrets=secrets,
        )
        == 1
    )
    prepare.assert_awaited_once()
    assert prepare.await_args.args[2:4] == (group.group_id, task.task_id)
    assert prepare.await_args.kwargs.get("secrets") is secrets


async def test_finish_event_prepares_only_the_finished_jobs_declared_group(
    session, users, monkeypatch
):
    """A finish event cannot prepare unrelated jobs or undeclared task groups."""
    selected = await _group(session)
    await _group(session)
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    count = await human_reviews.prepare_reviews(
        _sessions(session),
        object(),
        object(),
        deployment="reviews",
        job_id=selected[2].job_id,
    )
    assert count == 1
    assert prepare.await_count == 1
    args = prepare.await_args.args
    assert args[1].user_id == OWNER
    assert args[2:4] == (selected[0].group_id, selected[1].task_id)


async def test_retry_event_recovers_only_its_insufficient_task(
    session, users, monkeypatch
):
    """A replacement's finish event revisits its task; the sweep does not."""
    group, task, original = await _group(
        session, states=[(POLICY, "insufficient_eligible_outputs")]
    )
    _, sibling, _ = await _group(session)
    snapshot = review_binding(METADATA, sibling.digest).snapshot
    session.add(
        RunGroupTask(
            group_id=group.group_id,
            ordinal=1,
            task_id=sibling.task_id,
            task_digest=sibling.digest,
            archive_digest=DIGEST,
            review_snapshot=snapshot,
        )
    )
    await session.flush()
    benchmark = await session.get(CustomBenchmark, group.custom_benchmark_id)
    session.add(
        _round(
            benchmark,
            sibling,
            snapshot,
            "insufficient_eligible_outputs",
            deployment="reviews",
        )
    )
    session.add_all(
        [
            RunGroupTarget(group_id=group.group_id, ordinal=0, harness="nop"),
            RunGroupSampleOrdinal(
                group_id=group.group_id, sample_ordinal=0, n_attempts=1
            ),
        ]
    )
    await session.flush()
    slot = RunGroupAttemptSlot(
        slot_id=uuid4(),
        group_id=group.group_id,
        task_id=task.task_id,
        target_ordinal=0,
        sample_ordinal=0,
    )
    replacement = JobSubmission(
        job_id=uuid4(),
        task_id=task.task_id,
        kind="harbor_run",
        status=RunStatus.SUCCEEDED,
        deployment="reviews",
        harbor_job_config={},
    )
    session.add_all([slot, replacement])
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            attempt_number=0,
            group_id=group.group_id,
            task_id=task.task_id,
            job_id=original.job_id,
        )
    )
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            attempt_number=1,
            group_id=group.group_id,
            task_id=task.task_id,
            job_id=replacement.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=original.job_id,
        )
    )
    await session.commit()
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    await human_reviews.prepare_reviews(
        _sessions(session),
        object(),
        object(),
        deployment="reviews",
        job_id=replacement.job_id,
    )
    assert [call.args[2:4] for call in prepare.await_args_list] == [
        (group.group_id, task.task_id)
    ]
    prepare.reset_mock()
    await human_reviews.prepare_reviews(
        _sessions(session), object(), object(), deployment="reviews"
    )
    assert (group.group_id, task.task_id) not in [
        call.args[2:4] for call in prepare.await_args_list
    ]
    assert (group.group_id, sibling.task_id) not in [
        call.args[2:4] for call in prepare.await_args_list
    ]


async def test_repair_rotates_past_a_full_batch_of_revoked_edit_grants(
    session, users, caplog, monkeypatch
):
    """Permanent authorization failures cannot starve a later authorized pair."""
    blocked = [await _group(session, age=100) for _ in range(25)]
    for group, _, _ in blocked:
        benchmark = await session.get(CustomBenchmark, group.custom_benchmark_id)
        benchmark.owner_id = "dev-reviewer"
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=OWNER,
                granted_by="dev-reviewer",
                can_edit=False,
            )
        )
    healthy, task, _ = await _group(session, age=10)
    await session.commit()
    real = human_reviews.prepare_human_review
    calls = []

    async def recording(*args, **kwargs):
        """Record each prepared pair, then prepare it for real."""
        calls.append(args[2:4])
        return await real(*args, **kwargs)

    monkeypatch.setattr(human_reviews, "prepare_human_review", recording)
    sessions = _sessions(session)
    with caplog.at_level(logging.WARNING):
        assert (
            await human_reviews.prepare_reviews(
                sessions, object(), object(), deployment="reviews"
            )
            == 0
        )
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(HumanReviewCollection)
            )
            == 0
        )
        assert caplog.text.count("HumanReviewReadOnly") == 25
        calls.clear()
        assert (
            await human_reviews.prepare_reviews(
                sessions, object(), object(), deployment="reviews"
            )
            == 0
        )
    assert calls == [(healthy.group_id, task.task_id)]
    # Refusals persist nothing, and the healthy group has no slots to record yet.
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(HumanReviewCollection)
        )
        == 0
    )


async def test_a_retry_decision_the_sweep_settles_is_prepared_again(
    session, users, monkeypatch
):
    """A failed run's slot settles when the retry sweep decides against a replacement,
    with no new finish; the repair takes that task again."""
    group, task, original = await _group(
        session, age=10, states=[(POLICY, "insufficient_eligible_outputs")]
    )
    session.add_all(
        [
            RunGroupTarget(group_id=group.group_id, ordinal=0, harness="nop"),
            RunGroupSampleOrdinal(
                group_id=group.group_id, sample_ordinal=0, n_attempts=1
            ),
        ]
    )
    await session.flush()
    slot = RunGroupAttemptSlot(
        slot_id=uuid4(),
        group_id=group.group_id,
        task_id=task.task_id,
        target_ordinal=0,
        sample_ordinal=0,
    )
    session.add(slot)
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            attempt_number=0,
            group_id=group.group_id,
            task_id=task.task_id,
            job_id=original.job_id,
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.commit()
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    await human_reviews.prepare_reviews(
        _sessions(session), object(), object(), deployment="reviews"
    )
    assert [call.args[2:4] for call in prepare.await_args_list] == [
        (group.group_id, task.task_id)
    ]


async def _joining(session, group, task):
    """A second, still-running launch of *task* in *group*'s scope, never prepared."""
    joining = RunGroup(
        group_id=uuid4(),
        custom_benchmark_id=group.custom_benchmark_id,
        dataset_manifest_digest=DIGEST,
        task_set_digest=DIGEST,
        request_digest=DIGEST,
        idempotency_key=uuid4().hex,
        submitted_by=OWNER,
        n_attempts=1,
        selected_task_count=1,
        target_count=1,
        planned_trial_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=0,
        environment="docker",
        deployment="reviews",
    )
    running = JobSubmission(
        job_id=uuid4(),
        task_id=task.task_id,
        kind="harbor_run",
        status=RunStatus.RUNNING,
        deployment="reviews",
        harbor_job_config={},
    )
    session.add_all([joining, running])
    await session.flush()
    session.add(
        RunGroupTask(
            group_id=joining.group_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=DIGEST,
            review_snapshot=review_binding(METADATA, task.digest).snapshot,
        )
    )
    await session.flush()
    session.add(
        RunGroupJob(
            group_id=joining.group_id, task_id=task.task_id, job_id=running.job_id
        )
    )
    await session.commit()
    return joining


async def test_a_launch_joining_a_scope_with_a_round_is_taken_once(
    session, users, monkeypatch
):
    """A new group's running launch has no finish, but moves its scope's round; the
    repair takes it while it runs, and stamping the scope keeps it from coming back."""
    group, task, _ = await _group(session, age=10, states=[(POLICY, "ready")])
    joining = await _joining(session, group, task)
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)

    for _ in range(2):
        await human_reviews.prepare_reviews(
            _sessions(session), object(), object(), deployment="reviews"
        )

    assert [call.args[2:4] for call in prepare.await_args_list] == [
        (joining.group_id, task.task_id)
    ]


async def test_a_launch_the_preparation_did_not_see_stays_due(session, users):
    """A launch that joined while the scope was prepared was not counted, so the scope's
    stamp leaves it due for the sweep instead of marking it prepared."""
    group, task, _ = await _group(session, age=10, states=[(POLICY, "ready")])
    joining = await _joining(session, group, task)
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    key = f"benchmark:{group.custom_benchmark_id}:deployment:reviews"

    await human_reviews._prepare_scope(
        _sessions(session),
        prepare,
        key,
        (task.org, task.name),
        [human_reviews._Candidate(group.group_id, task.task_id, OWNER)],
        datetime.now(UTC),
    )

    stamps = dict(
        (
            await session.execute(
                sa.select(RunGroupTask.group_id, RunGroupTask.review_prepared_at)
                .where(RunGroupTask.task_id == task.task_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    assert stamps[group.group_id] is not None
    assert stamps[joining.group_id] is None


async def test_a_retry_sweep_prepares_the_reviews_of_the_sources_it_settled():
    """A decision the retry sweep makes has no finish event, so the sweep prepares
    each evaluated source's reviews once its decisions commit, as a finish does."""
    source = uuid4()
    calls = []
    session = AsyncMock()
    session.commit.side_effect = lambda: calls.append("commit")

    @asynccontextmanager
    async def sessions():
        """Yield the sweep's one session."""
        yield session

    worker = SimpleNamespace(
        _sessionmaker=sessions,
        _schedule_automatic_retries=AsyncMock(
            return_value=AutomaticRetryBatchResult(1, 0, 1, 0, sources=(source,))
        ),
        prepare_human_reviews=AsyncMock(
            side_effect=lambda *, job_id: calls.append(job_id)
        ),
    )
    worker.automatic_retry_batch = partial(JobService.automatic_retry_batch, worker)
    assert await JobService.sweep_automatic_retries(worker) == 1
    assert calls == ["commit", source]


async def test_finish_survives_review_selection_failure(monkeypatch, caplog):
    """Unavailable optional review queries cannot turn a finished run into failure."""
    job_id = uuid4()
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(
        workflow_run_id="finished-run",
        status=RunStatus.SUCCEEDED,
        retry_of_trial_id=None,
        placement_held_at=None,
    )

    @asynccontextmanager
    async def owned(*_args):
        """Yield an already terminal run to the real finish method."""
        yield session

    worker = SimpleNamespace(
        _owned_session=owned,
        _release_gateway_route=AsyncMock(),
        _ask_for_job_routes=AsyncMock(),
        _end_judge_route=AsyncMock(),
        _revoke_judge_route=AsyncMock(),
        _save_trial_copies=AsyncMock(),
        _sessionmaker=object(),
        _services=SimpleNamespace(storage=object(), secrets=object()),
        _lane_output_storage=object(),
        evidence_storage=None,
        deployment="reviews",
    )
    worker.prepare_human_reviews = partial(JobService.prepare_human_reviews, worker)
    prepare = AsyncMock(side_effect=RuntimeError("database unavailable"))
    monkeypatch.setattr(human_reviews, "prepare_reviews", prepare)
    with caplog.at_level(logging.WARNING):
        await JobService.finish(worker, job_id, "finished-run")
    assert session.commit.await_count == 2
    worker._save_trial_copies.assert_awaited_once_with(job_id)
    prepare.assert_awaited_once()
    assert "RuntimeError" in caplog.text
    assert session.get.return_value.status is RunStatus.SUCCEEDED


def test_one_batched_repair_schedule():
    """The repair timer is one deployment sweep, independent of group cardinality."""
    rows = [
        row
        for row in housekeeping(WorkerSettings(_env_file=None))
        if row.method == "prepare_human_reviews"
    ]
    assert len(rows) == 1
    assert rows[0].schedule_id == "human-review-repair"
    assert rows[0].every == timedelta(minutes=1)


async def test_prepared_task_waits_for_a_finish_event(session, users, monkeypatch):
    """The sweep leaves a prepared task alone; its next finish event hands it over."""
    _, _, job = await _group(session, age=10, states=[(POLICY, "ready")])
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    swept = await human_reviews.prepare_reviews(
        _sessions(session), object(), object(), deployment="reviews"
    )
    assert (swept, prepare.await_count) == (0, 0)
    finished = await human_reviews.prepare_reviews(
        _sessions(session), object(), object(), deployment="reviews", job_id=job.job_id
    )
    assert (finished, prepare.await_count) == (1, 1)


async def test_repair_takes_new_finishes_and_publishing_outputs_oldest_first(
    session, users, monkeypatch
):
    """A task whose runs are still going is not polled; one failure does not stop the
    batch, and an output still publishing is retried on the next pass."""
    collecting = await _group(session, age=50, states=[(POLICY, "collecting_runs")])
    waiting = await _group(session, age=40, states=[(POLICY, "waiting_for_artifacts")])
    later = await _group(session, age=10)
    await _group(session, age=100, declared=False)
    await _group(session, age=100, deployment="another-worker")
    await _group(session, age=100, states=[(POLICY, "ready")])
    prepare = AsyncMock(
        side_effect=[RuntimeError("unavailable CAS"), SimpleNamespace(state="ready")]
    )
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    assert (
        await human_reviews.prepare_reviews(
            _sessions(session), object(), object(), deployment="reviews", limit=2
        )
        == 1
    )
    assert [call.args[2] for call in prepare.await_args_list] == [
        waiting[0].group_id,
        later[0].group_id,
    ]
    prepare.reset_mock(side_effect=True)
    prepare.return_value = SimpleNamespace(state="waiting_for_artifacts")
    await human_reviews.prepare_reviews(
        _sessions(session), object(), object(), deployment="reviews", limit=2
    )
    assert [call.args[2] for call in prepare.await_args_list] == [waiting[0].group_id]
    assert collecting[0].group_id not in [
        call.args[2] for call in prepare.await_args_list
    ]


async def test_a_failed_preparation_is_taken_again(session, users, monkeypatch):
    """A preparation that raises leaves its task to the next sweep, not the next run."""
    group, task, _ = await _group(session, age=10)
    prepare = AsyncMock(
        side_effect=[RuntimeError("worker restarted"), SimpleNamespace(state="ready")]
    )
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    for _ in range(3):
        await human_reviews.prepare_reviews(
            _sessions(session), object(), object(), deployment="reviews"
        )
    assert [call.args[2:4] for call in prepare.await_args_list] == [
        (group.group_id, task.task_id)
    ] * 2


async def test_a_finish_stamped_past_before_it_committed_survives_its_failed_event(
    session, users, monkeypatch
):
    """Another job's preparation can stamp the scope while this job's terminal
    transaction is still open; if this job's own event fails, the sweep takes it."""
    group, task, job = await _group(session, age=10)
    row = await session.get(RunGroupTask, (group.group_id, 0))
    row.review_prepared_at = job.finished_at + timedelta(seconds=1)
    await session.commit()
    prepare = AsyncMock(
        side_effect=[RuntimeError("unavailable CAS"), SimpleNamespace(state="ready")]
    )
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    await human_reviews.prepare_reviews(
        _sessions(session), object(), object(), deployment="reviews", job_id=job.job_id
    )
    await human_reviews.prepare_reviews(
        _sessions(session), object(), object(), deployment="reviews"
    )
    assert [call.args[2:4] for call in prepare.await_args_list] == [
        (group.group_id, task.task_id)
    ] * 2


async def _two_submitters(session):
    """One task's shared scope: a read-only submitter's group, then its editor's."""
    first, task, job = await _group(session, age=20)
    benchmark = await session.get(CustomBenchmark, first.custom_benchmark_id)
    benchmark.owner_id = "dev-reviewer"
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=OWNER,
            granted_by="dev-reviewer",
            can_edit=False,
        )
    )
    second = RunGroup(
        **{
            column: getattr(first, column)
            for column in (
                "custom_benchmark_id",
                "dataset_manifest_digest",
                "task_set_digest",
                "request_digest",
                "n_attempts",
                "selected_task_count",
                "target_count",
                "planned_trial_count",
                "retry_max_retries",
                "retry_spend_ceiling_usd",
                "environment",
                "deployment",
            )
        },
        group_id=uuid4(),
        idempotency_key=uuid4().hex,
        submitted_by="dev-reviewer",
        created_at=first.created_at + timedelta(minutes=1),
    )
    rerun = JobSubmission(
        job_id=uuid4(),
        task_id=task.task_id,
        kind="harbor_run",
        status=RunStatus.SUCCEEDED,
        deployment="reviews",
        harbor_job_config={},
        finished_at=job.finished_at + timedelta(minutes=1),
    )
    session.add_all([second, rerun])
    await session.flush()
    origin = await session.get(RunGroupTask, (first.group_id, 0))
    session.add(
        RunGroupTask(
            group_id=second.group_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=DIGEST,
            review_snapshot=origin.review_snapshot,
        )
    )
    await session.flush()
    session.add(
        RunGroupJob(group_id=second.group_id, task_id=task.task_id, job_id=rerun.job_id)
    )
    await session.commit()
    return first, second, task


def _recording(monkeypatch, calls):
    """Record each submitter tried, then prepare as them for real."""
    real = human_reviews.prepare_human_review

    async def recording(*args, **kwargs):
        """Record the group, then prepare for real."""
        calls.append(args[2])
        return await real(*args, **kwargs)

    monkeypatch.setattr(human_reviews, "prepare_human_review", recording)


@pytest.mark.parametrize("limit", [25, 1])
async def test_a_read_only_submitter_hands_the_task_to_the_next(
    session, users, monkeypatch, limit
):
    """Groups sharing a task's comparison try each submitter until one may prepare,
    in this pass or, when the batch cut them off, the next."""
    first, second, _ = await _two_submitters(session)
    calls = []
    _recording(monkeypatch, calls)
    for _ in range(2):
        await human_reviews.prepare_reviews(
            _sessions(session), object(), object(), deployment="reviews", limit=limit
        )
    assert calls == [first.group_id, second.group_id]


async def test_a_refused_late_run_falls_back_to_an_editor_already_prepared(
    session, users, monkeypatch
):
    """A read-only submitter's new run reaches the review through the scope's editor,
    whose own row the watermark no longer selects."""
    first, second, _ = await _two_submitters(session)
    row = await session.get(RunGroupTask, (second.group_id, 0))
    row.review_prepared_at = datetime.now(UTC)
    await session.commit()
    calls = []
    _recording(monkeypatch, calls)
    await human_reviews.prepare_reviews(
        _sessions(session), object(), object(), deployment="reviews"
    )
    assert calls == [first.group_id, second.group_id]


async def test_the_benchmark_owner_prepares_when_no_submitter_still_edits(
    session, users, monkeypatch
):
    """A late run whose every launcher lost Edit is prepared as the benchmark's owner,
    who keeps Edit without having launched a group."""
    group, _, _ = await _group(session, age=20)
    benchmark = await session.get(CustomBenchmark, group.custom_benchmark_id)
    benchmark.owner_id = "dev-reviewer"
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=OWNER,
            granted_by="dev-reviewer",
            can_edit=False,
        )
    )
    await session.commit()
    outcomes = []
    real = human_reviews.prepare_human_review

    async def recording(*args, **kwargs):
        """Record who prepared and whether they were refused."""
        try:
            result = await real(*args, **kwargs)
        except Exception as exc:
            outcomes.append((args[1].user_id, type(exc).__name__))
            raise
        outcomes.append((args[1].user_id, "prepared"))
        return result

    monkeypatch.setattr(human_reviews, "prepare_human_review", recording)
    await human_reviews.prepare_reviews(
        _sessions(session), object(), object(), deployment="reviews"
    )
    assert outcomes == [(OWNER, "HumanReviewReadOnly"), ("dev-reviewer", "prepared")]


async def test_an_output_publishing_for_another_deployment_is_left_to_it(
    session, users, monkeypatch
):
    """A pending round whose runs belong to another worker never prepares here."""
    await _group(
        session,
        age=10,
        deployment="another-worker",
        states=[(POLICY, "waiting_for_artifacts")],
    )
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    await human_reviews.prepare_reviews(
        _sessions(session), object(), object(), deployment="reviews"
    )
    assert prepare.await_count == 0


async def test_a_task_the_old_sweep_stamped_is_prepared_once(
    session, users, monkeypatch
):
    """After the rekey a stamped task has no prepared mark, so one sweep rebuilds it."""
    group, task, _ = await _group(session, age=10)
    row = await session.get(RunGroupTask, (group.group_id, 0))
    row.review_last_attempted_at = datetime.now(UTC) - timedelta(minutes=1)
    await session.commit()
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    for _ in range(2):
        await human_reviews.prepare_reviews(
            _sessions(session), object(), object(), deployment="reviews"
        )
    assert [call.args[2:4] for call in prepare.await_args_list] == [
        (group.group_id, task.task_id)
    ]


async def test_a_new_version_joining_a_task_with_a_round_is_taken_once(
    session, users, monkeypatch
):
    """A round spans a task's versions, so a launch of version 2 into a scope whose
    round holds version 1 moves that round and is prepared, once."""
    group, task, _ = await _group(session, age=10, states=[(POLICY, "ready")])
    second = Task(
        org=task.org,
        name=task.name,
        version=2,
        digest="sha256:" + "b" * 64,
        contributor_id=OWNER,
        title="Synthetic worker selection",
        domain="testing",
    )
    session.add(second)
    await session.flush()
    joining = await _joining(session, group, second)
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)

    for _ in range(2):
        await human_reviews.prepare_reviews(
            _sessions(session), object(), object(), deployment="reviews"
        )

    assert [call.args[2:4] for call in prepare.await_args_list] == [
        (joining.group_id, second.task_id)
    ]
