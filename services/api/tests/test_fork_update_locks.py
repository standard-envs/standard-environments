"""An update copies the newer origin version into an owned runnable copy, so it holds
the benchmark grant that lets it run that version, as forking does."""

import asyncio
from contextlib import suppress
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_benchmark_sharing_authoring_locks import _wait_locked

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    ForkCatchup,
    Task,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import fork_updates
from ge_api.services.benchmark_sharing import grant_benchmark
from ge_api.services.bundles import ingest_bundle
from ge_api.services.fork_updates import ForkUpdateRefused, apply_update
from ge_api.services.forks import fork_for_user
from ge_api.testing import SHARED_TASK_BUNDLE_DIR, write_bundle
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


async def _seed(
    factory, storage, path: Path
) -> tuple[Principal, Principal, UUID, UUID]:
    """The editor's fork of an owner's v1, behind a private accepted v2 the editor runs
    only by a benchmark Edit grant; returns both principals, the benchmark and fork."""
    owner = Principal(user_id=f"owner-{uuid4().hex}", role=Role.CONTRIBUTOR)
    editor = Principal(user_id=f"editor-{uuid4().hex}", role=Role.CONTRIBUTOR)
    name = f"race/{uuid4().hex}"
    async with factory() as db:
        db.add_all(
            [
                User(user_id=owner.user_id, role=owner.role),
                User(
                    user_id=editor.user_id,
                    role=editor.role,
                    email=f"{editor.user_id}@example.com",
                ),
            ]
        )
        await db.flush()
        v1 = (
            await ingest_bundle(
                db, storage, owner, write_bundle(path / "v1", name=name), layered=True
            )
        ).task
        v1.state = ReviewState.ACCEPTED
        await db.flush()
        fork = (await fork_for_user(db, storage, editor, [v1.task_id])).forks[0]
        root = write_bundle(path / "v2", name=name)
        dockerfile = root / "environment" / "Dockerfile"
        dockerfile.write_text(dockerfile.read_text() + "RUN true\n")
        v2 = (await ingest_bundle(db, storage, owner, root, layered=True)).task
        v2.state = ReviewState.ACCEPTED
        v2.visibility = TaskVisibility.PRIVATE
        benchmark = CustomBenchmark(
            owner_id=owner.user_id,
            name="Update race",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        db.add(benchmark)
        await db.flush()
        db.add_all(
            [
                CustomBenchmarkTask(
                    benchmark_id=benchmark.benchmark_id,
                    task_id=v2.task_id,
                    task_digest=v2.digest,
                    ordinal=0,
                ),
                CustomBenchmarkShare(
                    benchmark_id=benchmark.benchmark_id,
                    user_id=editor.user_id,
                    granted_by=owner.user_id,
                    can_edit=True,
                ),
            ]
        )
        await db.commit()
        return owner, editor, benchmark.benchmark_id, fork.task_id


@pytest.mark.parametrize("update_first", [False, True])
async def test_an_update_serializes_with_a_downgrade_of_the_grant_that_runs_its_origin(
    isolated_engine, bundle_storage, tmp_path: Path, update_first: bool
) -> None:
    """The update commits before the downgrade, or waits for it and copies nothing."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner, editor, benchmark_id, fork_id = await _seed(
        factory, bundle_storage, tmp_path
    )
    email = f"{editor.user_id}@example.com"
    pending = None
    async with factory() as changer, factory() as updater, factory() as observer:
        try:
            if update_first:
                await apply_update(
                    updater, bundle_storage, editor, fork_id, to_version=2
                )
                pid = await changer.scalar(sa.text("SELECT pg_backend_pid()"))
                pending = asyncio.create_task(
                    grant_benchmark(changer, owner, benchmark_id, email, False)
                )
                await _wait_locked(observer, pid, pending)
                await updater.commit()
                await asyncio.wait_for(pending, 5)
                await changer.commit()
            else:
                await grant_benchmark(changer, owner, benchmark_id, email, False)
                pid = await updater.scalar(sa.text("SELECT pg_backend_pid()"))
                pending = asyncio.create_task(
                    apply_update(updater, bundle_storage, editor, fork_id, to_version=2)
                )
                await _wait_locked(observer, pid, pending)
                await changer.commit()
                with pytest.raises(ForkUpdateRefused, match="not run it"):
                    await asyncio.wait_for(pending, 5)
                await updater.rollback()
                fork = await observer.get(Task, fork_id)
                assert fork is not None and fork.superseded_by_task_id is None
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await updater.rollback()
            await changer.rollback()


async def _seed_reciprocal(
    factory, storage, path: Path
) -> tuple[Principal, Principal, UUID, UUID]:
    """Two owners whose benchmarks each hold their fork of the other's v1 and their own
    private v2, with an Edit grant to the other; returns both principals and forks."""
    a = Principal(user_id=f"a-{uuid4().hex}", role=Role.CONTRIBUTOR)
    b = Principal(user_id=f"b-{uuid4().hex}", role=Role.CONTRIBUTOR)
    async with factory() as db:
        db.add_all(
            [
                User(user_id=p.user_id, role=p.role, email=f"{p.user_id}@example.com")
                for p in (a, b)
            ]
        )
        await db.flush()
        names, firsts = {}, {}
        for p in (a, b):
            names[p.user_id] = f"race{uuid4().hex[:8]}/{uuid4().hex}"
            bundle = write_bundle(path / p.user_id / "v1", name=names[p.user_id])
            v1 = (await ingest_bundle(db, storage, p, bundle, layered=True)).task
            v1.state = ReviewState.ACCEPTED
            firsts[p.user_id] = v1.task_id
        await db.flush()
        forks = {
            p.user_id: (await fork_for_user(db, storage, p, [firsts[other.user_id]]))
            .forks[0]
            .task_id
            for p, other in ((a, b), (b, a))
        }
        for p, other in ((a, b), (b, a)):
            root = write_bundle(path / p.user_id / "v2", name=names[p.user_id])
            dockerfile = root / "environment" / "Dockerfile"
            dockerfile.write_text(dockerfile.read_text() + "RUN true\n")
            v2 = (await ingest_bundle(db, storage, p, root, layered=True)).task
            v2.state = ReviewState.ACCEPTED
            v2.visibility = TaskVisibility.PRIVATE
            fork = await db.get(Task, forks[p.user_id])
            assert fork is not None
            benchmark = CustomBenchmark(
                owner_id=p.user_id,
                name="Reciprocal update race",
                domain_keys=["software_computing"],
                capability_keys=["coding_software_maintenance"],
                taxonomy_version="v1",
            )
            db.add(benchmark)
            await db.flush()
            db.add_all(
                [
                    CustomBenchmarkTask(
                        benchmark_id=benchmark.benchmark_id,
                        task_id=task.task_id,
                        task_digest=task.digest,
                        ordinal=ordinal,
                    )
                    for ordinal, task in enumerate((v2, fork))
                ]
                + [
                    CustomBenchmarkShare(
                        benchmark_id=benchmark.benchmark_id,
                        user_id=other.user_id,
                        granted_by=p.user_id,
                        can_edit=True,
                    )
                ]
            )
        await db.commit()
    return a, b, forks[a.user_id], forks[b.user_id]


async def test_two_owners_updating_forks_of_each_others_origins_both_commit(
    isolated_engine, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """Each update locks every benchmark it touches in one id order, so reciprocal Edit
    grants serialize the two updates instead of deadlocking them."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    a, b, fork_a, fork_b = await _seed_reciprocal(factory, bundle_storage, tmp_path)
    # Hold each update after its locks until the other arrives (at most a second), so
    # updates that take their benchmarks in steps reach repoint_members together.
    arrived, both = [], asyncio.Event()
    merge = fork_updates._merge

    async def held_merge(*args):
        """Wait briefly for the other update, then merge as usual."""
        arrived.append(1)
        if len(arrived) == 2:
            both.set()
        with suppress(TimeoutError):
            await asyncio.wait_for(both.wait(), 1)
        return await merge(*args)

    monkeypatch.setattr(fork_updates, "_merge", held_merge)
    async with factory() as first, factory() as second:

        async def update(session, principal: Principal, fork_id: UUID) -> int:
            """Update *fork_id* as *principal* and commit; returns the new version."""
            task = await apply_update(
                session, bundle_storage, principal, fork_id, to_version=2
            )
            await session.commit()
            return task.version

        try:
            versions = await asyncio.wait_for(
                asyncio.gather(update(first, a, fork_a), update(second, b, fork_b)),
                30,
            )
        finally:
            await first.rollback()
            await second.rollback()
    assert versions == [2, 2]


async def _seed_catch_up(factory, storage, path: Path) -> tuple[Principal, UUID]:
    """The editor's fork of an owner's v1, saved with the test.sh change the owner's v2
    makes and a wording of its own, so updating it records a catch-up; returns the
    editor and the fork's head."""
    owner = Principal(user_id=f"owner-{uuid4().hex}", role=Role.CONTRIBUTOR)
    editor = Principal(user_id=f"editor-{uuid4().hex}", role=Role.CONTRIBUTOR)
    name = f"race/{uuid4().hex}"
    fixed = (SHARED_TASK_BUNDLE_DIR / "tests/test.sh").read_text() + "true\n"
    async with factory() as db:
        db.add_all(
            [
                User(user_id=owner.user_id, role=owner.role),
                User(user_id=editor.user_id, role=editor.role),
            ]
        )
        await db.flush()
        v1 = (
            await ingest_bundle(
                db, storage, owner, write_bundle(path / "v1", name=name), layered=True
            )
        ).task
        v1.state = ReviewState.ACCEPTED
        await db.flush()
        fork = (await fork_for_user(db, storage, editor, [v1.task_id])).forks[0]
        root = write_bundle(path / "head", name=fork.qualified_name)
        (root / "tests/test.sh").write_text(fixed)
        (root / "instruction.md").write_text("The fork's own wording.\n")
        head = (await ingest_bundle(db, storage, editor, root, layered=True)).task
        root = write_bundle(path / "v2", name=name)
        (root / "tests/test.sh").write_text(fixed)
        v2 = (await ingest_bundle(db, storage, owner, root, layered=True)).task
        v2.state = ReviewState.ACCEPTED
        await db.commit()
        return editor, head.task_id


async def test_an_update_waiting_on_a_catch_up_reads_the_origin_it_now_follows(
    isolated_engine, bundle_storage, tmp_path: Path
) -> None:
    """The first Update records that the fork follows origin v2 while the second waits
    on the identity lock; the second then finds the fork current, not merging v1."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    editor, head_id = await _seed_catch_up(factory, bundle_storage, tmp_path)
    pending = None
    async with factory() as first, factory() as second, factory() as observer:
        try:
            caught = await apply_update(
                first, bundle_storage, editor, head_id, to_version=2
            )
            assert caught.task_id == head_id
            pid = await second.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(
                apply_update(second, bundle_storage, editor, head_id, to_version=2)
            )
            await _wait_locked(observer, pid, pending)
            await first.commit()
            with pytest.raises(ForkUpdateRefused, match="current with its origin"):
                await asyncio.wait_for(pending, 5)
            await second.rollback()
            rows = await observer.scalar(sa.select(sa.func.count(ForkCatchup.org)))
            assert rows == 1
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await second.rollback()
            await first.rollback()
