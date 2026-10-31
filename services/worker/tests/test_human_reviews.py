"""Optional review preparation follows completed jobs and repairs bounded cohorts."""

import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    CustomBenchmark,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
    Task,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.human_reviews import HumanReviewCollection, HumanReviewSample
from ge_api.services.human_review_access import (
    _digest,
    _display_policy,
    _effective_policy_version,
)
from ge_api.services.human_review_bindings import review_binding
from ge_api.services.human_review_credentials import ReviewScrubContext
from ge_api.services.job_logs import scrubber_for_materials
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


async def _group(session, *, age=0, deployment="reviews", declared=True, states=()):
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
        created_at=created,
    )
    job = JobSubmission(
        job_id=uuid4(),
        task_id=task.task_id,
        kind="harbor_run",
        status=RunStatus.SUCCEEDED,
        deployment=deployment,
        harbor_job_config={},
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
        )
    )
    await session.flush()
    session.add(
        RunGroupJob(group_id=group.group_id, task_id=task.task_id, job_id=job.job_id)
    )
    for policy, state in states:
        session.add(
            HumanReviewCollection(
                collection_id=uuid4(),
                group_id=group.group_id,
                task_id=task.task_id,
                task_digest=task.digest,
                contract_digest=snapshot["digest"],
                contract_snapshot=snapshot["contract"],
                membership_digest=DIGEST,
                renderer_policy_version=policy,
                state=state,
                intended_count=2,
                coverage=[],
                updated_at=created,
            )
        )
    await session.commit()
    return group, task, job


def _sessions(session):
    """Share the fixture's rollback boundary across production-shaped sessions."""
    return async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )


async def _prepare_reviews_with_available_dependencies(session, secrets):
    """Supply the store only when the frozen/current helper accepts that dependency."""
    import inspect

    options = {"deployment": "reviews"}
    if "secrets" in inspect.signature(human_reviews.prepare_reviews).parameters:
        options["secrets"] = secrets
    return await human_reviews.prepare_reviews(
        _sessions(session), object(), object(), **options
    )


async def test_review_service_forwards_its_existing_secret_store(monkeypatch):
    """Automatic preparation receives the same store already owned by the worker."""
    secrets = object()
    job_id = uuid4()
    worker = SimpleNamespace(
        _sessionmaker=object(),
        _services=SimpleNamespace(storage=object(), secrets=secrets),
        _lane_output_storage=object(),
        deployment="reviews",
    )
    prepare = AsyncMock(return_value=1)
    monkeypatch.setattr(human_reviews, "prepare_reviews", prepare)
    assert await JobService.prepare_human_reviews(worker, job_id=job_id) == 1
    prepare.assert_awaited_once()
    assert prepare.await_args.kwargs.get("secrets") is secrets
    assert prepare.await_args.kwargs["job_id"] == job_id


async def test_review_helper_forwards_its_secret_store(session, users, monkeypatch):
    """Each selected task receives the supplied store for credential scrub context."""
    group, task, _ = await _group(session)
    secrets = object()
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    assert await _prepare_reviews_with_available_dependencies(session, secrets) == 1
    prepare.assert_awaited_once()
    assert prepare.await_args.args[2:4] == (group.group_id, task.task_id)
    assert prepare.await_args.kwargs.get("secrets") is secrets


async def _ready_context_collection(session, group, task, job, snapshot, created):
    """Retain two frozen eligible samples using native slot and display identities."""
    job.submitted_by = OWNER
    job.log_redaction_by_pattern = False
    job.harbor_job_config = {
        "agents": [
            {"name": "synthetic", "model_name": f"candidate-{index}"}
            for index in range(2)
        ]
    }
    session.add_all(
        [
            Job(job_id=job.job_id, n_total_trials=2, harbor_payload={}),
            RunGroupSampleOrdinal(
                group_id=group.group_id, sample_ordinal=0, n_attempts=1
            ),
            *[
                RunGroupTarget(
                    group_id=group.group_id,
                    ordinal=index,
                    harness="synthetic",
                    model_name=f"candidate-{index}",
                )
                for index in range(2)
            ],
        ]
    )
    await session.flush()
    collection_id = uuid4()
    samples, members, coverage, contexts = [], [], [], {}
    display_policy = _display_policy()
    scrubber, fingerprint = scrubber_for_materials([])
    for index, launch_agent in enumerate(job.harbor_job_config["agents"]):
        slot = RunGroupAttemptSlot(
            slot_id=uuid4(),
            group_id=group.group_id,
            task_id=task.task_id,
            target_ordinal=index,
            sample_ordinal=0,
        )
        trial = Trial(
            trial_id=uuid4(),
            job_id=job.job_id,
            task_id=task.task_id,
            task_digest=task.digest,
            task_name=task.name,
            trial_name=f"synthetic-{index}",
            agent_name="synthetic",
            model_name=launch_agent["model_name"],
            submitted_by=OWNER,
            credential_source="unknown",
            harbor_payload={
                "_ge_evidence_authority": "host_attested",
                "agent_result": {},
                "config": {"agent": launch_agent},
            },
            finished_at=created,
        )
        session.add_all([slot, trial])
        await session.flush()
        session.add(
            RunGroupAttemptExecution(
                slot_id=slot.slot_id,
                attempt_number=0,
                group_id=group.group_id,
                task_id=task.task_id,
                job_id=job.job_id,
            )
        )
        configuration = {
            "harness": "synthetic",
            "harness_version": None,
            "model_name": launch_agent["model_name"],
            "model_provider": None,
            "resolved_model_name": None,
            "evaluation_config": None,
            "evaluation_config_digest": None,
            "launch_agent": launch_agent,
        }
        context = ReviewScrubContext(job.job_id, OWNER, 0, fingerprint, scrubber)
        member = dict(
            sample_id=uuid4(),
            slot_id=slot.slot_id,
            trial_id=trial.trial_id,
            job_id=job.job_id,
            attempt_number=0,
            configuration=configuration,
            configuration_digest=_digest(configuration),
            prepared_digest=DIGEST,
            prepared_size=1,
            evidence={
                "policy_version": display_policy["renderer"],
                "scrub_version": display_policy["scrub"],
                "scrub_context": context.binding(),
                "boundary": "steps/1",
                "boundary_evidence": {
                    "result_sha256": "d" * 64,
                    "manifest_sha256": "e" * 64,
                },
                "baseline_sha256": "a" * 64,
                "document_sha256": {
                    name: "b" * 64 for name in ("original", "revised", "redline")
                },
                "files": {},
                "notices": [],
            },
        )
        samples.append(HumanReviewSample(collection_id=collection_id, **member))
        contexts[member["sample_id"]] = context
        members.append(
            {
                key: str(value) if isinstance(value, UUID) else value
                for key, value in member.items()
            }
        )
        coverage.append({"slot_id": str(slot.slot_id), "state": "eligible"})
    session.add(
        HumanReviewCollection(
            collection_id=collection_id,
            group_id=group.group_id,
            task_id=task.task_id,
            task_digest=task.digest,
            contract_digest=snapshot["digest"],
            contract_snapshot=snapshot,
            membership_digest=_digest(members),
            renderer_policy_version=_effective_policy_version(None, samples, contexts),
            state="ready",
            intended_count=2,
            coverage=coverage,
            created_at=created,
            updated_at=created,
        )
    )
    await session.flush()
    session.add_all(samples)


async def test_latest_context_ready_skips_repair_and_finish_events(
    session, users, monkeypatch
):
    """A tagged ready display supersedes older pending metadata for both triggers."""
    policy = human_reviews.renderer_policy_version()
    groups = []
    for historical in (False, True):
        group, task, job = await _group(session, age=10)
        snapshot = review_binding(METADATA, task.digest).snapshot
        created = datetime.now(UTC) - timedelta(minutes=2)
        if historical:
            session.add(
                HumanReviewCollection(
                    collection_id=uuid4(),
                    group_id=group.group_id,
                    task_id=task.task_id,
                    task_digest=task.digest,
                    contract_digest=snapshot["digest"],
                    contract_snapshot=snapshot,
                    membership_digest=DIGEST,
                    renderer_policy_version=policy,
                    state="collecting_runs",
                    intended_count=2,
                    coverage=[],
                    created_at=created,
                    updated_at=created,
                )
            )
        await _ready_context_collection(
            session, group, task, job, snapshot, created + timedelta(minutes=1)
        )
        groups.append((group, task, job))
    await session.commit()
    prepare = AsyncMock(return_value=SimpleNamespace(state="ready"))
    monkeypatch.setattr(human_reviews, "prepare_human_review", prepare)
    assert (
        await human_reviews.prepare_reviews(
            _sessions(session), object(), object(), deployment="reviews"
        )
        == 0
    )
    for _, _, job in groups:
        assert (
            await human_reviews.prepare_reviews(
                _sessions(session),
                object(),
                object(),
                deployment="reviews",
                job_id=job.job_id,
            )
            == 0
        )
    prepare.assert_not_awaited()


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
    """Only a replacement execution event revisits a terminal insufficient cohort."""
    policy = human_reviews.renderer_policy_version()
    group, task, original = await _group(
        session, states=[(policy, "insufficient_eligible_outputs")]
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
    session.add(
        HumanReviewCollection(
            collection_id=uuid4(),
            group_id=group.group_id,
            task_id=sibling.task_id,
            task_digest=sibling.digest,
            contract_digest=snapshot["digest"],
            contract_snapshot=snapshot["contract"],
            membership_digest=DIGEST,
            renderer_policy_version=policy,
            state="insufficient_eligible_outputs",
            intended_count=2,
            coverage=[],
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


async def test_repair_is_bounded_oldest_first_and_uses_current_renderer(
    session, users, monkeypatch
):
    """A ready obsolete policy is rebuilt; current ready and foreign rows stay out."""
    policy = human_reviews.renderer_policy_version()
    oldest = await _group(session, age=50, states=[("obsolete", "ready")])
    waiting = await _group(session, age=40, states=[(policy, "waiting_for_artifacts")])
    later = await _group(session, age=10)
    await _group(session, age=100, declared=False)
    await _group(session, age=100, deployment="another-worker")
    await _group(
        session, age=100, states=[(policy, "ready"), ("obsolete", "collecting_runs")]
    )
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
        oldest[0].group_id,
        waiting[0].group_id,
    ]
    assert later[0].group_id not in [call.args[2] for call in prepare.await_args_list]
    prepare.reset_mock(side_effect=True)
    prepare.return_value = SimpleNamespace(state="collecting_runs")
    await human_reviews.prepare_reviews(
        _sessions(session), object(), object(), deployment="reviews", limit=2
    )
    assert prepare.await_args_list[0].args[2] == later[0].group_id


async def test_repair_rotates_past_a_full_batch_of_revoked_edit_grants(
    session, users, caplog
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
        assert (
            await human_reviews.prepare_reviews(
                sessions, object(), object(), deployment="reviews"
            )
            == 0
        )
    collections = list(await session.scalars(sa.select(HumanReviewCollection)))
    assert [(row.group_id, row.task_id, row.state) for row in collections] == [
        (healthy.group_id, task.task_id, "collecting_runs")
    ]


async def test_finish_survives_review_selection_failure(monkeypatch, caplog):
    """Unavailable optional review queries cannot turn a finished run into failure."""
    job_id = uuid4()
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(
        workflow_run_id="finished-run", status=RunStatus.SUCCEEDED
    )

    @asynccontextmanager
    async def owned(*_args):
        """Yield an already terminal run to the real finish method."""
        yield session

    worker = SimpleNamespace(
        _owned_session=owned,
        _release_gateway_route=AsyncMock(),
        _save_trial_metrics=AsyncMock(),
        _sessionmaker=object(),
        _services=SimpleNamespace(storage=object(), secrets=object()),
        _lane_output_storage=object(),
        deployment="reviews",
    )
    worker.prepare_human_reviews = partial(JobService.prepare_human_reviews, worker)
    prepare = AsyncMock(side_effect=RuntimeError("database unavailable"))
    monkeypatch.setattr(human_reviews, "prepare_reviews", prepare)
    with caplog.at_level(logging.WARNING):
        await JobService.finish(worker, job_id, "finished-run")
    assert session.commit.await_count == 2
    worker._save_trial_metrics.assert_awaited_once_with(job_id)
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
