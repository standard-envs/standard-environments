"""Control queue delivery, batching, and failure backoff for Search v2."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from temporalio import workflow
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    CancelledError,
    RetryState,
)

from ge_worker import search_v2 as search_v2_module
from ge_worker.workflows import search_v2 as module
from ge_worker.workflows.retry import ONE_ATTEMPT, RESTART_SAFE
from ge_worker.workflows.search_v2 import (
    BUILD_GAP,
    FAILED_BUILD_GAP,
    SearchV2IndexWorkflow,
)


def _activity_error(*, cancelled: bool = False) -> ActivityError:
    """Build a Temporal `ActivityError` matching failed or cancelled attempts."""
    cause: BaseException = (
        CancelledError("cancelled") if cancelled else RuntimeError("boom")
    )
    error = ActivityError(
        "activity failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="search_v2_build",
        activity_id="1",
        retry_state=RetryState.MAXIMUM_ATTEMPTS_REACHED,
    )
    error.__cause__ = cause
    return error


@pytest.mark.timeout(2, func_only=True)
async def test_burst_before_gap_shares_one_build_and_mid_build_asks_share_one_follow_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changes before the gap run one build; mid-build asks run one follow-up."""
    worker = SearchV2IndexWorkflow()
    sleeps: list[timedelta] = []
    started: list[tuple[str, object]] = []

    async def fake_sleep(delay: timedelta) -> None:
        """Simulate multiple asks arriving during the first batch window."""
        sleeps.append(delay)
        if len(sleeps) == 1:
            worker.ask()
            worker.ask()

    async def execute(name: str, **kwargs: object) -> None:
        """Deliver two new asks in the middle of the first activity."""
        started.append((name, kwargs["retry_policy"]))
        if len(started) == 1:
            worker.ask()
            worker.ask()

    info = Mock()
    info.is_continue_as_new_suggested.return_value = False
    monkeypatch.setattr(
        workflow, "patched", lambda patch: patch == module.BATCHED_BACKOFF_PATCH
    )
    monkeypatch.setattr(workflow, "info", lambda: info)
    monkeypatch.setattr(workflow, "sleep", fake_sleep)
    monkeypatch.setattr(workflow, "execute_activity", execute)
    worker.ask()
    await worker.run()
    assert sleeps == [BUILD_GAP, BUILD_GAP]
    assert started == [
        ("search_v2_build", ONE_ATTEMPT),
        ("search_v2_build", ONE_ATTEMPT),
    ]


@pytest.mark.timeout(2, func_only=True)
async def test_unpatched_history_replays_without_leading_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-flight pre-patch histories keep immediate RESTART_SAFE replay order."""
    worker = SearchV2IndexWorkflow()
    sleeps: list[timedelta] = []
    started: list[tuple[str, object]] = []

    async def fake_sleep(delay: timedelta) -> None:
        sleeps.append(delay)

    async def execute(name: str, **kwargs: object) -> None:
        started.append((name, kwargs["retry_policy"]))
        if len(started) == 1:
            worker.ask()

    info = Mock()
    info.is_continue_as_new_suggested.return_value = False
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: False)
    monkeypatch.setattr(workflow, "info", lambda: info)
    monkeypatch.setattr(workflow, "sleep", fake_sleep)
    monkeypatch.setattr(workflow, "execute_activity", execute)

    await worker.run()
    assert sleeps == []
    assert started == [
        ("search_v2_build", RESTART_SAFE),
        ("search_v2_build", RESTART_SAFE),
    ]


@pytest.mark.timeout(2, func_only=True)
async def test_build_activity_drains_without_rebuilding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-flight Search v2 activities exit cleanly without checking or publishing."""
    owed = AsyncMock(return_value=True)
    publish = AsyncMock()
    monkeypatch.setattr(search_v2_module, "search_v2_build_owed", owed, raising=False)
    monkeypatch.setattr(
        search_v2_module, "publish_and_announce", publish, raising=False
    )
    sessions = MagicMock()
    jobs = AsyncMock()
    activities = search_v2_module.SearchV2Activities(sessions, jobs, True)
    await activities.build()
    jobs.run_template.assert_not_awaited()
    assert not sessions.called
    owed.assert_not_awaited()
    publish.assert_not_awaited()


@pytest.mark.timeout(2, func_only=True)
async def test_failed_build_backs_off_then_uses_failed_gap_and_carries_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed passes use `wait_after_failure`, `FAILED_BUILD_GAP`, and carry count."""
    worker = SearchV2IndexWorkflow()
    sleeps: list[timedelta] = []
    waits: list[int] = []
    attempts = 0

    async def fake_sleep(delay: timedelta) -> None:
        sleeps.append(delay)

    async def fake_wait(failed: int, _asked: object) -> None:
        waits.append(failed)

    async def execute(_name: str, **_kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise _activity_error()

    info = Mock()
    info.is_continue_as_new_suggested.return_value = False
    monkeypatch.setattr(
        workflow, "patched", lambda patch: patch == module.BATCHED_BACKOFF_PATCH
    )
    monkeypatch.setattr(workflow, "info", lambda: info)
    monkeypatch.setattr(workflow, "sleep", fake_sleep)
    monkeypatch.setattr(module, "wait_after_failure", fake_wait)
    monkeypatch.setattr(workflow, "execute_activity", execute)

    await worker.run()
    assert attempts == 3
    assert waits == [1, 2]
    assert sleeps == [BUILD_GAP, FAILED_BUILD_GAP, FAILED_BUILD_GAP]


@pytest.mark.timeout(2, func_only=True)
async def test_cancelled_activity_propagates_and_continue_as_new_carries_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation exits immediately; suggested continue-as-new carries failures."""
    worker = SearchV2IndexWorkflow()
    info = Mock()
    info.is_continue_as_new_suggested.return_value = False

    async def fake_sleep(_delay: timedelta) -> None:
        pass

    async def cancelled_execute(_name: str, **_kwargs: object) -> None:
        raise _activity_error(cancelled=True)

    monkeypatch.setattr(
        workflow, "patched", lambda patch: patch == module.BATCHED_BACKOFF_PATCH
    )
    monkeypatch.setattr(workflow, "info", lambda: info)
    monkeypatch.setattr(workflow, "sleep", fake_sleep)
    monkeypatch.setattr(workflow, "execute_activity", cancelled_execute)
    with pytest.raises(ActivityError):
        await worker.run()

    continued: list[int] = []

    class _ContinueAsNew(BaseException):
        pass

    def fake_continue(failed: int) -> None:
        continued.append(failed)
        raise _ContinueAsNew()

    info.is_continue_as_new_suggested.return_value = True
    monkeypatch.setattr(workflow, "continue_as_new", fake_continue)
    with pytest.raises(_ContinueAsNew):
        await worker.run(failed_passes=3)
    assert continued == [3]


START = datetime(2026, 12, 30, tzinfo=UTC)
HANDLE = search_v2_module.BuildHandle(
    "projects/test/locations/us-east1/jobs/build/executions/build-abc", 5
)


def _dispatch(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, AsyncMock, AsyncMock]:
    """Enable the split pass and record commands against a fixed workflow clock."""
    info = Mock()
    info.is_continue_as_new_suggested.return_value = False
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)
    monkeypatch.setattr(workflow, "info", lambda: info)
    monkeypatch.setattr(workflow, "now", lambda: START)
    start, execute, sleep = Mock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(workflow, "start_activity", start)
    monkeypatch.setattr(workflow, "execute_activity", execute)
    monkeypatch.setattr(workflow, "sleep", sleep)
    return start, execute, sleep


def _result(value: search_v2_module.BuildHandle | None) -> asyncio.Future:
    """Return an already recorded activity result."""
    result = asyncio.get_running_loop().create_future()
    result.set_result(value)
    return result


@pytest.mark.timeout(2, func_only=True)
@pytest.mark.parametrize("signal", [True, False])
async def test_one_launch_per_pass_with_asks_and_unannounced_changes(
    monkeypatch: pytest.MonkeyPatch,
    signal: bool,
) -> None:
    """Either multiple signals or still-owed content leaves one later pass."""
    worker = SearchV2IndexWorkflow()
    start, execute, sleep = _dispatch(monkeypatch)
    start.side_effect = [_result(HANDLE), _result(None)]

    async def wait(*args: object, **kwargs: object) -> bool:
        """Signal only during a split wait so old single-pass code exits."""
        if args[0] == "search_v2_wait" and signal:
            worker.ask()
            worker.ask()
        return not signal

    execute.side_effect = wait
    await worker.run()
    assert start.call_count == 2
    for call in start.call_args_list:
        assert call.args == ("search_v2_build", True)
        assert call.kwargs["retry_policy"] == ONE_ATTEMPT
    assert [call.args for call in sleep.await_args_list] == [(BUILD_GAP,)] * 2
    assert execute.await_count == 1
    call = execute.await_args_list[0]
    assert call.args == ("search_v2_wait",)
    assert call.kwargs["args"] == [HANDLE, START.timestamp() + 28 * 60]
    assert call.kwargs["retry_policy"] == RESTART_SAFE
    assert call.kwargs["schedule_to_close_timeout"] == timedelta(minutes=30)


@pytest.mark.timeout(2, func_only=True)
async def test_cancellation_during_launch_recovers_handle_for_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancel while the POST is still outstanding, then let the response arrive."""
    worker = SearchV2IndexWorkflow()
    start, execute, _ = _dispatch(monkeypatch)
    started = asyncio.Event()
    response: asyncio.Future[search_v2_module.BuildHandle] = (
        asyncio.get_running_loop().create_future()
    )

    def launch(*args: object, **kwargs: object) -> asyncio.Future:
        """Hold the result until cancellation has reached the workflow."""
        started.set()
        return response

    start.side_effect = launch
    task = asyncio.create_task(worker.run())
    await asyncio.wait_for(started.wait(), 0.5)
    task.cancel()
    asyncio.get_running_loop().call_soon(response.set_result, HANDLE)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert execute.await_count == 1
    assert execute.await_args_list[0].args == ("search_v2_cancel", HANDLE.execution)


@pytest.mark.timeout(2, func_only=True)
async def test_wait_cancellation_and_expiry_cancel_but_terminal_failures_do_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled workflow exits, while failed passes back off before rechecking."""
    for kind in ("cancel", search_v2_module.EXPIRED, search_v2_module.BUILD_FAILED):
        worker = SearchV2IndexWorkflow()
        start, execute, sleep = _dispatch(monkeypatch)
        start.side_effect = [_result(HANDLE), _result(None)]
        backoff = AsyncMock()
        monkeypatch.setattr(module, "wait_after_failure", backoff)
        failure = _activity_error(cancelled=kind == "cancel")
        if kind != "cancel":
            failure.__cause__ = ApplicationError(kind, type=kind, non_retryable=True)
        execute.side_effect = [failure, None]
        if kind == "cancel":
            with pytest.raises(ActivityError):
                await worker.run()
            backoff.assert_not_awaited()
            assert start.call_count == 1
        else:
            await worker.run()
            assert start.call_count == 2
            assert sleep.await_args_list[-1].args == (FAILED_BUILD_GAP,)
            assert backoff.await_args_list[0].args[0] == 1
        assert execute.await_args_list[0].args == ("search_v2_wait",)
        cleanup = [call.args for call in execute.await_args_list[1:]]
        assert cleanup == (
            []
            if kind == search_v2_module.BUILD_FAILED
            else [("search_v2_cancel", HANDLE.execution)]
        )


@pytest.mark.timeout(2, func_only=True)
async def test_failed_revision_check_uses_normal_failure_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A known pre-launch failure needs no wait for a possible execution."""
    worker = SearchV2IndexWorkflow()
    start, execute, sleep = _dispatch(monkeypatch)
    failed: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    error = _activity_error()
    error.__cause__ = ApplicationError("revision failed", type="SearchV2CheckFailed")
    failed.set_exception(error)
    start.side_effect = [failed, _result(None)]
    backoff = AsyncMock()
    monkeypatch.setattr(module, "wait_after_failure", backoff)
    await worker.run()
    assert [call.args[0] for call in sleep.await_args_list] == [
        BUILD_GAP,
        FAILED_BUILD_GAP,
    ]
    assert backoff.await_args_list[0].args[0] == 1
    execute.assert_not_awaited()


@pytest.mark.timeout(2, func_only=True)
async def test_lost_launch_cannot_be_retried_by_a_new_ask_before_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lost result gets one grace window and no guessed execution cleanup."""
    worker = SearchV2IndexWorkflow()
    start, execute, sleep = _dispatch(monkeypatch)
    lost: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    lost.set_exception(_activity_error())
    start.side_effect = [lost, _result(None)]
    monkeypatch.setattr(module, "wait_after_failure", AsyncMock())
    monkeypatch.setattr(
        workflow,
        "now",
        Mock(
            side_effect=[
                START,
                START + timedelta(minutes=3),
                START,
            ]
        ),
    )
    sleep.side_effect = lambda _delay: worker.ask()
    await worker.run()
    assert [call.args[0] for call in sleep.await_args_list] == [
        BUILD_GAP,
        timedelta(minutes=25),
        FAILED_BUILD_GAP,
    ]
    assert start.call_count == 2
    execute.assert_not_awaited()
