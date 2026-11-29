"""A benchmark deletion against the Task QA dispatcher and launcher it races."""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.testing import ActivityEnvironment
from test_plugin_run_activities import (
    ADMIN,
    EXECUTION,
    FakeJobs,
    FakeSecrets,
    _deps,
)
from test_plugin_run_activities import sessions as sessions
from test_plugin_run_activities import store as store
from test_task_qa_activities import seed_conversation

from ge_api.db.tables.custom_benchmarks import CustomBenchmark
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services import benchmark_deletion
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.testing import HANG_GUARD_S, some_lock_waits
from ge_worker.task_qa import TaskQaActivities


# Kept in this folder: the worker suite is collected alone by the merge check, where
# no API test module is on the path (#2920's import of one failed that collection).
async def _some_lock_waits(observer, pending: asyncio.Task, holder: int) -> None:
    """Require a session waiting on a lock the paused backend `holder` holds."""
    for _ in range(200):
        waiting = await observer.scalar(
            sa.text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE :holder = ANY(pg_blocking_pids(pid))"
            ).bindparams(holder=holder)
        )
        await observer.rollback()
        if waiting:
            return
        if pending.done():
            break
        await asyncio.sleep(0.01)
    raise AssertionError("the deletion never waited on a PostgreSQL lock")


async def _queued_chat_on_a_benchmark(sessions, store) -> tuple[UUID, UUID]:
    """A chat asked for on the admin's benchmark that no dispatcher pass has seen."""
    session_id = await seed_conversation(sessions, store)
    async with sessions() as db, db.begin():
        benchmark = CustomBenchmark(
            owner_id=ADMIN,
            name="deleted under a chat",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        db.add(benchmark)
        await db.flush()
        row = await db.get(TaskQaSession, session_id)
        row.benchmark_id = benchmark.benchmark_id
        row.status, row.generation = "queued", 0
        return session_id, benchmark.benchmark_id


def _worker(sessions, store, tmp_path: Path, jobs: FakeJobs):  # noqa: ANN202
    """This deployment's chat activities and the Temporal client they start with."""
    client = SimpleNamespace(start_workflow=AsyncMock())
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, FakeSecrets()),
        client,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    return activities, client


async def _delete(
    sessions,
    benchmark_id: UUID,
    tmp_path: Path,
    after_generation_read: Callable[[], Awaitable[object]] | None = None,
) -> benchmark_deletion.BenchmarkDeletionResult:
    """Preview and confirm the deletion, running the hook once, after the statement
    that reads the chats' generations and before the commit."""
    async with sessions() as db:
        principal = await DatabasePrincipalRepository.read_principal(db, ADMIN)
        preview = await benchmark_deletion.preview_benchmark_deletion(
            db, principal, benchmark_id
        )
    async with sessions() as db:
        execute = db.execute
        hooks = [after_generation_read] if after_generation_read else []

        async def traced(statement, *args, **kwargs):  # noqa: ANN001, ANN202
            """Run the deletion's statement, then the hook if it is still waiting."""
            result = await execute(statement, *args, **kwargs)
            if hooks and "task_qa_sessions.generation" in str(statement):
                await hooks.pop()()
            return result

        db.execute = traced
        deletion = await benchmark_deletion.delete_benchmark(
            db,
            principal,
            benchmark_id,
            preview.preview_token,
            live_relay_store=None,
            data_root=tmp_path,
        )
        assert not hooks, "the deletion read no chat generation"
    return deletion


@pytest.mark.parametrize("dispatched", ["before", "during"])
async def test_no_chat_starts_on_a_deleted_benchmark_without_its_wake(
    sessions, store, tmp_path, dispatched
) -> None:
    """A generation the dispatcher commits before or during the deletion is in the
    wake list, or never starts."""
    session_id, benchmark_id = await _queued_chat_on_a_benchmark(sessions, store)
    activities, client = _worker(sessions, store, tmp_path, FakeJobs())

    async def dispatch() -> None:
        """One dispatcher pass, as its activity runs it."""
        await ActivityEnvironment().run(activities.dispatch)

    if dispatched == "before":
        await dispatch()
    deletion = await _delete(
        sessions,
        benchmark_id,
        tmp_path,
        dispatch if dispatched == "during" else None,
    )

    started = [call.kwargs["id"] for call in client.start_workflow.await_args_list]
    if dispatched == "before":
        assert started == [f"task-qa/{session_id}/1"]
    assert set(started) <= set(deletion.deleted_task_qa_workflow_ids)
    assert deletion.outcome == "deleted"
    async with sessions() as db:
        assert await db.get(TaskQaSession, session_id) is None


async def test_a_deletion_waiting_on_the_dispatcher_wakes_what_it_commits(
    sessions, store, tmp_path
) -> None:
    """The deletion waits for rows the dispatcher holds, both commit, and the wake
    list names the generation the dispatcher wrote."""
    session_id, benchmark_id = await _queued_chat_on_a_benchmark(sessions, store)
    activities, _client = _worker(sessions, store, tmp_path, FakeJobs())
    holder: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    def pausing_session() -> AsyncSession:
        """A session that holds the rows it reads until the test releases it."""
        db = sessions()
        scalars = db.scalars

        async def held(statement):  # noqa: ANN001, ANN202
            """Lock the dispatcher's rows, report the backend, then wait."""
            rows = await scalars(statement)
            holder.set_result(await db.scalar(sa.select(sa.func.pg_backend_pid())))
            await release.wait()
            return rows

        db.scalars = held
        return db

    activities.sessions = pausing_session
    dispatcher = asyncio.create_task(ActivityEnvironment().run(activities.dispatch))
    backend = await asyncio.wait_for(holder, HANG_GUARD_S)
    deletion = asyncio.create_task(_delete(sessions, benchmark_id, tmp_path))
    async with sessions() as observer:
        await some_lock_waits(observer, deletion, backend)
    release.set()
    dispatched, deleted = await asyncio.wait_for(
        asyncio.gather(dispatcher, deletion), HANG_GUARD_S
    )

    assert dispatched == 1
    assert deleted.deleted_task_qa_workflow_ids == [f"task-qa/{session_id}/1"]


async def test_a_launch_that_finds_its_chat_deleted_starts_no_container(
    sessions, store, tmp_path
) -> None:
    """A workflow started just before the deletion finds no row, so it runs nothing."""
    session_id, benchmark_id = await _queued_chat_on_a_benchmark(sessions, store)
    jobs = FakeJobs()
    activities, _client = _worker(sessions, store, tmp_path, jobs)
    await ActivityEnvironment().run(activities.dispatch)
    await _delete(sessions, benchmark_id, tmp_path)

    assert await activities.launch(str(session_id), 1) == ""
    assert jobs.runs == []


async def test_a_chat_deleted_while_its_container_starts_has_it_cancelled(
    sessions, store, tmp_path
) -> None:
    """A deletion landing after launch read the row cancels the container it starts."""
    session_id, benchmark_id = await _queued_chat_on_a_benchmark(sessions, store)

    class DeletedUnderIt(FakeJobs):
        """The runner, with the benchmark deleted while it starts the execution."""

        async def run(self, env, **kwargs):  # noqa: ANN001, ANN003, ANN202
            """Delete the benchmark, then start."""
            await _delete(sessions, benchmark_id, tmp_path)
            return await super().run(env, **kwargs)

    jobs = DeletedUnderIt()
    activities, _client = _worker(sessions, store, tmp_path, jobs)
    await ActivityEnvironment().run(activities.dispatch)

    with pytest.raises(NoResultFound):
        await ActivityEnvironment().run(activities.launch, str(session_id), 1)

    assert len(jobs.runs) == 1
    assert jobs.cancelled == [EXECUTION]
