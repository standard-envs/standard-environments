"""Revalidation of presser and separate payer accounts between Harbor sweep tasks."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor_check_sweep_test_support import (
    _admin_pick,
    _attach_members,
    _jobs,
    _patch_lane,
)
from run_groups_api_support import _benchmark, _digest
from test_harbor_checks_api import _claude

from ge_api.db.tables import (
    CustomBenchmark,
    HarborCheckRun,
    HarborCheckSweep,
    Identity,
    IdentityDeletion,
    JobSubmission,
    Task,
    User,
    ValidityGateRun,
)
from ge_api.services.harbor_check_sweeps import (
    _MAY_NOT_RUN,
    advance_harbor_check_sweep,
    start_harbor_check_sweep,
)
from ge_api.services.harbor_checks import HarborChecksRefused, record_harbor_checks
from ge_api.testing import allow_only_lanes, as_user
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


async def _start_failed_first_task(
    client, session, users, api_app, monkeypatch, *, count: int
) -> tuple[str, list, UUID]:
    """Start an admin-picked sweep as ``admin`` paid by ``dev`` and fail task one."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, tasks = await _benchmark(session, count=count)
    await _admin_pick(session, users["dev"])

    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])
    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.FAILED, output_dir=None
    )
    return started.json()["sweep_id"], tasks, first_job_id


@pytest.mark.parametrize(
    ("target", "expected_reason"),
    [
        ("admin", "the presser's account is no longer active"),
        ("dev", "the payer's account is no longer active"),
    ],
)
async def test_deactivated_account_after_first_task_never_queues_second_task(
    client, session, users, api_app, monkeypatch, target: str, expected_reason: str
) -> None:
    """Deactivating presser or separate payer after task one stops before task two."""
    sweep_id, _tasks, first_job_id = await _start_failed_first_task(
        client, session, users, api_app, monkeypatch, count=2
    )
    await session.execute(
        sa.update(User).where(User.user_id == users[target]).values(is_active=False)
    )

    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_job_id
    )
    assert moved == 0
    sweep = await session.get(HarborCheckSweep, sweep_id)
    assert sweep is not None and sweep.status == "stopped"
    assert sweep.stop_reason == expected_reason
    assert len(await _jobs(session)) == 1


@pytest.mark.parametrize(
    ("target", "expected_reason"),
    [
        ("admin", "the presser's account is no longer active"),
        ("dev", "the payer's account is no longer active"),
    ],
)
async def test_raced_check_deactivated_account_stops_before_next_task(
    client, session, users, api_app, monkeypatch, target: str, expected_reason: str
) -> None:
    """Deactivating presser or payer during a :922 race stops before queueing."""
    sweep_id, tasks, first_job_id = await _start_failed_first_task(
        client, session, users, api_app, monkeypatch, count=3
    )

    from ge_api.services import harbor_check_sweeps as sweep_svc

    orig_enqueue = sweep_svc._enqueue
    raced = {"done": False}

    async def raced_enqueue(db, services, sweep, task, job_id, *, runtime, presser):
        """Simulate a direct check racing task two while deactivating *target*."""
        if task.task_id == tasks[1].task_id and not raced["done"]:
            raced["done"] = True
            await db.execute(
                sa.update(User)
                .where(User.user_id == users[target])
                .values(is_active=False)
            )
            raise HarborChecksRefused("a direct check is already running")
        return await orig_enqueue(
            db, services, sweep, task, job_id, runtime=runtime, presser=presser
        )

    monkeypatch.setattr(sweep_svc, "_enqueue", raced_enqueue)
    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_job_id
    )
    assert raced["done"]
    assert moved == 0
    sweep = await session.get(HarborCheckSweep, sweep_id)
    assert sweep is not None and sweep.status == "stopped"
    assert sweep.stop_reason == expected_reason
    assert len(await _jobs(session)) == 1


async def test_raced_ownership_transfer_before_admission_write_stops_sweep(
    isolated_engine, api_app, monkeypatch
) -> None:
    """Ownership transfer after may_run_task aborts admission write lock-free."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    allow_only_lanes(api_app, "gcpbatch")
    services = api_app.state.services
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = f"xfer-owner-{uuid4().hex[:8]}"
    new_owner = f"xfer-admin-{uuid4().hex[:8]}"
    async with factory() as seed, seed.begin():
        seed.add_all(
            [
                User(user_id=owner, role=Role.CONTRIBUTOR, display_name="Owner"),
                User(user_id=new_owner, role=Role.ADMIN, display_name="NewOwner"),
            ]
        )
        await seed.flush()
        await _claude(seed, owner)
        own_task = Task(
            task_id=uuid4(),
            org="xfer-bench",
            name=f"own-{uuid4().hex[:6]}",
            version=1,
            digest=_digest(f"xfer-own-{uuid4()}"),
            archive_digest=_digest(f"xfer-own-bundle-{uuid4()}"),
            contributor_id=owner,
            title="Own Task",
            domain="testing",
            state="accepted",
            visibility="listed",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        other_task = Task(
            task_id=uuid4(),
            org="xfer-bench",
            name=f"other-{uuid4().hex[:6]}",
            version=1,
            digest=_digest(f"xfer-other-{uuid4()}"),
            archive_digest=_digest(f"xfer-other-bundle-{uuid4()}"),
            contributor_id=owner,
            title="Other Task",
            domain="testing",
            state="accepted",
            visibility="listed",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        bm = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="xfer-recheck",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add_all([own_task, other_task, bm])
        await _attach_members(seed, bm.benchmark_id, [own_task, other_task])
        await seed.flush()

    async def admit_with_transfer(selection, *, task, gateway=None, **_kwargs):
        """Transfer task 2 ownership in a separate tx once inside admission."""
        if task.task_id == other_task.task_id:
            async with factory() as xfer, xfer.begin():
                await xfer.execute(
                    sa.update(Task)
                    .where(Task.task_id == other_task.task_id)
                    .values(contributor_id=new_owner)
                )
        return selection.provider, {"project_id": "p", "region": "r"}

    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.resolve_sandbox", admit_with_transfer
    )
    from ge_api.services.harbor_check_sweeps import SweepSource

    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    async with factory() as s, s.begin():
        sweep = await start_harbor_check_sweep(
            s,
            services,
            principal,
            source=SweepSource("custom", bm.benchmark_id),
            tasks=[own_task, other_task],
            estimated_usd=0.10,
        )
        sweep_id = sweep.sweep_id
        first_job_id = sweep.current_job_id
    assert first_job_id is not None

    async with factory() as s, s.begin():
        await record_harbor_checks(
            s, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
        )
        moved = await advance_harbor_check_sweep(s, services, first_job_id)
    assert moved == 0

    async with factory() as verify:
        saved = await verify.get(HarborCheckSweep, sweep_id)
        assert saved is not None and saved.status == "stopped"
        assert saved.stop_reason == _MAY_NOT_RUN
        jobs = list(await verify.scalars(sa.select(JobSubmission.job_id)))
        assert jobs == [first_job_id]
        other_runs = list(
            await verify.scalars(
                sa.select(HarborCheckRun.job_id).where(
                    HarborCheckRun.task_id == other_task.task_id
                )
            )
        )
        other_gates = list(
            await verify.scalars(
                sa.select(ValidityGateRun.job_id).where(
                    ValidityGateRun.task_id == other_task.task_id
                )
            )
        )
        assert other_runs == []
        assert other_gates == []


async def test_deleting_queued_custom_task_stops_sweep_before_next_task(
    client, session, users, api_app, monkeypatch
) -> None:
    """Deleting a queued custom task stops the sweep before queuing later tasks."""
    from harbor_check_sweep_test_support import _custom_benchmark

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    benchmark_id, tasks = await _custom_benchmark(
        session, users["contributor"], "del-mid-sweep", count=3
    )
    await _claude(session, users["contributor"])

    started = await client.post(
        f"/custom-benchmarks/{benchmark_id}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])
    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.FAILED, output_dir=None
    )

    from ge_api.db.tables import CustomBenchmarkTask

    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark_id,
            CustomBenchmarkTask.task_id == tasks[1].task_id,
        )
    )
    await session.execute(sa.delete(Task).where(Task.task_id == tasks[1].task_id))
    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_job_id
    )
    assert moved == 0
    sweep = await session.get(HarborCheckSweep, started.json()["sweep_id"])
    assert sweep is not None and sweep.status == "stopped"
    assert (
        sweep.stop_reason
        == "a task was removed from this custom benchmark or is no longer accessible"
    )
    assert len(await _jobs(session)) == 1


@pytest.mark.parametrize(
    ("change", "expected_reason"),
    [
        (
            "demote_presser",
            "only an admin can publish benchmark images for Harbor checks",
        ),
        ("tombstone_payer", "the payer's account is no longer active"),
    ],
)
async def test_raced_account_revocation_inside_admit_stops_sweep_without_job(
    isolated_engine,
    api_app,
    monkeypatch,
    change: str,
    expected_reason: str,
) -> None:
    """Demoting the presser or tombstoning the payer inside admit inserts no job."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.harbor_check_sweeps import SweepSource

    allow_only_lanes(api_app, "gcpbatch")
    services = api_app.state.services
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    presser_id = f"admit-presser-{uuid4().hex[:8]}"
    payer_id = f"admit-payer-{uuid4().hex[:8]}"
    payer_sub = f"sub-{payer_id}"
    async with factory() as seed, seed.begin():
        seed.add_all(
            [
                User(user_id="dev-admin", role=Role.ADMIN, display_name="SeedAdmin"),
                User(user_id=presser_id, role=Role.ADMIN, display_name="Presser"),
                User(user_id=payer_id, role=Role.ADMIN, display_name="Payer"),
            ]
        )
        await seed.flush()
        seed.add(Identity(provider="workos", subject=payer_sub, user_id=payer_id))
        await seed.flush()
        await _admin_pick(seed, payer_id)
        dataset_id, tasks = await _benchmark(seed, count=2)
        await seed.flush()

    async def fake_resolve_sandbox(selection, *, task, gateway=None, **_kwargs):
        """Stub first task sandbox and commit revocation mid-admit on task two."""
        if task.task_id == tasks[1].task_id:
            async with factory() as writer, writer.begin():
                if change == "demote_presser":
                    await writer.execute(
                        sa.update(User)
                        .where(User.user_id == presser_id)
                        .values(role=Role.CONTRIBUTOR)
                    )
                else:
                    writer.add(
                        IdentityDeletion(
                            provider="workos",
                            subject=payer_sub,
                            event_id=f"del-{uuid4().hex}",
                            deleted_at=datetime.now(UTC),
                        )
                    )
        return selection.provider, {"project_id": "p", "region": "r"}

    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.resolve_sandbox", fake_resolve_sandbox
    )
    principal = Principal(user_id=presser_id, role=Role.ADMIN)
    async with factory() as s, s.begin():
        sweep = await start_harbor_check_sweep(
            s,
            services,
            principal,
            source=SweepSource("dataset", dataset_id),
            tasks=tasks,
            estimated_usd=0.10,
        )
        sweep_id = sweep.sweep_id
        first_job_id = sweep.current_job_id
    assert first_job_id is not None

    async with factory() as s, s.begin():
        await record_harbor_checks(
            s, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
        )
        moved = await advance_harbor_check_sweep(s, services, first_job_id)
    assert moved == 0

    async with factory() as verify:
        saved = await verify.get(HarborCheckSweep, sweep_id)
        assert saved is not None and saved.status == "stopped"
        assert saved.stop_reason == expected_reason
        jobs = list(await verify.scalars(sa.select(JobSubmission.job_id)))
        assert jobs == [first_job_id]
        second_runs = list(
            await verify.scalars(
                sa.select(HarborCheckRun.job_id).where(
                    HarborCheckRun.task_id == tasks[1].task_id
                )
            )
        )
        second_gates = list(
            await verify.scalars(
                sa.select(ValidityGateRun.job_id).where(
                    ValidityGateRun.task_id == tasks[1].task_id
                )
            )
        )
        assert second_runs == []
        assert second_gates == []


@pytest.mark.parametrize("source_kind", ["dataset", "custom"])
async def test_dev_operator_sweep_admits_first_task(
    client, session, users, api_app, monkeypatch, source_kind: str
) -> None:
    """Dev operators in ADMIN_ROLES queue task 1 for dataset and custom sweeps."""
    from harbor_check_sweep_test_support import _custom_benchmark

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    if source_kind == "dataset":
        source_id, tasks = await _benchmark(session, count=2)
        await _admin_pick(session, users["admin"])
        url = f"/datasets/{source_id}/harbor-checks"
    else:
        source_id, tasks = await _custom_benchmark(
            session, users["contributor"], "dev-publish-sweep", count=2
        )
        await _claude(session, users["dev"])
        url = f"/custom-benchmarks/{source_id}/harbor-checks"

    started = await client.post(
        url,
        headers=as_user(users["dev"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    body = started.json()
    assert body["status"] == "running"
    assert body["tasks"][0]["task_id"] == str(tasks[0].task_id)
    assert body["tasks"][0]["job_id"] is not None
    assert len(await _jobs(session)) == 1


async def test_raced_custom_share_revocation_inside_admit_stops_sweep_without_job(
    isolated_engine, api_app, monkeypatch
) -> None:
    """Revoking Edit access inside admit blocks private reference tasks."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
    from ge_api.services.harbor_check_sweeps import SweepSource
    from ge_core.models.task import TaskVisibility

    allow_only_lanes(api_app, "gcpbatch")
    services = api_app.state.services
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner_id = f"share-owner-{uuid4().hex[:8]}"
    presser_id = f"share-presser-{uuid4().hex[:8]}"
    async with factory() as seed, seed.begin():
        seed.add_all(
            [
                User(user_id=owner_id, role=Role.ADMIN, display_name="Owner"),
                User(user_id=presser_id, role=Role.CONTRIBUTOR, display_name="Presser"),
            ]
        )
        await seed.flush()
        await _claude(seed, presser_id)
        ref_tasks = []
        for idx in range(2):
            t = Task(
                task_id=uuid4(),
                org=f"priv-ref-{uuid4().hex[:6]}",
                name=f"ref-{idx}",
                version=1,
                digest=_digest(f"priv-ref-{idx}"),
                archive_digest=_digest(f"priv-ref-b-{idx}"),
                contributor_id=owner_id,
                title=f"Private Ref {idx}",
                domain="testing",
                state="accepted",
                visibility=TaskVisibility.PRIVATE,
                provenance=TaskProvenance.BENCHMARK_REFERENCE,
                difficulty="medium",
                category="coding",
            )
            seed.add(t)
            ref_tasks.append(t)
        bm = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner_id,
            name=f"share-revoke-{uuid4().hex[:6]}",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add(bm)
        await seed.flush()
        await _attach_members(seed, bm.benchmark_id, ref_tasks)
        seed.add(
            CustomBenchmarkShare(
                benchmark_id=bm.benchmark_id,
                user_id=presser_id,
                granted_by=owner_id,
                can_edit=True,
            )
        )
        await seed.flush()

    async def fake_resolve_sandbox(selection, *, task, gateway=None, **_kwargs):
        """Delete presser's benchmark share in a separate tx once inside admit."""
        if task.task_id == ref_tasks[1].task_id:
            async with factory() as writer, writer.begin():
                await writer.execute(
                    sa.delete(CustomBenchmarkShare).where(
                        CustomBenchmarkShare.benchmark_id == bm.benchmark_id,
                        CustomBenchmarkShare.user_id == presser_id,
                    )
                )
        return selection.provider, {"project_id": "p", "region": "r"}

    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.resolve_sandbox", fake_resolve_sandbox
    )
    principal = Principal(user_id=presser_id, role=Role.CONTRIBUTOR)
    async with factory() as s, s.begin():
        sweep = await start_harbor_check_sweep(
            s,
            services,
            principal,
            source=SweepSource("custom", bm.benchmark_id),
            tasks=ref_tasks,
            estimated_usd=0.10,
        )
        sweep_id = sweep.sweep_id
        first_job_id = sweep.current_job_id
    assert first_job_id is not None

    async with factory() as s, s.begin():
        await record_harbor_checks(
            s, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
        )
        moved = await advance_harbor_check_sweep(s, services, first_job_id)
    assert moved == 0

    async with factory() as verify:
        saved = await verify.get(HarborCheckSweep, sweep_id)
        assert saved is not None and saved.status == "stopped"
        assert (
            saved.stop_reason == "the presser can no longer run this custom benchmark"
        )
        assert list(await verify.scalars(sa.select(JobSubmission.job_id))) == [
            first_job_id
        ]
        assert (
            list(
                await verify.scalars(
                    sa.select(HarborCheckRun.job_id).where(
                        HarborCheckRun.task_id == ref_tasks[1].task_id
                    )
                )
            )
            == []
        )
        assert (
            list(
                await verify.scalars(
                    sa.select(ValidityGateRun.job_id).where(
                        ValidityGateRun.task_id == ref_tasks[1].task_id
                    )
                )
            )
            == []
        )
