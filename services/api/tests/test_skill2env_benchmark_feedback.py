"""Benchmark ownership and task-first locking against real PostgreSQL sessions."""

import asyncio
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import CustomBenchmarkTask, Task, User
from ge_api.services import private_versions
from ge_api.services.authoring import create_or_resume_draft, write_draft_file
from ge_api.services.bundles import ingest_bundle
from ge_api.services.custom_benchmarks import (
    BenchmarkFields,
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
    append_owned_tasks,
    archive_custom_benchmark,
    create_custom_benchmark,
)
from ge_api.testing import write_bundle
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="dev-admin", role=Role.ADMIN)
STRANGER = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)
FIELDS = BenchmarkFields(
    name="owned task append",
    description="",
    domain_keys=("software_computing",),
    capability_keys=("coding_software_maintenance",),
    environment_keys=(),
    tags=(),
)


@pytest.fixture
async def benchmark_tasks(session, users):
    """Seed one owner's benchmark and exact private tasks owned by two principals."""
    tasks = [
        Task(
            org=principal.user_id,
            name="private-" + uuid4().hex,
            version=1,
            digest="sha256:" + uuid4().hex + uuid4().hex,
            contributor_id=principal.user_id,
            title="Private task",
            visibility=TaskVisibility.PRIVATE,
        )
        for principal in (OWNER, ADMIN)
    ]
    session.add_all(tasks)
    await session.flush()
    benchmark = await create_custom_benchmark(session, OWNER, FIELDS)
    return benchmark, tasks


@pytest.mark.parametrize("actor", [OWNER, ADMIN], ids=["owner", "admin"])
@pytest.mark.parametrize(
    "task_owner", [0, 1], ids=["benchmark-owner-task", "admin-task"]
)
async def test_append_checks_benchmark_owner_even_when_admin_operates(
    session, benchmark_tasks, actor, task_owner
):
    """Admins can append the benchmark owner's exact tasks but cannot add their own."""
    benchmark, tasks = benchmark_tasks
    task = tasks[task_owner]
    if task_owner == 1:
        with pytest.raises(CustomBenchmarkInvalid, match="exact task versions"):
            await append_owned_tasks(
                session, actor, benchmark.benchmark_id, [(task.task_id, task.digest)]
            )
    else:
        for _ in range(2):
            await append_owned_tasks(
                session, actor, benchmark.benchmark_id, [(task.task_id, task.digest)]
            )
    rows = list(await session.scalars(sa.select(CustomBenchmarkTask)))
    assert [(row.task_id, row.task_digest, row.ordinal) for row in rows] == (
        [] if task_owner else [(task.task_id, task.digest, 0)]
    )


async def test_foreign_non_admin_cannot_append(session, benchmark_tasks):
    """Foreign benchmarks remain missing when the caller names an owner's task."""
    benchmark, tasks = benchmark_tasks
    with pytest.raises(CustomBenchmarkNotFound):
        await append_owned_tasks(
            session,
            STRANGER,
            benchmark.benchmark_id,
            [(tasks[0].task_id, tasks[0].digest)],
        )
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(CustomBenchmarkTask)
        )
        == 0
    )


@pytest.mark.parametrize("invalid", ["digest", "duplicate", "foreign", "missing"])
async def test_invalid_append_is_atomic(session, benchmark_tasks, invalid):
    """Every requested reference is validated before any membership is appended."""
    benchmark, tasks = benchmark_tasks
    good = tasks[0].task_id, tasks[0].digest
    bad = {
        "digest": (tasks[0].task_id, "sha256:" + "0" * 64),
        "duplicate": good,
        "foreign": (tasks[1].task_id, tasks[1].digest),
        "missing": (uuid4(), "sha256:" + "0" * 64),
    }[invalid]
    references = [bad] if invalid == "digest" else [good, bad]
    with pytest.raises(CustomBenchmarkInvalid):
        await append_owned_tasks(session, OWNER, benchmark.benchmark_id, references)
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(CustomBenchmarkTask)
        )
        == 0
    )


async def _seed_edited_member(factory, storage, tmp_path):
    """Commit a private task, edited draft, and benchmark for independent sessions."""
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=OWNER.role, display_name="Owner"))
        await seed.flush()
        task = (
            await ingest_bundle(
                seed,
                storage,
                OWNER,
                write_bundle(tmp_path / "task", name=f"{OWNER.user_id}/append-save"),
                layered=True,
            )
        ).task
        task.visibility = TaskVisibility.PRIVATE
        draft = await create_or_resume_draft(seed, storage, OWNER, task.task_id)
        draft = await write_draft_file(
            seed,
            storage,
            OWNER,
            draft.draft_id,
            "instruction.md",
            "An edit worth saving.\n",
            expected_revision=draft.current_revision_id,
        )
        # Upload and append are separate requests in production; one transaction would
        # mark the board before its commit projects scores, which lock_order refuses.
        await seed.commit()
        benchmark = await create_custom_benchmark(seed, OWNER, FIELDS)
        await append_owned_tasks(
            seed, OWNER, benchmark.benchmark_id, [(task.task_id, task.digest)]
        )
        await seed.commit()
    return task, draft, benchmark


async def _wait_for_blocker(observer, waiter_pid, blocker_pid):
    """Require PostgreSQL to report the specific blocking backend within two seconds."""
    async with asyncio.timeout(2):
        while True:
            blockers = await observer.scalar(
                sa.select(sa.func.pg_blocking_pids(waiter_pid))
            )
            if blocker_pid in blockers:
                return
            await asyncio.sleep(0.01)


async def test_idempotent_append_and_real_private_save_complete_without_deadlock(
    isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """A real save holds the task lock before an existing-member append starts."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    task, draft, benchmark = await _seed_edited_member(
        factory, bundle_storage, tmp_path
    )
    ready, proceed = asyncio.Event(), asyncio.Event()
    real_repoint = private_versions.repoint_members

    async def gated_repoint(session, owner_id, old, new, *, keep=()):
        """Pause after minting under the task lock, before taking benchmark locks."""
        ready.set()
        await proceed.wait()
        await real_repoint(session, owner_id, old, new, keep=keep)

    monkeypatch.setattr(private_versions, "repoint_members", gated_repoint)
    async with factory() as saving, factory() as appending, factory() as observer:
        await saving.execute(sa.text("SET LOCAL statement_timeout = '5s'"))
        await appending.execute(sa.text("SET LOCAL statement_timeout = '5s'"))
        saving_pid = await saving.scalar(sa.text("SELECT pg_backend_pid()"))
        appending_pid = await appending.scalar(sa.text("SELECT pg_backend_pid()"))

        async def save():
            """Save and commit the actual edited task and its repointed benchmark."""
            saved = await private_versions.save_private_version(
                saving,
                bundle_storage,
                OWNER,
                draft.draft_id,
                expected_revision_id=draft.current_revision_id,
            )
            await saving.commit()
            return saved

        async def append():
            """Append the exact original member and commit after acquiring its locks."""
            await append_owned_tasks(
                appending, OWNER, benchmark.benchmark_id, [(task.task_id, task.digest)]
            )
            await appending.commit()

        save_job = asyncio.create_task(save())
        append_job = None
        try:
            await asyncio.wait_for(ready.wait(), timeout=5)
            append_job = asyncio.create_task(append())
            await _wait_for_blocker(observer, appending_pid, saving_pid)
            proceed.set()
            outcomes = await asyncio.wait_for(
                asyncio.gather(save_job, append_job, return_exceptions=True), timeout=8
            )
            assert not [
                result for result in outcomes if isinstance(result, BaseException)
            ], outcomes
            saved = outcomes[0]
            assert saved.version == task.version + 1
        finally:
            proceed.set()
            pending = [job for job in (save_job, append_job) if job is not None]
            for job in pending:
                if not job.done():
                    job.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await saving.rollback()
            await appending.rollback()

    async with factory() as check:
        await append_owned_tasks(
            check, OWNER, benchmark.benchmark_id, [(task.task_id, task.digest)]
        )
        rows = list(
            await check.scalars(
                sa.select(CustomBenchmarkTask).order_by(CustomBenchmarkTask.ordinal)
            )
        )
        assert [(row.task_id, row.task_digest, row.ordinal) for row in rows] == [
            (saved.task_id, saved.digest, 0),
            (task.task_id, task.digest, 1),
        ]


async def test_append_refreshes_archive_state_after_waiting_for_task_lock(
    isolated_engine, bundle_storage, tmp_path
):
    """The final benchmark lock observes an archive committed after the initial read."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    task, _, benchmark = await _seed_edited_member(factory, bundle_storage, tmp_path)
    async with factory() as archiving, factory() as appending, factory() as observer:
        await archiving.execute(sa.text("SET LOCAL statement_timeout = '5s'"))
        await appending.execute(sa.text("SET LOCAL statement_timeout = '5s'"))
        await archiving.execute(
            sa.select(Task)
            .where(Task.task_id == task.task_id)
            .with_for_update(key_share=True)
        )
        archiving_pid = await archiving.scalar(sa.text("SELECT pg_backend_pid()"))
        appending_pid = await appending.scalar(sa.text("SELECT pg_backend_pid()"))
        append = asyncio.create_task(
            append_owned_tasks(
                appending, OWNER, benchmark.benchmark_id, [(task.task_id, task.digest)]
            )
        )
        try:
            await _wait_for_blocker(observer, appending_pid, archiving_pid)
            await archive_custom_benchmark(archiving, OWNER, benchmark.benchmark_id)
            await archiving.commit()
            with pytest.raises(CustomBenchmarkConflict, match="archived"):
                await asyncio.wait_for(append, timeout=5)
        finally:
            if not append.done():
                append.cancel()
            await asyncio.gather(append, return_exceptions=True)
            await archiving.rollback()
            await appending.rollback()
