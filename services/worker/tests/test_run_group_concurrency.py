"""A run group's `max_concurrency` caps concurrent trials, independent of
lane quota pacing and stacking with Studio lane admission (ticket 429)."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from test_job_submission import FakeRunner, make_service

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
    Task,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.runner import RunStatus
from ge_worker.run_group_concurrency import run_group_concurrency_for_tick


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _seed_capped_group(
    session: AsyncSession,
    *,
    submitted_by: str,
    max_concurrency: int | None,
    count: int,
    environment: str = "gcpbatch",
) -> tuple[UUID, list[JobSubmission]]:
    """A run group of `count` PENDING siblings under one `max_concurrency`
    cap, each the current execution of its own slot -- the same lineage
    shape `finalize_run_group` builds, trimmed to what admission reads."""
    tag = uuid4().hex[:8]
    dataset = Dataset(
        name=f"ticket-429/{tag}",
        org="ticket-429",
        version="1.0.0",
        description="Concurrency fixture",
        content_hash=_digest(f"dataset-{tag}"),
        task_count=count,
    )
    session.add(dataset)
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=dataset.name,
            version=dataset.version,
            source_revision_kind="git_commit",
            source_revision_value=hashlib.sha256(tag.encode()).hexdigest()[:40],
            manifest_digest=_digest(f"manifest-{tag}"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="ticket-test",
            converter_version="1.0.0",
            converter_source_commit=None,
            converter_mapping_digest=_digest(f"mapping-{tag}"),
            harbor_version="0.21.0",
            harbor_source_commit=None,
            source_upstream="https://example.invalid/ticket-429",
            source_digest=_digest(f"source-{tag}"),
            license_expression="Apache-2.0",
            license_source="https://example.invalid/LICENSE",
            notices=[],
            created_by=submitted_by,
        )
    )
    group = RunGroup(
        dataset_id=dataset.dataset_id,
        dataset_manifest_digest=_digest(f"manifest-{tag}"),
        submitted_by=submitted_by,
        idempotency_key=f"concurrency-{tag}",
        request_digest=_digest(f"request-{tag}"),
        task_set_digest=_digest(f"tasks-{tag}"),
        n_attempts=1,
        selected_task_count=count,
        total_task_count=count,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=0,
        planned_trial_count=count,
        environment=environment,
        max_concurrency=max_concurrency,
        sandbox_project_id="p" if environment == "gcpbatch" else None,
        sandbox_region="us-east1" if environment == "gcpbatch" else None,
    )
    session.add(group)
    await session.flush()
    session.add(RunGroupTarget(group_id=group.group_id, ordinal=0, harness="nop"))
    session.add(
        RunGroupSampleOrdinal(group_id=group.group_id, sample_ordinal=0, n_attempts=1)
    )
    await session.flush()
    jobs: list[JobSubmission] = []
    for ordinal in range(count):
        task = Task(
            org="ticket-429",
            name=f"task-{tag}-{ordinal}",
            version=1,
            digest=_digest(f"task-{tag}-{ordinal}"),
            archive_digest=_digest(f"archive-{tag}-{ordinal}"),
            contributor_id=submitted_by,
            title=f"Task {ordinal}",
            domain="testing",
            state=ReviewState.ACCEPTED,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            visibility=TaskVisibility.BENCHMARK,
        )
        session.add(task)
        await session.flush()
        session.add(
            CanonicalDatasetTask(
                dataset_id=dataset.dataset_id,
                ordinal=ordinal,
                source_task_id=f"source-{ordinal}",
                harbor_name=f"ticket-429/task-{ordinal}",
                bundle_path=f"tasks/task-{ordinal}",
                task_id=task.task_id,
                task_digest=task.digest,
                bundle_manifest_digest=_digest(f"bundle-{tag}-{ordinal}"),
                step_count=1,
                verifier_environment_mode="separate",
                environment_type="docker",
                criterion_count=1,
                dimensions=["reward"],
                app_identities=[],
            )
        )
        session.add(
            RunGroupTask(
                group_id=group.group_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
                archive_digest=task.archive_digest,
            )
        )
        job = JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            submitted_by=submitted_by,
            task_id=task.task_id,
            status=RunStatus.PENDING,
            environment=environment,
            sandbox_project_id="p" if environment == "gcpbatch" else None,
            sandbox_region="us-east1" if environment == "gcpbatch" else None,
            harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
            max_attempts=3,
        )
        session.add(job)
        await session.flush()
        slot = RunGroupAttemptSlot(
            slot_id=uuid4(),
            group_id=group.group_id,
            task_id=task.task_id,
            target_ordinal=0,
            sample_ordinal=0,
        )
        session.add(slot)
        session.add(
            RunGroupJob(
                job_id=job.job_id, group_id=group.group_id, task_id=task.task_id
            )
        )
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
        await session.flush()
        session.add(
            RunGroupAttemptCurrentExecution(
                slot_id=slot.slot_id, attempt_number=0, job_id=job.job_id
            )
        )
        await session.flush()
        jobs.append(job)
    return group.group_id, jobs


async def test_two_pending_jobs_on_a_one_trial_cap_admit_only_one(
    session, users
) -> None:
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=2
    )

    admission = await run_group_concurrency_for_tick(session)

    admitted = set(admission.reservations)
    blocked = set(admission.blocked_job_ids)
    assert len(admitted) == 1 and len(blocked) == 1
    assert admitted | blocked == {job.job_id for job in jobs}
    assert admission.reservations[next(iter(admitted))] == 1


async def test_a_running_trial_blocks_a_pending_one_at_the_cap(session, users) -> None:
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=2
    )
    running, pending = jobs
    running.status = RunStatus.RUNNING
    running.harbor_job_config = {**running.harbor_job_config, "n_concurrent_trials": 1}
    await session.flush()

    admission = await run_group_concurrency_for_tick(session)

    assert admission.blocked_job_ids == [pending.job_id]
    assert admission.reservations == {}


async def test_a_quota_waiting_trial_still_counts_against_the_cap(
    session, users
) -> None:
    """429 controller review: red before -- a job waiting on GCP quota was
    charged zero, so more jobs were admitted and all ran once quota freed."""
    import json

    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=2
    )
    waiting, pending = jobs
    waiting.status = RunStatus.RUNNING
    waiting.harbor_job_config = {**waiting.harbor_job_config, "n_concurrent_trials": 1}
    waiting.external_ref = json.dumps(
        {
            "phase": "agent",
            "agent": {"job_name": None, "quota_held_at": "2026-09-17T12:00:00Z"},
        }
    )
    await session.flush()

    admission = await run_group_concurrency_for_tick(session)

    assert admission.blocked_job_ids == [pending.job_id]
    assert admission.reservations == {}


async def test_an_uncapped_group_is_never_managed_by_this_admission(
    session, users
) -> None:
    """`max_concurrency IS NULL` leaves a group entirely off this admission's
    candidate query -- ordinary `store.claim` decides it, unaffected."""
    await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=None, count=3
    )

    admission = await run_group_concurrency_for_tick(session)

    assert admission.blocked_job_ids == []
    assert admission.reservations == {}


async def test_a_cap_of_two_never_lets_a_third_trial_claim(
    session, users, bundle_storage, tmp_path
) -> None:
    """Placement test (429): a group capped at 2 never admits a third trial
    in one worker tick. The fake gcpbatch runner resolves synchronously (one
    tick both launches and ingests, as the durability suite's own fixtures
    note), so "never more than 2 running" is observed as "never more than 2
    leave PENDING in one tick" -- the exact quantity `max_concurrency` gates."""
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=2, count=5
    )
    job_ids = [job.job_id for job in jobs]

    runner = FakeRunner()
    data_dir = tmp_path / "data"
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})

    async def pending_count() -> int:
        statuses = (
            (
                await session.execute(
                    sa.select(JobSubmission.status).where(
                        JobSubmission.job_id.in_(job_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        return sum(1 for status in statuses if status is RunStatus.PENDING)

    before = await pending_count()
    max_admitted_in_one_tick = 0
    for _ in range(len(jobs) + 2):
        await service.tick()
        after = await pending_count()
        admitted_this_tick = before - after
        max_admitted_in_one_tick = max(max_admitted_in_one_tick, admitted_this_tick)
        assert admitted_this_tick <= 2, "max_concurrency=2 must never admit a third"
        before = after
    assert max_admitted_in_one_tick >= 1, "the fixture should have admitted something"
    assert await pending_count() == 0, "every job should eventually launch"
