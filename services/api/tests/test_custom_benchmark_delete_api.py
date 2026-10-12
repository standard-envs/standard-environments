"""Deleting a custom benchmark with its runs (D1-D9 of the 2026-10-12 delete plan).

Run groups, members and jobs are seeded with the rounds tests' helpers, which build
them as production writes them (services/run_groups.py)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
import test_custom_benchmark_rounds_api as rounds

from ge_api.db.tables import (
    CustomBenchmark,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupJob,
    RunPurge,
)
from ge_api.services import benchmark_deletion, owned_run_deletion
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus

OWNER, STRANGER, ADMIN = rounds.OWNER, rounds.STRANGER, rounds.ADMIN


@pytest.fixture(autouse=True)
def no_files(monkeypatch):
    """Bucket and local cleanup stay hermetic; the database lifecycle is real."""

    async def nothing(*args):
        """Report no objects removed."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", nothing)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", nothing)


async def _seeded(session, *, running: bool = False):
    """A benchmark with one group: a graded run, a failed run, maybe a running one."""
    benchmark, tasks = await rounds._benchmark(session, count=2)
    group = await rounds._group(session, benchmark, tasks)
    graded, _ = await rounds._trial(session, group, tasks[0], reward=1.0)
    failed, _ = await rounds._trial(session, group, tasks[1], failed=True)
    jobs = [graded, failed]
    if running:
        job = JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            submitted_by=OWNER,
            task_id=tasks[0].task_id,
            status=RunStatus.RUNNING,
            harbor_job_config={},
        )
        session.add(job)
        await session.flush()
        session.add(Job(job_id=job.job_id, n_total_trials=1, harbor_payload={}))
        session.add(
            RunGroupJob(
                group_id=group.group_id, task_id=tasks[0].task_id, job_id=job.job_id
            )
        )
        await session.flush()
        jobs.append(job)
    return benchmark, group, jobs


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

    assert done["benchmark_deleted"] is True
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
    """D3: finished runs go now; the running one stays, so the benchmark is archived."""
    benchmark, _, _ = await _seeded(session, running=True)

    preview = (await _preview(client, benchmark)).json()
    assert (preview["deletable"], preview["still_running"]) == (2, 1)
    done = (await _confirm(client, benchmark, preview["preview_token"])).json()

    assert (done["benchmark_deleted"], done["remaining"]) == (False, 1)
    row = await session.get(CustomBenchmark, benchmark.benchmark_id)
    assert row is not None and row.archived_at is not None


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

    assert done["benchmark_deleted"] is True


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
    assert done.json()["benchmark_deleted"] is True


async def test_a_public_benchmark_is_deleted_only_by_an_admin(
    client, session, users
) -> None:
    """D8: its owner cannot delete it while it is public; an admin can at once."""
    benchmark, _, _ = await _seeded(session)
    benchmark.visibility = "public"
    await session.flush()

    assert (await _preview(client, benchmark, OWNER)).status_code == 404
    assert (await _preview(client, benchmark, ADMIN)).status_code == 200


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
        "benchmark_deleted": True,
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
        await session.execute(
            sa.update(CustomBenchmark)
            .where(CustomBenchmark.benchmark_id == benchmark_id)
            .values(visibility="public")
        )
        return outcome

    monkeypatch.setattr(benchmark_deletion, "delete_owned_runs", then_published)
    done = (await _confirm(client, benchmark, token)).json()

    assert (done["benchmark_deleted"], done["remaining"]) == (False, 0)
    kept = await session.scalar(
        sa.select(CustomBenchmark.benchmark_id).where(
            CustomBenchmark.benchmark_id == benchmark_id
        )
    )
    assert kept is not None
