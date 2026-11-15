"""An update copies the newer origin version into an owned runnable copy, so it holds
the benchmark grant that lets it run that version, as forking does (#1841)."""

import asyncio
from contextlib import suppress
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_benchmark_sharing_authoring_locks import _wait_locked

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, Task, User
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.benchmark_sharing import grant_benchmark
from ge_api.services.bundles import ingest_bundle
from ge_api.services.fork_updates import ForkUpdateRefused, apply_update
from ge_api.services.forks import fork_for_user
from ge_api.testing import write_bundle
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
