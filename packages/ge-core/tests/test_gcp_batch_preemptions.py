"""Parsing Google Cloud Batch task status events into Spot preemption slices."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core.exceptions import NotFound
from google.cloud import batch_v1

from ge_core.gcp_batch.client import (
    PREEMPTION_EXIT_CODE,
    GoogleBatchClient,
    PreemptedSlice,
    TaskPreemptions,
    parse_task_preemptions,
)

GROUP = "projects/proj/locations/us-east1/jobs/ge-1-agent/taskGroups/group0"
T0 = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def _ev(
    minutes: int,
    *,
    description: str = "",
    exit_code: int = 0,
    task_state: batch_v1.TaskStatus.State | None = None,
) -> batch_v1.StatusEvent:
    """One synthetic Batch status event offset *minutes* from `T0`."""
    kwargs: dict[str, Any] = {
        "description": description,
        "event_time": T0 + timedelta(minutes=minutes),
    }
    if exit_code:
        kwargs["task_execution"] = batch_v1.TaskExecution(exit_code=exit_code)
    if task_state is not None:
        kwargs["task_state"] = task_state
    return batch_v1.StatusEvent(**kwargs)


def _client(task: Any) -> GoogleBatchClient:
    """A client whose `get_task` returns *task* or raises it."""

    def get_task(name: str) -> batch_v1.Task:
        """Return *task* for task 0 of `GROUP`."""
        assert name == f"{GROUP}/tasks/0"
        if isinstance(task, Exception):
            raise task
        return task

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    client._client = SimpleNamespace(get_task=get_task)  # type: ignore[assignment]
    return client


def test_single_succeeded_run_reports_no_preemption() -> None:
    """A run with no exit 50001 leaves `final_running_at` unset so boot time wins."""
    events = [
        _ev(0, description="Task state is updated from PENDING to ASSIGNED"),
        _ev(1, description="Task state is updated from ASSIGNED to RUNNING"),
        _ev(5, description="Task state is updated from RUNNING to SUCCEEDED"),
    ]
    assert parse_task_preemptions(events) == TaskPreemptions()


def test_preempted_slice_then_succeeded_retry_splits_windows() -> None:
    """An earlier exit 50001 is recorded as a slice; the retry gets its own start."""
    events = [
        _ev(0, description="Task state is updated from PENDING to ASSIGNED"),
        _ev(1, description="Task state is updated from ASSIGNED to RUNNING"),
        _ev(
            6,
            description="Task failed with exit code 50001",
            exit_code=PREEMPTION_EXIT_CODE,
        ),
        _ev(8, description="Task state is updated from PENDING to ASSIGNED"),
        _ev(9, description="Task state is updated from ASSIGNED to RUNNING"),
        _ev(15, description="Task state is updated from RUNNING to SUCCEEDED"),
    ]
    assert parse_task_preemptions(events) == TaskPreemptions(
        preempted_slices=(
            PreemptedSlice(T0 + timedelta(minutes=1), T0 + timedelta(minutes=6)),
        ),
        final_preempted=False,
        final_running_at=T0 + timedelta(minutes=9),
    )


def test_exhausted_spot_retries_mark_final_slice_preempted() -> None:
    """Three exit 50001 executions yield two prior slices and a preempted final."""
    events = [
        _ev(1, description="to RUNNING"),
        _ev(5, description="preempted", exit_code=PREEMPTION_EXIT_CODE),
        _ev(7, description="to ASSIGNED"),
        _ev(8, description="to RUNNING"),
        _ev(12, description="preempted", exit_code=PREEMPTION_EXIT_CODE),
        _ev(14, description="to ASSIGNED"),
        _ev(15, description="to RUNNING"),
        _ev(19, description="preempted", exit_code=PREEMPTION_EXIT_CODE),
    ]
    assert parse_task_preemptions(events) == TaskPreemptions(
        preempted_slices=(
            PreemptedSlice(T0 + timedelta(minutes=1), T0 + timedelta(minutes=5)),
            PreemptedSlice(T0 + timedelta(minutes=8), T0 + timedelta(minutes=12)),
        ),
        final_preempted=True,
        final_running_at=T0 + timedelta(minutes=15),
    )


def test_preempted_before_running_and_duplicate_exit_events() -> None:
    """Pre-RUNNING preemption uses `running_at=None`; duplicate 50001 collapses."""
    events = [
        _ev(0, description="to ASSIGNED"),
        _ev(1, description="preempted", exit_code=PREEMPTION_EXIT_CODE),
        _ev(1, description="duplicate summary", exit_code=PREEMPTION_EXIT_CODE),
        _ev(3, description="to ASSIGNED"),
        _ev(4, description="to RUNNING"),
        _ev(10, description="to SUCCEEDED"),
    ]
    assert parse_task_preemptions(events) == TaskPreemptions(
        preempted_slices=(PreemptedSlice(None, T0 + timedelta(minutes=1)),),
        final_preempted=False,
        final_running_at=T0 + timedelta(minutes=4),
    )


def test_non_50001_exit_after_preemption_clears_final_preempted() -> None:
    """A retry that later fails with exit 1 leaves only the first slice preempted."""
    events = [
        _ev(1, description="to RUNNING"),
        _ev(4, description="preempted", exit_code=PREEMPTION_EXIT_CODE),
        _ev(6, description="to ASSIGNED"),
        _ev(7, description="to RUNNING"),
        _ev(9, description="failed", exit_code=1),
    ]
    assert parse_task_preemptions(events) == TaskPreemptions(
        preempted_slices=(
            PreemptedSlice(T0 + timedelta(minutes=1), T0 + timedelta(minutes=4)),
        ),
        final_preempted=False,
        final_running_at=T0 + timedelta(minutes=7),
    )


async def test_client_task_preemptions_reads_task_and_handles_missing() -> None:
    """`task_preemptions` returns parsed slices, or None when the task is gone."""
    task = batch_v1.Task(
        status=batch_v1.TaskStatus(
            status_events=[
                _ev(1, task_state=batch_v1.TaskStatus.State.RUNNING),
                _ev(5, exit_code=PREEMPTION_EXIT_CODE),
                _ev(7, task_state=batch_v1.TaskStatus.State.RUNNING),
                _ev(11, task_state=batch_v1.TaskStatus.State.SUCCEEDED),
            ]
        )
    )
    assert await _client(task).task_preemptions(GROUP) == TaskPreemptions(
        preempted_slices=(
            PreemptedSlice(T0 + timedelta(minutes=1), T0 + timedelta(minutes=5)),
        ),
        final_preempted=False,
        final_running_at=T0 + timedelta(minutes=7),
    )
    assert await _client(NotFound("gone")).task_preemptions(GROUP) is None


@pytest.mark.parametrize("code", [50002, 50003, 50006])
def test_non_spot_vm_lost_codes_are_not_marked_preempted(code: int) -> None:
    """Only Spot exit code 50001 is treated as preemption."""
    events = [
        _ev(1, description="to RUNNING"),
        _ev(5, description=f"exit code {code}", exit_code=code),
    ]
    assert parse_task_preemptions(events) == TaskPreemptions()


def test_exit_50001_takes_precedence_over_running_state() -> None:
    """An event carrying both `task_state=RUNNING` and exit 50001 closes the slice."""
    events = [
        _ev(1, task_state=batch_v1.TaskStatus.State.RUNNING),
        _ev(
            5,
            task_state=batch_v1.TaskStatus.State.RUNNING,
            exit_code=PREEMPTION_EXIT_CODE,
        ),
        _ev(7, task_state=batch_v1.TaskStatus.State.RUNNING),
        _ev(10, task_state=batch_v1.TaskStatus.State.SUCCEEDED),
    ]
    assert parse_task_preemptions(events) == TaskPreemptions(
        preempted_slices=(
            PreemptedSlice(T0 + timedelta(minutes=1), T0 + timedelta(minutes=5)),
        ),
        final_preempted=False,
        final_running_at=T0 + timedelta(minutes=7),
    )
