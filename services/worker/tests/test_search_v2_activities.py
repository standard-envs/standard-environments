"""Search v2 dispatch, execution wakes and publication checks."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from time import time
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.exceptions import ApplicationError

from ge_api.db.tables import SearchV2IndexVersion
from ge_api.services import search_v2_build as build
from ge_api.services.worker_wakes import WorkerWakes
from ge_core.adapters.cloud_run_jobs import CloudRunJobs, ExecutionState, ExecutionView
from ge_worker import search_v2 as module
from ge_worker.activities import PLUGIN_RUNS
from ge_worker.batch_events import EventConsumer, Received, run_events

NAME = "projects/test/locations/us-east1/jobs/build/executions/build-abc"
SUBJECT = f"search-v2:execution:{NAME}"


def _sessions(published: int | None, content: int) -> MagicMock:
    """Provide a compatible publication and independent live content revision."""
    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    session.scalar.return_value = (
        SearchV2IndexVersion(
            manifest_digest="sha256:" + "a" * 64,
            artifact_digest="sha256:" + "b" * 64,
            schema_version=build.SEARCH_V2_SCHEMA_VERSION,
            normalizer_version=build.SEARCH_V2_NORMALIZER_VERSION,
            taxonomy_version=build._taxonomy_version(),
            content_generation=published,
            access_generation=1,
            benchmark_count=0,
            task_count=0,
            membership_count=0,
            unpacked_bytes=1024,
            built_at=datetime(2026, 12, 30, tzinfo=UTC),
        )
        if published is not None
        else None
    )
    session.execute.return_value = Mock()
    session.execute.return_value.one.return_value = (content, 7)
    return MagicMock(return_value=session)


async def test_launch_closes_the_session_and_captures_the_prelaunch_target() -> None:
    """An owed pass releases the session before the POST and pins the target."""
    jobs = Mock(spec=CloudRunJobs)
    sessions = _sessions(4, 5)
    activities = module.SearchV2Activities(sessions, jobs, True)

    async def launch() -> str:
        """A catalog write races the provider response."""
        assert sessions.return_value.__aexit__.await_count == 1
        sessions.return_value.execute.return_value.one.return_value = (6, 7)
        return NAME

    jobs.run_template.side_effect = launch
    assert await activities.build() is None
    handle = await activities.build(True)
    assert handle is not None
    assert (handle.execution, handle.target_content_generation) == (NAME, 5)
    assert sessions.return_value.execute.await_count == 1
    activities.enabled = False
    assert await activities.build(True) is None
    assert sessions.call_count == 1
    current = module.SearchV2Activities(_sessions(5, 5), jobs, True)
    assert await current.build(True) is None
    jobs.run_template.assert_awaited_once_with()


async def test_revision_failure_is_known_to_precede_the_post() -> None:
    """A failed revision check cannot have started a remote job."""
    jobs = Mock(spec=CloudRunJobs)
    sessions = _sessions(4, 5)
    sessions.return_value.execute.side_effect = RuntimeError("lost connection")
    activities = module.SearchV2Activities(sessions, jobs, True)
    with pytest.raises((ApplicationError, RuntimeError)) as failure:
        await activities.build(True)
    assert isinstance(failure.value, ApplicationError)
    assert failure.value.type == "SearchV2CheckFailed"
    jobs.run_template.assert_not_awaited()


@pytest.mark.timeout(2, func_only=True)
async def test_wait_preserves_racing_notice_and_reconnect_after_opt_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An event during a read survives, a disconnect alone causes no extra GET."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(module, "worker_wakes", wakes)
    jobs = Mock(spec=CloudRunJobs)
    sessions = _sessions(5, 6)
    activities = module.SearchV2Activities(sessions, jobs, False)

    async def get(name: str) -> ExecutionView:
        """Simulate a notice, then a lost listener, then terminal success."""
        assert name == NAME
        if jobs.get.await_count == 1:
            wakes.receive(None, 0, "ge_worker_queues", SUBJECT)
            return ExecutionView(NAME, ExecutionState.RUNNING)
        if jobs.get.await_count == 2:
            wakes.disconnect()
            asyncio.get_running_loop().call_soon(wakes.resync)
            return ExecutionView(NAME, ExecutionState.RUNNING)
        assert wakes.available
        return ExecutionView(NAME, ExecutionState.SUCCEEDED)

    jobs.get.side_effect = get
    handle = module.BuildHandle(NAME, 5)
    assert await activities.wait(handle, time() + 60)
    assert jobs.get.await_count == 3
    assert sessions.return_value.scalar.await_count == 1
    jobs.run_template.assert_not_awaited()
    jobs.cancel.assert_not_awaited()


@pytest.mark.timeout(2, func_only=True)
async def test_wait_recovers_by_handle_after_worker_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Losing a waiter causes neither remote cancellation nor resubmission."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(module, "worker_wakes", wakes)
    jobs = Mock(spec=CloudRunJobs)
    activities = module.SearchV2Activities(_sessions(6, 6), jobs, True)
    handle = module.BuildHandle(NAME, 5)
    started = asyncio.Event()

    async def get(name: str) -> ExecutionView:
        """The execution ends while the first waiter is down."""
        started.set()
        state = (
            ExecutionState.RUNNING
            if jobs.get.await_count == 1
            else ExecutionState.SUCCEEDED
        )
        return ExecutionView(name, state)

    jobs.get.side_effect = get
    deadline = time() + 60
    waiter = asyncio.create_task(activities.wait(handle, deadline))
    try:
        await asyncio.wait_for(started.wait(), timeout=0.5)
        wakes.receive(None, 0, "ge_worker_queues", SUBJECT + "-other")
        resumed = asyncio.Event()
        asyncio.get_running_loop().call_soon(resumed.set)
        await resumed.wait()
        assert jobs.get.await_count == 1
    finally:
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    assert not await activities.wait(handle, deadline)
    assert jobs.get.await_count == 2
    jobs.run_template.assert_not_awaited()
    jobs.cancel.assert_not_awaited()
    await activities.cancel(NAME)
    jobs.cancel.assert_awaited_once_with(NAME)


@pytest.mark.timeout(2, func_only=True)
async def test_final_read_requires_success_and_target_coverage() -> None:
    """At the cutoff, inspect exactly once even when LISTEN is unavailable."""
    jobs = Mock(spec=CloudRunJobs)
    handle = module.BuildHandle(NAME, 5)
    for state, published, error in (
        (ExecutionState.RUNNING, 5, module.EXPIRED),
        (None, 5, module.EXPIRED),
        (ExecutionState.FAILED, 5, module.BUILD_FAILED),
        (ExecutionState.CANCELLED, 5, module.BUILD_FAILED),
        (ExecutionState.SUCCEEDED, None, module.BUILD_FAILED),
        (ExecutionState.SUCCEEDED, 4, module.BUILD_FAILED),
    ):
        jobs.get.reset_mock()
        jobs.get.return_value = ExecutionView(NAME, state) if state else None
        activities = module.SearchV2Activities(_sessions(published, 5), jobs, True)
        with pytest.raises(ApplicationError) as failure:
            await activities.wait(handle, 0)
        assert failure.value.non_retryable and failure.value.type == error
        jobs.get.assert_awaited_once_with(NAME)
    jobs.get.reset_mock()
    assert not await module.SearchV2Activities(_sessions(5, 5), jobs, False).wait(
        handle, 0
    )
    jobs.get.assert_awaited_once_with(NAME)


@pytest.mark.timeout(2, func_only=True)
async def test_missing_notice_has_one_final_get_at_absolute_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No notice during a running execution leaves just attachment and cutoff reads."""
    jobs = Mock(spec=CloudRunJobs)
    jobs.get.side_effect = [
        ExecutionView(NAME, ExecutionState.RUNNING),
        ExecutionView(NAME, ExecutionState.SUCCEEDED),
    ]
    clock = Mock()
    clock.get_running_loop.return_value.time.return_value = 200.0

    def expire(cutoff: float) -> asyncio.Timeout:
        """Advance to the single remaining deadline as the event wait starts."""
        assert cutoff == 210.0
        clock.get_running_loop.return_value.time.return_value = cutoff
        return asyncio.timeout(0)

    clock.timeout_at.side_effect = expire
    monkeypatch.setattr(module, "asyncio", clock)
    monkeypatch.setattr(module, "time", lambda: 1000.0)
    activities = module.SearchV2Activities(_sessions(5, 5), jobs, True)
    assert not await activities.wait(module.BuildHandle(NAME, 5), 1010.0)
    assert jobs.get.await_count == 2
    clock.timeout_at.assert_called_once_with(210.0)


async def test_search_execution_notifies_once_before_ack_and_keeps_plugin_looks() -> (
    None
):
    """A mixed delivery commits one exact Search hint alongside the plugin looks."""
    jobs = CloudRunJobs(
        project="general-envs-poc-20260824", region="us-east1", job="ge-search-v2-build"
    )
    route = run_events(jobs)
    fixture = Path(__file__).parent / "data/run_events/cloudrun-ge-plugin-run-ok.json"
    plugin = Received("plugin", {}, fixture.read_bytes())
    search = plugin.data.replace(b"ge-plugin-run", b"ge-search-v2-build")
    batch = [
        plugin,
        Received("build", {}, search),
        Received("again", {}, search),
        Received("other", {}, search.replace(b"us-east1", b"us-west1")),
        Received("bad", {}, search.replace(b"-8kjlc", b"/invalid")),
    ]
    session = AsyncMock()
    analysis = uuid4()
    session.scalars.side_effect = [[analysis], [], []]
    sub, wake = AsyncMock(), AsyncMock()
    sessions = MagicMock()
    sessions.return_value.__aenter__.return_value = session
    consumer = EventConsumer(sessions, "prod", wake, [])
    pending = []

    async def commit() -> None:
        """Inspect the staged notices at commit, before the batch is acknowledged."""
        sub.ack.assert_not_awaited()
        for call in session.execute.await_args_list:
            expression = call.args[0].selected_columns[0]
            assert expression.name == "pg_notify"
            pending.append(tuple(arg.value for arg in expression.clauses))

    session.commit.side_effect = commit
    await consumer.handle(route, sub, batch)
    assert pending == [
        (
            "ge_worker_queues",
            "search-v2:execution:projects/general-envs-poc-20260824/"
            "locations/us-east1/jobs/ge-search-v2-build/executions/ge-search-v2-build-8kjlc",
        )
    ]
    ids = [message.ack_id for message in batch]
    sub.ack.assert_awaited_once_with(ids)
    wake.assert_awaited_once_with([analysis], PLUGIN_RUNS)
    session.scalars.side_effect = [[], [], []]
    session.commit.side_effect = RuntimeError("commit failed")
    retry = AsyncMock()
    with pytest.raises(RuntimeError, match="commit failed"):
        await consumer.handle(route, retry, batch)
    retry.nack.assert_awaited_once_with(ids)
    retry.ack.assert_not_awaited()
