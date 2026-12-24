"""When Google began billing a Batch job's machine, read from the shapes its Batch and
Compute APIs gave for a finished trial on 2026-12-22."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core.exceptions import Forbidden, NotFound
from google.cloud import batch_v1, compute_v1

from ge_core.gcp_batch.client import BatchJobView, GoogleBatchClient, billed_start

GROUP = "projects/453345977606/locations/us-east1/jobs/ge-1-agent/taskGroups/group0"
VM = "8616721270983581433"
BILLED = datetime(2026, 12, 22, 20, 39, 56, 997000, tzinfo=UTC)
MOVED = "Task state is updated from {} on zones/us-east1-c/instances/" + VM
VIEW = BatchJobView(name="jobs/ge-1-agent", uid="u", state="RUNNING", task_group=GROUP)


def _task(*descriptions: str) -> batch_v1.Task:
    """A task whose status went through *descriptions*, its first one without words."""
    events = [batch_v1.StatusEvent(), *(_event(text) for text in descriptions)]
    return batch_v1.Task(status=batch_v1.TaskStatus(status_events=events))


def _event(text: str) -> batch_v1.StatusEvent:
    """One status event saying *text*."""
    return batch_v1.StatusEvent(description=text)


class Compute:
    """Compute's operations of one zone, as `ZoneOperationsClient` lists them."""

    def __init__(self, *found: compute_v1.Operation) -> None:
        """The operations a list returns."""
        self.found = found
        self.asked: list[compute_v1.ListZoneOperationsRequest] = []
        self.waits: list[tuple[Any, float]] = []

    def __enter__(self) -> Compute:
        """The client closes its connection after one read."""
        return self

    def __exit__(self, *_: object) -> None:
        """Nothing is held open."""

    def list(
        self,
        request: compute_v1.ListZoneOperationsRequest,
        *,
        retry: Any = "for 600 s",
        timeout: float = 600.0,
    ) -> Any:
        """The operations, with what was asked for them and how long it may take noted;
        the defaults are the real client's."""
        self.asked.append(request)
        self.waits.append((retry, timeout))
        return iter(self.found)


def _client(
    monkeypatch: pytest.MonkeyPatch, task: Any, compute: Compute
) -> GoogleBatchClient:
    """The app's client over *task* (or its refusal) and *compute*."""

    def get_task(name: str) -> batch_v1.Task:
        """The job's one task."""
        assert name == f"{GROUP}/tasks/0"
        if isinstance(task, Exception):
            raise task
        return task

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    client._project, client._credentials = "proj", None
    client._client = SimpleNamespace(get_task=get_task)  # type: ignore[assignment]
    monkeypatch.setattr(
        "google.cloud.compute_v1.ZoneOperationsClient", lambda **_: compute
    )
    monkeypatch.setattr(
        "ge_core.gcp_batch.client.compute_rest_transport", lambda *_, **__: None
    )
    return client


async def test_the_start_is_when_compute_finished_creating_the_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first machine the task was given is the one Google billed from the start."""
    created = compute_v1.Operation(end_time="2026-12-22T12:39:56.997-08:00")
    compute = Compute(created)
    other = MOVED.format("RUNNING to PENDING").replace(VM, "999")
    task = _task(MOVED.format("PENDING to ASSIGNED"), other)
    client = _client(monkeypatch, task, compute)
    assert await client.machine_started(GROUP) == BILLED
    [asked] = compute.asked
    assert (asked.project, asked.zone) == ("proj", "us-east1-c")
    assert asked.filter == f'(targetId = {VM}) (operationType = "insert")'
    # A look at the run waits for this, so Compute being down must not hold it long.
    assert compute.waits == [(None, 60.0)]


@pytest.mark.parametrize(
    ("task", "found", "asks"),
    [
        (_task(), [], 0),
        (NotFound("task"), [], 0),
        (_task(MOVED.format("PENDING to ASSIGNED")), [], 1),
        (_task(MOVED.format("PENDING to ASSIGNED")), [compute_v1.Operation()], 1),
    ],
    ids=["no machine yet", "task gone", "create forgotten", "create unfinished"],
)
async def test_a_start_google_does_not_have_is_none(
    monkeypatch: pytest.MonkeyPatch, task: Any, found: list[Any], asks: int
) -> None:
    """Compute is asked only for a machine the task names."""
    compute = Compute(*found)
    assert await _client(monkeypatch, task, compute).machine_started(GROUP) is None
    assert len(compute.asked) == asks


async def test_a_refused_read_is_logged_and_never_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The run goes on, and its caller keeps the time Batch gave."""

    async def refused(group: str) -> datetime | None:
        """Compute's answer to an account without the permission."""
        raise Forbidden("compute.zoneOperations.list")

    assert await billed_start(VIEW, refused) is None
    [logged] = caplog.records
    assert "ge-1-agent" in logged.message and "zoneOperations" in logged.message
    # One line, as every look at the run may repeat it.
    assert logged.exc_info is None
