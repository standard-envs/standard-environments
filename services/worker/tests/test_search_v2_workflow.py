"""Control queue delivery, batching, and failure backoff for Search v2."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from temporalio import workflow
from temporalio.exceptions import ActivityError, CancelledError, RetryState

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
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-flight Search v2 activities exit cleanly without checking or publishing."""
    owed = AsyncMock(return_value=True)
    publish = AsyncMock()
    monkeypatch.setattr(search_v2_module, "search_v2_build_owed", owed, raising=False)
    monkeypatch.setattr(
        search_v2_module, "publish_and_announce", publish, raising=False
    )
    sessions = MagicMock()
    storage = Mock()
    activities = search_v2_module.SearchV2Activities(sessions, storage, tmp_path)
    await activities.build()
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
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)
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

    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)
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
