"""Fork execution admission serializes with changes to benchmark authority."""

import asyncio
from contextlib import suppress
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_benchmark_sharing_authoring_locks import _change, _seed, _wait_locked

from ge_api.db.tables import CustomBenchmark, Task
from ge_api.services.bundles import lock_task_identity
from ge_api.services.forks import ForkSourceMissing, fork_for_user
from ge_api.services.task_deletion import lock_versions


@pytest.mark.parametrize("change", ["revoke", "downgrade", "archive", "remove"])
@pytest.mark.parametrize("fork_first", [False, True])
async def test_benchmark_authority_change_serializes_with_fork(
    isolated_engine, bundle_storage, tmp_path, change, fork_first
):
    """Forks commit before an access change, or observe it and create no copy."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner, editor, benchmark_id, task_id, _ = await _seed(
        factory, bundle_storage, tmp_path / "source"
    )
    pending = None
    async with factory() as changer, factory() as forker, factory() as observer:
        try:
            if fork_first:
                await fork_for_user(forker, bundle_storage, editor, [task_id])
                pid = await changer.scalar(sa.text("SELECT pg_backend_pid()"))
                pending = asyncio.create_task(
                    _change(changer, owner, editor, benchmark_id, task_id, change)
                )
                await _wait_locked(observer, pid, pending)
                await forker.commit()
                await asyncio.wait_for(pending, 5)
                await changer.commit()
            else:
                await _change(changer, owner, editor, benchmark_id, task_id, change)
                pid = await forker.scalar(sa.text("SELECT pg_backend_pid()"))
                pending = asyncio.create_task(
                    fork_for_user(forker, bundle_storage, editor, [task_id])
                )
                await _wait_locked(observer, pid, pending)
                await changer.commit()
                with pytest.raises(ForkSourceMissing):
                    await asyncio.wait_for(pending, 5)
                await forker.rollback()
                assert (
                    await observer.scalar(
                        sa.select(sa.func.count())
                        .select_from(Task)
                        .where(Task.contributor_id == editor.user_id)
                    )
                    == 0
                )
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await forker.rollback()
            await changer.rollback()


async def test_fork_waits_on_identity_before_deletion_row_locks(
    isolated_engine, bundle_storage, tmp_path
):
    """Deletion can lock source rows while a concurrent fork waits on identity."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner, editor, benchmark_id, task_id, _ = await _seed(
        factory, bundle_storage, tmp_path / "source"
    )
    pending = None
    async with factory() as deleting, factory() as forker, factory() as observer:
        try:
            task = await deleting.get(Task, task_id)
            await lock_task_identity(deleting, task.org, task.name)
            await deleting.execute(
                sa.select(CustomBenchmark)
                .where(CustomBenchmark.benchmark_id == benchmark_id)
                .with_for_update()
            )
            pid = await forker.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(
                fork_for_user(forker, bundle_storage, editor, [task_id])
            )
            await _wait_locked(observer, pid, pending)
            await deleting.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
            await lock_versions(deleting, [(task.org, task.name, task_id)])
            await deleting.commit()
            result = await asyncio.wait_for(pending, 5)
            assert len(result.forks) == 1
            await forker.commit()
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await forker.rollback()
            await deleting.rollback()


def _independent_seed_orgs(monkeypatch):
    """Give independent task owners distinct fixture organizations."""
    import test_benchmark_sharing_authoring_locks as fixtures

    original = fixtures.write_bundle

    def write(path, *, name):
        """Write this fixture under a fresh organization."""
        return original(path, name=f"race-{uuid4().hex}/{name.split('/')[-1]}")

    monkeypatch.setattr(fixtures, "write_bundle", write)


async def test_overlapping_bulk_forks_wait_then_refuse_stale_destination_names(
    isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """Overlapping batches serialize their identities and never overwrite a winner."""
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
    from ge_api.services.forks import ForkRefused

    _independent_seed_orgs(monkeypatch)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner, editor, first_benchmark, first_task, _ = await _seed(
        factory, bundle_storage, tmp_path / "first"
    )
    second_owner, _, second_benchmark, second_task, _ = await _seed(
        factory, bundle_storage, tmp_path / "second"
    )
    async with factory() as setup:
        setup.add(
            CustomBenchmarkShare(
                benchmark_id=second_benchmark,
                user_id=editor.user_id,
                granted_by=second_owner.user_id,
                can_edit=True,
            )
        )
        await setup.commit()
    pending = None
    async with factory() as first, factory() as second, factory() as observer:
        try:
            winner = await fork_for_user(
                first, bundle_storage, editor, [first_task, second_task]
            )
            pid = await second.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(
                fork_for_user(second, bundle_storage, editor, [second_task, first_task])
            )
            await _wait_locked(observer, pid, pending)
            await first.commit()
            with pytest.raises(ForkRefused, match="already exists"):
                await asyncio.wait_for(pending, 5)
            await second.rollback()
            assert len(winner.forks) == 2
            assert (
                await observer.scalar(
                    sa.select(sa.func.count())
                    .select_from(Task)
                    .where(Task.contributor_id == editor.user_id)
                )
                == 2
            )
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await second.rollback()
            await first.rollback()


async def test_mutual_benchmark_forks_lock_source_target_union_without_deadlock(
    isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """Opposite source/target benchmarks serialize even when source tasks differ."""
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare

    _independent_seed_orgs(monkeypatch)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    left, _, left_benchmark, left_task, _ = await _seed(
        factory, bundle_storage, tmp_path / "left"
    )
    right, _, right_benchmark, right_task, _ = await _seed(
        factory, bundle_storage, tmp_path / "right"
    )
    async with factory() as setup:
        setup.add_all(
            [
                CustomBenchmarkShare(
                    benchmark_id=left_benchmark,
                    user_id=right.user_id,
                    granted_by=left.user_id,
                    can_edit=True,
                ),
                CustomBenchmarkShare(
                    benchmark_id=right_benchmark,
                    user_id=left.user_id,
                    granted_by=right.user_id,
                    can_edit=True,
                ),
            ]
        )
        await setup.commit()
    pending = None
    async with factory() as first, factory() as second, factory() as observer:
        try:
            first_result = await fork_for_user(
                first, bundle_storage, left, [right_task], benchmark_id=left_benchmark
            )
            pid = await second.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(
                fork_for_user(
                    second,
                    bundle_storage,
                    right,
                    [left_task],
                    benchmark_id=right_benchmark,
                )
            )
            await _wait_locked(observer, pid, pending)
            await first.commit()
            second_result = await asyncio.wait_for(pending, 5)
            await second.commit()
            assert len(first_result.forks) == len(second_result.forks) == 1
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await second.rollback()
            await first.rollback()
