"""Deleting a custom benchmark with its runs (D1-D9 of the 2026-10-12 delete plan).

Run groups, members and jobs are seeded with the rounds tests' helpers, which build
them as production writes them (services/run_groups.py)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
import test_custom_benchmark_rounds_api as rounds

from ge_api.db.tables import (
    Campaign,
    CustomBenchmark,
    Job,
    JobSubmission,
    LeaderboardModelSettings,
    PublicBenchmark,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunPurge,
    ScoreRefreshQueue,
)
from ge_api.services import benchmark_deletion, owned_run_deletion
from ge_api.services.custom_benchmarks import PUBLISHED_LOCKED
from ge_api.testing import HANG_GUARD_S, as_user
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.ports.runner import RunStatus

OWNER, STRANGER, ADMIN = rounds.OWNER, rounds.STRANGER, rounds.ADMIN


@pytest.fixture(autouse=True)
def no_workflow_wakes(api_app):
    """Keep deletion tests off Temporal unless they assert the wake contract."""

    async def ignore(**_: str) -> None:
        """Discard cascaded workflow wakes in tests without a Temporal server."""

    api_app.state.workflow_waker = ignore


@pytest.fixture(autouse=True)
def no_files(monkeypatch):
    """Bucket and local cleanup stay hermetic; the database lifecycle is real."""

    async def nothing(*args):
        """Report no objects removed."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", nothing)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", nothing)


async def _launched(session, group: RunGroup, task, *, submitted_by: str = OWNER):
    """An unstarted run in its attempt slot, written as `run_groups.py` launches one."""
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=submitted_by,
        task_id=task.task_id,
        status=RunStatus.PENDING,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add(Job(job_id=job.job_id, n_total_trials=1, harbor_payload={}))
    session.add(
        RunGroupJob(group_id=group.group_id, task_id=task.task_id, job_id=job.job_id)
    )
    session.add(
        RunGroupTarget(
            group_id=group.group_id, ordinal=0, harness="codex", model_name="model-a"
        )
    )
    session.add(
        RunGroupSampleOrdinal(
            group_id=group.group_id, sample_ordinal=0, n_attempts=group.n_attempts
        )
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
    ids = dict(slot_id=slot.slot_id, group_id=group.group_id, task_id=task.task_id)
    session.add(RunGroupAttemptInitialJob(**ids, job_id=job.job_id))
    await session.flush()
    session.add(RunGroupAttemptExecution(**ids, attempt_number=0, job_id=job.job_id))
    await session.flush()
    session.add(
        RunGroupAttemptCurrentExecution(
            slot_id=slot.slot_id, attempt_number=0, job_id=job.job_id
        )
    )
    await session.flush()
    return job


async def _seeded(session, *, running: bool = False, submitted_by: str = OWNER):
    """A benchmark with one group: graded and failed runs, maybe an unstarted one."""
    benchmark, tasks = await rounds._benchmark(session, count=2)
    group = await rounds._group(session, benchmark, tasks, submitted_by=submitted_by)
    graded, _ = await rounds._trial(
        session, group, tasks[0], reward=1.0, submitted_by=submitted_by
    )
    failed, _ = await rounds._trial(
        session, group, tasks[1], failed=True, submitted_by=submitted_by
    )
    jobs = [graded, failed]
    if running:
        jobs.append(
            await _launched(session, group, tasks[0], submitted_by=submitted_by)
        )
    return benchmark, group, jobs


async def _column(session, column, where):
    """One column read straight from the database, past this session's cached rows."""
    return await session.scalar(
        sa.select(column).where(where).execution_options(populate_existing=True)
    )


async def _preview(client, benchmark: CustomBenchmark, user: str = OWNER):
    """POST the delete preview as `user`."""
    return await client.post(
        f"/custom-benchmarks/{benchmark.benchmark_id}/delete/preview",
        headers=as_user(user),
    )


async def _confirm(client, benchmark: CustomBenchmark, token: str, user: str = OWNER):
    """POST the delete confirmation as `user`."""
    return await client.post(
        f"/custom-benchmarks/{benchmark.benchmark_id}/delete",
        json={"preview_token": token},
        headers=as_user(user),
    )


async def _age(session, benchmark: CustomBenchmark, days: int) -> None:
    """Moves the benchmark's last edit and its groups `days` into the past."""
    then = datetime.now(UTC) - timedelta(days=days)
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == benchmark.benchmark_id)
        .values(updated_at=then)
    )
    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.custom_benchmark_id == benchmark.benchmark_id)
        .values(created_at=then)
    )
    await session.flush()


async def test_the_owner_deletes_the_benchmark_and_every_run_graded_or_not(
    client, session, users
) -> None:
    """D2: a graded and a failed run both go, then the benchmark and its groups."""
    benchmark, group, jobs = await _seeded(session)

    preview = (await _preview(client, benchmark)).json()
    assert (preview["deletable"], preview["still_running"], preview["held_back"]) == (
        2,
        0,
        0,
    )
    done = (await _confirm(client, benchmark, preview["preview_token"])).json()

    assert done["outcome"] == "deleted"
    assert sorted(done["deleted_job_ids"]) == sorted(str(job.job_id) for job in jobs)
    assert await session.get(CustomBenchmark, benchmark.benchmark_id) is None
    assert await session.get(RunGroup, group.group_id) is None
    purged = await session.scalars(
        sa.select(JobSubmission.purged_at).where(
            JobSubmission.job_id.in_([job.job_id for job in jobs])
        )
    )
    assert all(stamp is not None for stamp in purged)


async def test_a_run_still_going_keeps_the_benchmark_archived_for_a_later_round(
    client, session, users
) -> None:
    """D3, D4: finished runs go now; the unstarted one is cancelled and stays, so the
    benchmark is archived until a later round."""
    benchmark, group, jobs = await _seeded(session, running=True)
    benchmark_id, group_id, unstarted = (
        benchmark.benchmark_id,
        group.group_id,
        jobs[2].job_id,
    )

    preview = (await _preview(client, benchmark)).json()
    assert (preview["deletable"], preview["still_running"]) == (2, 1)
    done = (await _confirm(client, benchmark, preview["preview_token"])).json()

    assert (done["outcome"], done["remaining"]) == ("archived", 1)
    archived = CustomBenchmark.archived_at
    assert await _column(
        session, archived, CustomBenchmark.benchmark_id == benchmark_id
    )
    group_cancel = RunGroup.cancel_requested_at
    assert await _column(session, group_cancel, RunGroup.group_id == group_id)
    job_cancel = JobSubmission.cancel_requested_at
    assert await _column(session, job_cancel, JobSubmission.job_id == unstarted)


async def test_deleting_a_benchmark_leaves_a_started_batch_trial_grading(
    client, session, users
) -> None:
    """The delete keeps a started trial and archives the benchmark while it grades."""
    benchmark, group, jobs = await _seeded(session, running=True)
    grader = jobs[2]
    grader.status = RunStatus.RUNNING
    grader.environment = "gcpbatch"
    grader.external_ref = GcpBatchHandle(
        job_id=grader.job_id,
        project="project",
        region="us-central1",
        bucket="bucket",
        phase=BatchPhase.GRADER,
        agent=PhaseRecord(job_name="agent", state="SUCCEEDED"),
        grader=PhaseRecord(),
    ).model_dump_json()
    await session.flush()

    preview = await _preview(client, benchmark)
    assert preview.status_code == 200, preview.text
    done = await _confirm(client, benchmark, preview.json()["preview_token"])
    assert done.status_code == 200, done.text
    assert (done.json()["outcome"], done.json()["remaining"]) == ("archived", 1)
    await session.refresh(group)
    await session.refresh(grader)
    assert group.cancel_requested_at is not None
    assert grader.cancel_requested_at is None
    assert grader.batch_grader_cancel_requested_at is None


async def test_an_archived_benchmark_can_still_be_deleted(
    client, session, users
) -> None:
    """D9: archiving first does not stop a later delete."""
    benchmark, _, _ = await _seeded(session)
    assert (
        await client.post(
            f"/custom-benchmarks/{benchmark.benchmark_id}/archive",
            headers=as_user(OWNER),
        )
    ).status_code == 200

    preview = (await _preview(client, benchmark)).json()
    done = (await _confirm(client, benchmark, preview["preview_token"])).json()

    assert done["outcome"] == "deleted"


async def test_another_user_cannot_see_the_delete(client, session, users) -> None:
    """D1: anyone but the owner or a qualifying admin gets not found."""
    benchmark, _, _ = await _seeded(session)

    assert (await _preview(client, benchmark, STRANGER)).status_code == 404


async def test_an_admin_deletes_someone_elses_benchmark_only_after_30_idle_days(
    client, session, users
) -> None:
    """D1: an admin waits for 30 days with no run and no edit."""
    benchmark, _, _ = await _seeded(session)
    await _age(session, benchmark, days=29)
    assert (await _preview(client, benchmark, ADMIN)).status_code == 404

    await _age(session, benchmark, days=31)
    preview = await _preview(client, benchmark, ADMIN)
    assert preview.status_code == 200
    done = await _confirm(client, benchmark, preview.json()["preview_token"], ADMIN)
    assert done.json()["outcome"] == "deleted"


async def test_a_public_benchmark_is_deleted_only_by_an_admin(
    client, session, users
) -> None:
    """D8: its owner cannot delete it while it is public (409, as for every other
    change); a stranger is told nothing; an admin can at once."""
    benchmark, _, _ = await _seeded(session)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    await session.flush()

    locked = await _preview(client, benchmark, OWNER)
    assert locked.status_code == 409, locked.text
    assert locked.json()["detail"] == PUBLISHED_LOCKED
    assert (await _preview(client, benchmark, STRANGER)).status_code == 404
    assert (await _preview(client, benchmark, ADMIN)).status_code == 200


async def test_an_admin_delete_holds_back_runs_a_community_reader_launched(
    client, session, users
) -> None:
    """A published benchmark's readers launch on their own credentials; deleting it
    keeps their runs and leaves the benchmark archived, as for anyone else's runs."""
    benchmark, _, _ = await _seeded(session, submitted_by=STRANGER)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    await session.flush()

    preview = (await _preview(client, benchmark, ADMIN)).json()
    assert (preview["deletable"], preview["held_back"]) == (0, 2)


async def test_starting_a_delete_takes_it_off_the_public_site(
    client, session, users
) -> None:
    """A delete that leaves it archived over others' runs still closes the listing."""
    benchmark, _, _ = await _seeded(session, submitted_by=STRANGER)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    settings = LeaderboardModelSettings(
        custom_benchmark_id=benchmark.benchmark_id,
        kind="benchmark",
        created_by=OWNER,
        definition={"task_ids": [], "task_families": {}},
    )
    session.add(settings)
    await session.flush()
    session.add(
        PublicBenchmark(
            benchmark_id=benchmark.benchmark_id,
            settings_id=settings.id,
            listed_by=ADMIN,
        )
    )
    await session.flush()

    token = (await _preview(client, benchmark, ADMIN)).json()["preview_token"]
    confirmed = await _confirm(client, benchmark, token, ADMIN)

    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["outcome"] == "archived"
    assert await session.scalar(sa.select(PublicBenchmark.listing_id)) is None


async def test_a_token_is_spent_by_one_confirmation(client, session, users) -> None:
    """D5: the confirm consumes its preview; a second use is refused."""
    benchmark, _, _ = await _seeded(session, running=True)
    token = (await _preview(client, benchmark)).json()["preview_token"]
    await _confirm(client, benchmark, token)

    again = await _confirm(client, benchmark, token)

    assert again.status_code == 409


async def test_a_benchmark_that_never_ran_is_deleted_in_one_step(
    client, session, users
) -> None:
    """No runs: the preview freezes none and the confirm deletes the benchmark."""
    benchmark, _ = await rounds._benchmark(session, count=1)

    preview = (await _preview(client, benchmark)).json()
    assert preview["deletable"] == 0
    done = (await _confirm(client, benchmark, preview["preview_token"])).json()

    assert done == {
        "deleted_job_ids": [],
        "failed_job_ids": [],
        "remaining": 0,
        "outcome": "deleted",
    }
    assert await session.get(CustomBenchmark, benchmark.benchmark_id) is None


async def test_the_audit_names_the_admin_who_deleted_an_idle_benchmark(
    client, session, users
) -> None:
    """Security review: an admin's delete is audited as the admin's, not the owner's."""
    benchmark, _, _ = await _seeded(session)
    await _age(session, benchmark, days=31)
    token = (await _preview(client, benchmark, ADMIN)).json()["preview_token"]

    await _confirm(client, benchmark, token, ADMIN)

    requested_by = await session.scalars(sa.select(RunPurge.requested_by))
    assert list(requested_by) == [ADMIN]


async def test_a_benchmark_made_public_mid_delete_is_not_deleted(
    client, session, users, monkeypatch
) -> None:
    """Security review: the final step re-checks who may delete before the row goes."""
    benchmark, _, _ = await _seeded(session)
    benchmark_id = benchmark.benchmark_id
    token = (await _preview(client, benchmark)).json()["preview_token"]
    original = benchmark_deletion.delete_owned_runs

    async def then_published(*args, **kwargs):
        """Deletes the runs, then the benchmark goes public before the last step."""
        outcome = await original(*args, **kwargs)
        # Another request publishes it: this session's loaded row is not touched.
        await session.execute(
            sa.update(CustomBenchmark)
            .where(CustomBenchmark.benchmark_id == benchmark_id)
            .values(visibility="public", published_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        return outcome

    monkeypatch.setattr(benchmark_deletion, "delete_owned_runs", then_published)
    done = (await _confirm(client, benchmark, token)).json()

    assert (done["outcome"], done["remaining"]) == ("kept", 0)
    kept = await session.scalar(
        sa.select(CustomBenchmark.benchmark_id).where(
            CustomBenchmark.benchmark_id == benchmark_id
        )
    )
    assert kept is not None


async def test_a_refused_confirm_cancels_nothing(client, session, users) -> None:
    """Review: a stale or spent token is refused before any group is cancelled."""
    benchmark, group, jobs = await _seeded(session, running=True)
    group_id, unstarted = group.group_id, jobs[2].job_id

    refused = await _confirm(client, benchmark, "not-a-preview")

    assert refused.status_code == 409
    group_cancel = RunGroup.cancel_requested_at
    assert await _column(session, group_cancel, RunGroup.group_id == group_id) is None
    job_cancel = JobSubmission.cancel_requested_at
    assert await _column(session, job_cancel, JobSubmission.job_id == unstarted) is None

    assert (
        await _column(
            session,
            CustomBenchmark.deletion_started_at,
            CustomBenchmark.benchmark_id == benchmark.benchmark_id,
        )
        is None
    )


async def test_the_owner_deletes_runs_an_admin_launched_on_the_benchmark(
    client, session, users
) -> None:
    """Review: an admin's group and runs on the owner's benchmark go with it."""
    benchmark, _, jobs = await _seeded(session, submitted_by=ADMIN)

    preview = (await _preview(client, benchmark)).json()
    assert (preview["deletable"], preview["held_back"]) == (2, 0)
    done = (await _confirm(client, benchmark, preview["preview_token"])).json()

    assert done["outcome"] == "deleted"
    assert sorted(done["deleted_job_ids"]) == sorted(str(job.job_id) for job in jobs)


async def test_a_standalone_regrade_of_a_benchmark_run_goes_with_it(
    client, session, users
) -> None:
    """Review: a regrade outside any group is one of the benchmark's runs, so its
    source is not held back forever."""
    benchmark, tasks = await rounds._benchmark(session, count=1)
    group = await rounds._group(session, benchmark, tasks)
    source, _ = await rounds._trial(session, group, tasks[0])
    regrade, _ = await rounds._trial(session, group, tasks[0], member=False)
    regrade.source_agent_job_id = source.job_id
    await session.flush()

    preview = (await _preview(client, benchmark)).json()
    assert (preview["deletable"], preview["held_back"]) == (2, 0)
    done = (await _confirm(client, benchmark, preview["preview_token"])).json()

    assert done["outcome"] == "deleted"
    assert str(regrade.job_id) in done["deleted_job_ids"]


async def test_the_cap_never_freezes_a_run_apart_from_its_regrade(
    client, session, users, monkeypatch
) -> None:
    """Review: past the 200-run cap a regrade goes in the first round and its source
    in the next, instead of every confirm being refused."""
    monkeypatch.setattr(owned_run_deletion, "MAX_SELECTED_RUNS", 1)
    benchmark, tasks = await rounds._benchmark(session, count=1)
    group = await rounds._group(session, benchmark, tasks)
    runs = [await rounds._trial(session, group, tasks[0]) for _ in range(2)]
    # The lower id sorts first, so it is the source a plain cut would freeze alone.
    (source, source_trial), (regrade, _) = sorted(runs, key=lambda run: run[0].job_id)
    regrade.retry_of_trial_id = source_trial.trial_id
    await session.flush()

    first = (await _preview(client, benchmark)).json()
    assert (first["deletable"], first["later"]) == (1, 1)
    done = (await _confirm(client, benchmark, first["preview_token"])).json()
    assert (done["outcome"], done["deleted_job_ids"]) == (
        "archived",
        [str(regrade.job_id)],
    )

    second = (await _preview(client, benchmark)).json()
    done = (await _confirm(client, benchmark, second["preview_token"])).json()
    assert (done["outcome"], done["deleted_job_ids"]) == (
        "deleted",
        [str(source.job_id)],
    )


async def test_eligibility_is_asked_in_bounded_chunks(
    client, session, users, monkeypatch
) -> None:
    """Review: no eligibility query binds every run of a large benchmark at once."""
    monkeypatch.setattr(owned_run_deletion, "_ELIGIBLE_CHUNK", 1)
    monkeypatch.setattr(owned_run_deletion, "MAX_SELECTED_RUNS", 1)
    sizes: list[int] = []
    original = owned_run_deletion._eligible

    async def counted(session, owner_id, ids, **kwargs):
        """Records how many ids each eligibility query binds."""
        sizes.append(len(ids))
        return await original(session, owner_id, ids, **kwargs)

    monkeypatch.setattr(owned_run_deletion, "_eligible", counted)
    benchmark, _, _ = await _seeded(session)

    preview = (await _preview(client, benchmark)).json()

    assert (preview["deletable"], preview["later"]) == (1, 1)
    assert sizes and max(sizes) == 1


async def test_a_regrade_someone_else_submitted_is_held_back_not_deleted(
    client, session, users
) -> None:
    """Security review: the delete reaches only the owner's runs and those of whoever
    launched a group on the benchmark, never another user's regrade."""
    benchmark, tasks = await rounds._benchmark(session, count=1)
    group = await rounds._group(session, benchmark, tasks)
    source, _ = await rounds._trial(session, group, tasks[0])
    regrade, _ = await rounds._trial(
        session, group, tasks[0], member=False, submitted_by=STRANGER
    )
    regrade.source_agent_job_id = source.job_id
    await session.flush()
    regrade_id = regrade.job_id

    preview = (await _preview(client, benchmark)).json()
    assert (preview["deletable"], preview["held_back"]) == (0, 2)
    done = (await _confirm(client, benchmark, preview["preview_token"])).json()

    assert (done["outcome"], done["remaining"]) == ("archived", 2)
    purged = JobSubmission.purged_at
    assert await _column(session, purged, JobSubmission.job_id == regrade_id) is None


async def test_another_benchmarks_preview_cannot_confirm_this_delete(
    client, session, users
) -> None:
    """Review: a token frozen for another benchmark's runs is refused, and none of
    those runs go."""
    first, _, first_jobs = await _seeded(session)
    second, _, _ = await _seeded(session)
    first_ids = [job.job_id for job in first_jobs]
    token = (await _preview(client, first)).json()["preview_token"]

    refused = await _confirm(client, second, token)

    assert refused.status_code == 409
    purged = sa.select(JobSubmission.purged_at).where(
        JobSubmission.job_id.in_(first_ids)
    )
    stamps = await session.scalars(purged.execution_options(populate_existing=True))
    assert all(stamp is None for stamp in stamps)


async def test_a_regrade_in_another_chunk_does_not_hold_its_source_back(
    client, session, users, monkeypatch
) -> None:
    """Review: eligibility is asked in chunks, but a source's regrade elsewhere in
    the selection still lets the source go in the same round."""
    monkeypatch.setattr(owned_run_deletion, "_ELIGIBLE_CHUNK", 1)
    benchmark, tasks = await rounds._benchmark(session, count=1)
    group = await rounds._group(session, benchmark, tasks)
    runs = [await rounds._trial(session, group, tasks[0]) for _ in range(2)]
    (_, source_trial), (regrade, _) = runs
    regrade.retry_of_trial_id = source_trial.trial_id
    await session.flush()

    preview = (await _preview(client, benchmark)).json()

    assert (preview["deletable"], preview["held_back"]) == (2, 0)


async def test_a_run_whose_cleanup_fails_keeps_the_benchmark_archived(
    client, session, users, monkeypatch
) -> None:
    """Review: a failed purge reports the run, leaves it open, and keeps the benchmark
    and its group for the next delete."""
    benchmark, group, jobs = await _seeded(session)
    benchmark_id, group_id, broken = (
        benchmark.benchmark_id,
        group.group_id,
        jobs[0].job_id,
    )

    async def fail_one(job, *args):
        """Bucket cleanup fails for one run only."""
        if job.job_id == broken:
            raise RuntimeError("bucket unavailable")
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", fail_one)
    preview = (await _preview(client, benchmark)).json()
    done = (await _confirm(client, benchmark, preview["preview_token"])).json()

    assert (done["outcome"], done["remaining"]) == ("archived", 1)
    assert done["failed_job_ids"] == [str(broken)]
    kept = await _column(
        session,
        CustomBenchmark.benchmark_id,
        CustomBenchmark.benchmark_id == benchmark_id,
    )
    assert kept is not None
    assert await _column(session, RunGroup.group_id, RunGroup.group_id == group_id)


async def test_a_regrade_of_a_regrade_goes_with_the_benchmark(
    client, session, users
) -> None:
    """Review: the lineage follows regrades however deep the chain runs."""
    benchmark, tasks = await rounds._benchmark(session, count=1)
    group = await rounds._group(session, benchmark, tasks)
    source, _ = await rounds._trial(session, group, tasks[0])
    first, _ = await rounds._trial(session, group, tasks[0], member=False)
    second, _ = await rounds._trial(session, group, tasks[0], member=False)
    first.source_agent_job_id = source.job_id
    second.source_agent_job_id = first.job_id
    await session.flush()
    chain = sorted(str(job.job_id) for job in (source, first, second))

    preview = (await _preview(client, benchmark)).json()
    done = (await _confirm(client, benchmark, preview["preview_token"])).json()

    assert done["outcome"] == "deleted"
    assert sorted(done["deleted_job_ids"]) == chain


async def test_a_recent_run_group_keeps_an_admin_out_of_an_old_benchmark(
    client, session, users
) -> None:
    """D1 review: an old edit is not idle when a run group launched recently."""
    benchmark, _, _ = await _seeded(session)
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == benchmark.benchmark_id)
        .values(updated_at=datetime.now(UTC) - timedelta(days=40))
    )
    await session.flush()

    assert (await _preview(client, benchmark, ADMIN)).status_code == 404


async def test_a_benchmark_deleted_by_a_concurrent_confirm_reads_as_deleted(
    client, session, users, monkeypatch
) -> None:
    """Review: a row another confirm deleted meanwhile reads as deleted."""
    benchmark, _ = await rounds._benchmark(session, count=1)
    benchmark_id = benchmark.benchmark_id
    token = (await _preview(client, benchmark)).json()["preview_token"]
    original = benchmark_deletion.delete_owned_runs

    async def then_gone(*args, **kwargs):
        """Spends the token, then another request deletes the benchmark."""
        outcome = await original(*args, **kwargs)
        await session.execute(
            sa.delete(CustomBenchmark)
            .where(CustomBenchmark.benchmark_id == benchmark_id)
            .execution_options(synchronize_session=False)
        )
        await session.commit()
        return outcome

    monkeypatch.setattr(benchmark_deletion, "delete_owned_runs", then_gone)
    done = (await _confirm(client, benchmark, token)).json()

    assert done["outcome"] == "deleted"


async def test_a_preview_alone_changes_nothing(client, session, users) -> None:
    """Review: until the confirm, the benchmark, its group and its runs stay as is."""
    benchmark, group, jobs = await _seeded(session, running=True)
    benchmark_id, group_id = benchmark.benchmark_id, group.group_id
    job_ids = [job.job_id for job in jobs]

    assert (await _preview(client, benchmark)).status_code == 200

    archived = CustomBenchmark.archived_at
    where = CustomBenchmark.benchmark_id == benchmark_id
    assert await _column(session, CustomBenchmark.benchmark_id, where) is not None
    assert await _column(session, archived, where) is None
    group_cancel = RunGroup.cancel_requested_at
    assert await _column(session, group_cancel, RunGroup.group_id == group_id) is None
    rows = await session.execute(
        sa.select(JobSubmission.purged_at, JobSubmission.cancel_requested_at)
        .where(JobSubmission.job_id.in_(job_ids))
        .execution_options(populate_existing=True)
    )
    assert all(value is None for row in rows for value in row)


async def test_a_retry_recorded_only_as_an_attempt_execution_goes_too(
    client, session, users
) -> None:
    """Review: a retry lives in attempt executions without a run_group_jobs row, as
    run_group_retries.py writes it, and still goes with the benchmark."""
    benchmark, tasks = await rounds._benchmark(session, count=1)
    group = await rounds._group(session, benchmark, tasks)
    first = await _launched(session, group, tasks[0])
    first.status = RunStatus.FAILED
    retry, _ = await rounds._trial(session, group, tasks[0], member=False)
    slot_id = await session.scalar(
        sa.select(RunGroupAttemptExecution.slot_id).where(
            RunGroupAttemptExecution.job_id == first.job_id
        )
    )
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot_id,
            attempt_number=1,
            group_id=group.group_id,
            task_id=tasks[0].task_id,
            job_id=retry.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=first.job_id,
        )
    )
    await session.flush()
    retry_id = str(retry.job_id)

    preview = (await _preview(client, benchmark)).json()
    done = (await _confirm(client, benchmark, preview["preview_token"])).json()

    assert retry_id in done["deleted_job_ids"]


@pytest.mark.parametrize("after_preview", [False, True])
@pytest.mark.parametrize("reference", ["baseline", "source"])
async def test_saved_comparisons_block_benchmark_deletion_before_purge(
    client, session, users, after_preview, reference
) -> None:
    """Preview and confirm preserve a benchmark whose reports feed a comparison."""
    from ge_api.db.tables import Analysis, AnalysisSource

    benchmark, group, jobs = await _seeded(session)
    token = (
        (await _preview(client, benchmark)).json()["preview_token"]
        if after_preview
        else None
    )
    source = Analysis(
        target_kind="run_group",
        group_id=group.group_id,
        producer="run-analysis@0.4.0",
        submitted_by=OWNER,
        status="queued",
    )
    session.add(source)
    await session.flush()
    comparison = Analysis(
        target_kind="comparison",
        baseline_analysis_id=source.analysis_id if reference == "baseline" else None,
        producer="run-analysis@0.4.0",
        submitted_by=OWNER,
        status="queued",
    )
    session.add(comparison)
    await session.flush()
    if reference == "source":
        session.add(
            AnalysisSource(
                analysis_id=comparison.analysis_id,
                source_analysis_id=source.analysis_id,
            )
        )
    await session.commit()
    response = (
        await _confirm(client, benchmark, token)
        if after_preview
        else await _preview(client, benchmark)
    )
    assert response.status_code == 409, response.text
    assert "saved analysis comparisons" in response.json()["detail"]
    assert await session.get(CustomBenchmark, benchmark.benchmark_id) is not None
    assert await session.get(RunGroup, group.group_id) is not None
    for job in jobs:
        assert (
            await _column(
                session, JobSubmission.purged_at, JobSubmission.job_id == job.job_id
            )
            is None
        )
    assert await session.scalar(sa.select(sa.func.count()).select_from(RunPurge)) == 0


def _chat(benchmark, status: str, generation: int, **context: str):
    """A Task QA chat on `benchmark`, as its admission and dispatch leave the row."""
    from ge_api.db.tables.task_qa import TaskQaSession

    execution = f"projects/p/locations/l/jobs/ge-task-qa/executions/e{generation}"
    return TaskQaSession(
        owner_id=OWNER,
        benchmark_id=benchmark.benchmark_id,
        plugin_version="1",
        model="fixture",
        status=status,
        generation=generation,
        execution=execution if status == "running" else None,
        context=context,
    )


async def test_benchmark_cascade_wakes_the_deleted_task_qa_generation(
    client, session, users, api_app
) -> None:
    """Deleted live generations are woken together after commit; the benchmark's other
    chats go unwoken and another benchmark keeps all of its own."""
    from ge_api.db.tables.task_qa import TaskQaSession

    benchmark, tasks = await rounds._benchmark(session, count=1)
    other, _ = await rounds._benchmark(session, count=1)
    first, second = [
        str((await rounds._group(session, benchmark, tasks)).group_id) for _ in range(2)
    ]
    live = [
        _chat(benchmark, "running", 2, group_id=first),
        _chat(benchmark, "running", 3, group_id=first),
        _chat(benchmark, "running", 4, group_id=second),
        _chat(benchmark, "starting", 5, group_id=second),
    ]
    quiet = [
        _chat(benchmark, "idle", 2, group_id=first),
        _chat(benchmark, "queued", 0, group_id=second),
    ]
    kept = [_chat(other, "running", 6), _chat(other, "idle", 1)]
    session.add_all([*live, *quiet, *kept])
    await session.commit()
    woken: list[str] = []
    open_at_wake: list[bool] = []
    active = peak = 0

    async def wake(*, workflow_id: str) -> None:
        """Record the open transaction and the wakes in flight, then yield once."""
        nonlocal active, peak
        # Read before any await: a query here would open a transaction of its own.
        open_at_wake.append(session.in_transaction())
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
        finally:
            active -= 1
        woken.append(workflow_id)

    api_app.state.workflow_waker = wake
    preview = await _preview(client, benchmark)
    confirm = await _confirm(client, benchmark, preview.json()["preview_token"])

    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["outcome"] == "deleted"
    assert open_at_wake == [False] * len(live)
    print(f"benchmark_delete_peak_inflight={peak} items=4")
    assert sorted(woken) == sorted(
        f"task-qa/{chat.session_id}/{chat.generation}" for chat in live
    )
    assert peak == len(live)
    assert set(await session.scalars(sa.select(TaskQaSession.session_id))) == {
        chat.session_id for chat in kept
    }


async def test_a_rolled_back_benchmark_deletion_keeps_its_chats_and_wakes_none(
    client, session, users, api_app, monkeypatch
) -> None:
    """A deletion that fails before its commit keeps every chat and sends no wake."""
    from ge_api.db.tables.task_qa import TaskQaSession

    benchmark, _ = await rounds._benchmark(session, count=1)
    chats = [_chat(benchmark, "running", 2), _chat(benchmark, "idle", 1)]
    session.add_all(chats)
    await session.commit()
    chat_ids = {chat.session_id for chat in chats}
    woken: list[str] = []

    async def wake(*, workflow_id: str) -> None:
        """Record any wake the failed deletion sends."""
        woken.append(workflow_id)

    api_app.state.workflow_waker = wake
    token = (await _preview(client, benchmark)).json()["preview_token"]
    delete = session.delete

    async def refuse_the_benchmark(instance: object) -> None:
        """Fail the deletion's last statement before its commit."""
        if isinstance(instance, CustomBenchmark):
            raise RuntimeError("benchmark delete failed")
        await delete(instance)

    monkeypatch.setattr(session, "delete", refuse_the_benchmark)
    with pytest.raises(RuntimeError, match="benchmark delete failed"):
        await _confirm(client, benchmark, token)
    await session.rollback()

    assert woken == []
    assert set(await session.scalars(sa.select(TaskQaSession.session_id))) == chat_ids


@pytest.mark.parametrize("stage", ["preview", "confirm", "final"])
@pytest.mark.parametrize("reference", ["followup", "comparison"])
async def test_surviving_followups_block_source_benchmark_deletion(
    client, session, users, monkeypatch, stage, reference
) -> None:
    """Every deletion admission preserves predecessor context for a surviving run."""
    from ge_api.db.tables import Analysis

    benchmark, group, jobs = await _seeded(session)
    source = Analysis(
        target_kind="run_group",
        group_id=group.group_id,
        producer="run-analysis",
        submitted_by=OWNER,
        status="queued",
    )
    source.analysis_id = uuid4()
    await session.commit()
    benchmark_id, group_id, source_id = (
        benchmark.benchmark_id,
        group.group_id,
        source.analysis_id,
    )
    job_ids = [job.job_id for job in jobs]
    token = None
    if stage != "preview":
        token = (await _preview(client, benchmark)).json()["preview_token"]
    followup = Analysis(
        target_kind="jobs" if reference == "followup" else "comparison",
        previous_analysis_id=source.analysis_id if reference == "followup" else None,
        baseline_analysis_id=source.analysis_id if reference == "comparison" else None,
        producer="run-analysis",
        submitted_by=OWNER,
        status="queued",
    )
    if stage == "final":
        original_delete = benchmark_deletion.delete_owned_runs

        async def add_followup(current, *args, **kwargs):
            """Introduce a committed reference after initial confirmation admission."""
            outcome = await original_delete(current, *args, **kwargs)
            current.add(source)
            await current.flush()
            current.add(followup)
            await current.commit()
            return outcome

        monkeypatch.setattr(benchmark_deletion, "delete_owned_runs", add_followup)
    else:
        session.add(source)
        await session.flush()
        session.add(followup)
        await session.commit()
    response = (
        await _preview(client, benchmark)
        if stage == "preview"
        else await _confirm(client, benchmark, token)
    )
    if stage == "final":
        assert response.status_code == 200, response.text
        assert response.json()["outcome"] == "kept"
        assert set(response.json()["deleted_job_ids"]) == {
            str(job_id) for job_id in job_ids
        }
    else:
        assert response.status_code == 409, response.text
        assert "saved analysis" in response.json()["detail"]
    assert await session.get(CustomBenchmark, benchmark_id) is not None
    assert await session.get(RunGroup, group_id) is not None
    assert (
        await _column(
            session,
            Analysis.previous_analysis_id
            if reference == "followup"
            else Analysis.baseline_analysis_id,
            Analysis.analysis_id == sa.inspect(followup).identity[0],
        )
        == source_id
    )
    for job_id in job_ids:
        purged_at = await _column(
            session, JobSubmission.purged_at, JobSubmission.job_id == job_id
        )
        assert (purged_at is not None) == (stage == "final")
    assert await session.scalar(sa.select(sa.func.count()).select_from(RunPurge)) == (
        1 if stage == "final" else 0
    )


async def test_whole_benchmark_deletion_preserves_internal_followup_chain(
    client, session, users
) -> None:
    """Parent deletion preserves analyses until explicit analysis cleanup."""
    from ge_api.db.tables import Analysis

    benchmark, tasks = await rounds._benchmark(session, count=1)
    first = await rounds._group(session, benchmark, tasks)
    second = await rounds._group(session, benchmark, tasks)
    source = Analysis(
        target_kind="run_group",
        group_id=first.group_id,
        producer="run-analysis",
        submitted_by=OWNER,
        status="queued",
    )
    session.add(source)
    await session.flush()
    followup = Analysis(
        target_kind="run_group",
        group_id=second.group_id,
        previous_analysis_id=source.analysis_id,
        producer="run-analysis",
        submitted_by=OWNER,
        status="queued",
    )
    session.add(followup)
    await session.commit()
    source_id, followup_id, benchmark_id = (
        source.analysis_id,
        followup.analysis_id,
        benchmark.benchmark_id,
    )
    preview = await _preview(client, benchmark)
    assert preview.status_code == 409, preview.text
    session.expire_all()
    assert await session.get(CustomBenchmark, benchmark_id) is not None
    assert await session.get(Analysis, source_id) is not None
    assert await session.get(Analysis, followup_id) is not None


@pytest.mark.parametrize("finish", ["deleted", "failed", "cancelled", "disconnected"])
async def test_purge_fence_survives_commits_and_releases(
    isolated_engine, monkeypatch, tmp_path, finish
):
    """Run purging excludes activation until completion, failure or cancellation."""
    import asyncio

    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import SkillOverlay, User
    from ge_api.db.tables.skill_refinements import SkillRefinement
    from ge_api.db.tables.task_qa import TaskQaSession
    from ge_api.services.skill_refinement import owned_refinement
    from ge_core.ports.identity import Principal, Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    principal = Principal(user_id=OWNER, role=Role.ADMIN)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.ADMIN))
        await seed.flush()
        benchmark, _, _ = await _seeded(seed)
        overlay = SkillOverlay(
            owner_id=OWNER,
            manifest_digest="sha256:" + "a" * 64,
            folders=["skill"],
            file_count=1,
            unpacked_bytes=1,
        )
        conversation = TaskQaSession(
            owner_id=OWNER,
            benchmark_id=benchmark.benchmark_id,
            plugin_version="1",
            model="fixture",
        )
        seed.add_all([overlay, conversation])
        await seed.flush()
        revision = SkillRefinement(
            session_id=conversation.session_id,
            request_id=uuid4(),
            target={"key": "plugin:run-analysis", "kind": "plugin"},
            context={},
            objective="retained evidence",
            base_overlay_id=overlay.overlay_id,
            status="proposed",
        )
        seed.add(revision)
        await seed.commit()
        benchmark_id, revision_id = benchmark.benchmark_id, revision.refinement_id
        preview = await benchmark_deletion.preview_benchmark_deletion(
            seed, principal, benchmark_id
        )
    entered, release = asyncio.Event(), asyncio.Event()
    pid = None

    async def purge(*args):
        """Pause inside actual deletion after durable purge admission commits."""
        nonlocal pid
        pid = await deleting.scalar(sa.text("SELECT pg_backend_pid()"))
        entered.set()
        await release.wait()
        if finish == "failed":
            raise OSError("storage unavailable")
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", purge)
    async with factory() as deleting, factory() as adopting:
        cached = await adopting.get(CustomBenchmark, benchmark_id)
        assert cached.deletion_started_at is None
        await adopting.commit()
        deletion = asyncio.create_task(
            benchmark_deletion.delete_benchmark(
                deleting,
                principal,
                benchmark_id,
                preview.preview_token,
                live_relay_store=None,
                data_root=tmp_path,
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), HANG_GUARD_S)
            from ge_api.services.run_groups import RunGroupRefused, _select_custom_tasks

            with pytest.raises(RunGroupRefused, match="deletion has started"):
                await _select_custom_tasks(adopting, principal, benchmark_id, None)
            await adopting.rollback()
            with pytest.raises(
                HTTPException, match="Source benchmark deletion has started"
            ):
                await asyncio.wait_for(
                    owned_refinement(adopting, principal, revision_id, lock=True), 3
                )
            await adopting.rollback()
            if finish in {"cancelled", "disconnected"}:
                if finish == "disconnected":
                    async with factory() as disconnect:
                        assert await disconnect.scalar(
                            sa.text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}
                        )
                deletion.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await deletion
                if finish == "disconnected":
                    await deleting.invalidate()
                else:
                    await deleting.close()
            else:
                release.set()
                result = await asyncio.wait_for(deletion, HANG_GUARD_S)
                assert result.outcome == (
                    "deleted" if finish == "deleted" else "archived"
                )
            if finish == "deleted":
                assert await adopting.get(CustomBenchmark, benchmark_id) is None
            else:
                with pytest.raises(
                    HTTPException, match="Source benchmark deletion has started"
                ):
                    await owned_refinement(adopting, principal, revision_id, lock=True)
                await adopting.rollback()

                async def recovered(*args):
                    """The retry has a working object store."""
                    return 0

                monkeypatch.setattr(owned_run_deletion, "_purge_bucket", recovered)
                retry = await benchmark_deletion.preview_benchmark_deletion(
                    adopting, principal, benchmark_id
                )
                result = await benchmark_deletion.delete_benchmark(
                    adopting,
                    principal,
                    benchmark_id,
                    retry.preview_token,
                    live_relay_store=None,
                    data_root=tmp_path,
                )
                assert result.outcome == "deleted"
        finally:
            release.set()
            deletion.cancel()
            await asyncio.gather(deletion, return_exceptions=True)


async def test_deleting_a_public_benchmark_projects_its_runs_families_first(
    client, session, users
) -> None:
    """The group delete queues each family its runs counted under; the delete projects
    them before the campaign lock its end took, so the commit crosses no lock order."""
    benchmark, group, jobs = await _seeded(session, submitted_by=ADMIN)
    benchmark.visibility, benchmark.published_at = "public", datetime.now(UTC)
    session.add(
        Campaign(
            custom_benchmark_id=benchmark.benchmark_id,
            started_by=ADMIN,
            status="open",
            setup={},
            task_total=2,
            harness="codex",
            harness_version="0.155.0",
            provider="openai",
            model="gpt-5.4-mini",
        )
    )
    await session.flush()

    preview = (await _preview(client, benchmark, ADMIN)).json()
    done = await _confirm(client, benchmark, preview["preview_token"], ADMIN)

    assert done.status_code == 200, done.text
    assert done.json()["outcome"] == "deleted"
    queued = await session.scalar(
        sa.select(sa.func.count()).select_from(ScoreRefreshQueue)
    )
    assert queued == 0
