"""Two stacks on one database (the owner's localhost and prod) each act only on
their own job rows: dispatcher, sweeps and host-lane admission alike."""

from __future__ import annotations

from types import SimpleNamespace

from ge_worker.activities import JobActivities

LOCAL = "local-djb"


class RecordingClient:
    """Records each signal-with-start, as the workflow and the signal it carried."""

    def __init__(self) -> None:
        """Start with nothing recorded."""
        self.started: list[tuple[str, object]] = []

    async def start_workflow(self, _workflow: str, _arg: object, **kwargs: object):
        """Record the workflow id and its start signal."""
        self.started.append((str(kwargs["id"]), kwargs["start_signal"]))


def test_each_deployment_gets_its_own_queues_and_dispatcher() -> None:
    """Stacks sharing one Temporal namespace never take each other's tasks."""
    from ge_core.config import Settings

    prod = Settings(deployment_name="prod").job_temporal
    mine = Settings(deployment_name=LOCAL).job_temporal

    assert prod.run_task_queue != mine.run_task_queue
    assert prod.control_task_queue != mine.control_task_queue
    assert prod.dispatcher_workflow_id != mine.dispatcher_workflow_id
    assert prod.catalog_search_workflow_id != mine.catalog_search_workflow_id
    assert prod.gateway_cleanup_workflow_id != mine.gateway_cleanup_workflow_id
    assert prod.round_registry_workflow_id != mine.round_registry_workflow_id
    assert mine.control_task_queue == f"ge-runs-control.{LOCAL}"


async def test_a_wake_reaches_only_this_deployments_dispatcher() -> None:
    """The wake signals this deployment's dispatcher, and starts it when none runs."""
    from ge_core.config import Settings

    client = RecordingClient()
    activities = JobActivities(
        SimpleNamespace(heartbeat_seconds=120.0),  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        Settings(deployment_name=LOCAL).job_temporal,
        host_queue=None,
    )

    await activities.wake_dispatcher()

    assert client.started == [(f"job-dispatcher.{LOCAL}", "wake")]
