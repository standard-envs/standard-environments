"""Benchmark authorization changes serialize with committed task authoring writes."""

import asyncio
from contextlib import suppress
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    DraftRevision,
    Task,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.authoring import (
    AuthoringConflict,
    AuthoringNotFound,
    create_or_resume_draft,
    write_draft_file,
)
from ge_api.services.benchmark_sharing import grant_benchmark, require_share_manager
from ge_api.services.bundles import ingest_bundle
from ge_api.services.custom_benchmarks import archive_custom_benchmark, set_member_order
from ge_api.services.private_versions import save_private_version
from ge_api.testing import write_bundle
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


async def _seed(factory, storage, path):
    """Commit a private task, edited draft and one benchmark Edit grant."""
    owner = Principal(user_id=f"owner-{uuid4().hex}", role=Role.CONTRIBUTOR)
    editor = Principal(user_id=f"editor-{uuid4().hex}", role=Role.CONTRIBUTOR)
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
        task = (
            await ingest_bundle(
                db,
                storage,
                owner,
                write_bundle(path, name=f"race/{uuid4().hex}"),
                layered=True,
            )
        ).task
        task.visibility = TaskVisibility.PRIVATE
        benchmark = CustomBenchmark(
            owner_id=owner.user_id,
            name="Concurrent edits",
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
        draft = await create_or_resume_draft(db, storage, owner, task.task_id)
        draft = await write_draft_file(
            db,
            storage,
            owner,
            draft.draft_id,
            "instruction.md",
            "Prepared edit before the race.\n",
            expected_revision=draft.current_revision_id,
        )
        await db.commit()
        return owner, editor, benchmark.benchmark_id, task.task_id, draft


async def _change(db, owner, editor, benchmark_id, task_id, change):
    """Use the same benchmark locks as grant, archive and member-removal routes."""
    if change == "revoke":
        await require_share_manager(db, owner, benchmark_id)
        await db.execute(
            sa.delete(CustomBenchmarkShare).where(
                CustomBenchmarkShare.benchmark_id == benchmark_id,
                CustomBenchmarkShare.user_id == editor.user_id,
            )
        )
    elif change == "downgrade":
        await grant_benchmark(
            db, owner, benchmark_id, f"{editor.user_id}@example.com", False
        )
    elif change == "archive":
        await archive_custom_benchmark(db, owner, benchmark_id)
    else:
        await set_member_order(db, owner, benchmark_id, [], [task_id])


async def _write(db, storage, editor, draft, operation):
    """Perform a file edit or mint a private version inside the caller's transaction."""
    if operation == "resume":
        return await create_or_resume_draft(db, storage, editor, draft.base_task_id)
    if operation == "save":
        return await save_private_version(
            db,
            storage,
            editor,
            draft.draft_id,
            expected_revision_id=draft.current_revision_id,
        )
    return await write_draft_file(
        db,
        storage,
        editor,
        draft.draft_id,
        "instruction.md",
        "This write must serialize with benchmark access.\n",
        expected_revision=draft.current_revision_id,
    )


# Review (Codex, Devin, Greptile, Custom Code Review #2319) invalid:
# PostgreSQL emits no lock-wait event; `_wait_locked` is the repo's 2 s bounded
# helper asserting `wait_event_type = 'Lock'` in `pg_stat_activity`, and
# `runtime_source` in `scripts/polling_guard/common.py` excludes `tests/`.
async def _wait_locked(observer, pid, pending):
    """Require an actual PostgreSQL lock wait rather than a scheduling delay."""
    for _ in range(200):
        waiting = await observer.scalar(
            sa.text(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid=:pid"
            ).bindparams(pid=pid)
        )
        if waiting == "Lock":
            return
        if pending.done():
            break
        await asyncio.sleep(0.01)
    raise AssertionError("competing transaction did not wait on a PostgreSQL lock")


@pytest.mark.parametrize("change", ["revoke", "downgrade", "archive", "remove"])
@pytest.mark.parametrize("operation", ["write", "save", "resume"])
@pytest.mark.parametrize("writer_first", [False, True])
async def test_benchmark_access_changes_serialize_with_authoring(
    isolated_engine, bundle_storage, tmp_path, change, operation, writer_first
):
    """Access changes precede authorization or wait until the write commits."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner, editor, benchmark_id, task_id, draft = await _seed(
        factory, bundle_storage, tmp_path / "bundle"
    )
    pending = None
    async with factory() as changer, factory() as writer, factory() as observer:
        try:
            if writer_first:
                result = await _write(writer, bundle_storage, editor, draft, operation)
                current_id = result.task_id if operation == "save" else task_id
                pid = await changer.scalar(sa.text("SELECT pg_backend_pid()"))
                pending = asyncio.create_task(
                    _change(changer, owner, editor, benchmark_id, current_id, change)
                )
                await _wait_locked(observer, pid, pending)
                await writer.commit()
                await asyncio.wait_for(pending, 5)
                await changer.commit()
            else:
                await _change(changer, owner, editor, benchmark_id, task_id, change)
                pid = await writer.scalar(sa.text("SELECT pg_backend_pid()"))
                pending = asyncio.create_task(
                    _write(writer, bundle_storage, editor, draft, operation)
                )
                await _wait_locked(observer, pid, pending)
                await changer.commit()
                with pytest.raises((AuthoringNotFound, AuthoringConflict)):
                    await asyncio.wait_for(pending, 5)
                await writer.rollback()
                assert (
                    await observer.scalar(
                        sa.select(sa.func.count())
                        .select_from(DraftRevision)
                        .where(DraftRevision.draft_id == draft.draft_id)
                    )
                    == 2
                )
                assert (
                    await observer.scalar(
                        sa.select(sa.func.count())
                        .select_from(Task)
                        .where(Task.contributor_id == owner.user_id)
                    )
                    == 1
                )
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await writer.rollback()
            await changer.rollback()


@pytest.mark.parametrize("operation", ["write", "save", "resume"])
async def test_benchmark_waiting_writer_allows_launch_task_foreign_key(
    isolated_engine, bundle_storage, tmp_path, operation
):
    """A waiting editor permits the benchmark holder to insert a task foreign key."""
    from test_custom_benchmark_rounds_api import _group

    from ge_api.services.custom_benchmarks import load_owned

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner, editor, benchmark_id, task_id, draft = await _seed(
        factory, bundle_storage, tmp_path / "bundle"
    )
    pending = None
    async with factory() as launcher, factory() as writer, factory() as observer:
        try:
            benchmark = await load_owned(launcher, owner, benchmark_id, for_share=True)
            task = await launcher.get(Task, task_id)
            pid = await writer.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(
                _write(writer, bundle_storage, editor, draft, operation)
            )
            await _wait_locked(observer, pid, pending)
            await launcher.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
            group = await _group(
                launcher, benchmark, [task], submitted_by=owner.user_id
            )
            await launcher.commit()
            await asyncio.wait_for(pending, 5)
            await writer.commit()
            assert group.group_id is not None
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await writer.rollback()
            await launcher.rollback()


@pytest.mark.parametrize("operation", ["write", "save", "resume"])
async def test_task_deletion_identity_precedes_editor_row_locks(
    isolated_engine, bundle_storage, tmp_path, operation
):
    """Deletion completes its row locks while the editor waits on identity."""
    from ge_api.services.bundles import lock_task_identity
    from ge_api.services.task_deletion import lock_versions

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner, editor, benchmark_id, task_id, draft = await _seed(
        factory, bundle_storage, tmp_path / "bundle"
    )
    pending = None
    async with factory() as deleting, factory() as writer, factory() as observer:
        try:
            task = await deleting.get(Task, task_id)
            await lock_task_identity(deleting, task.org, task.name)
            await deleting.execute(
                sa.select(CustomBenchmark)
                .where(CustomBenchmark.benchmark_id == benchmark_id)
                .with_for_update()
            )
            pid = await writer.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(
                _write(writer, bundle_storage, editor, draft, operation)
            )
            await _wait_locked(observer, pid, pending)
            await deleting.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
            await lock_versions(deleting, [(task.org, task.name, task_id)])
            await deleting.commit()
            await asyncio.wait_for(pending, 5)
            await writer.commit()
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await writer.rollback()
            await deleting.rollback()
