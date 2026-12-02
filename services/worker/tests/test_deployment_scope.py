"""Two stacks on one database (the owner's localhost and prod) each act only on
their own job rows: dispatcher, sweeps and host-lane admission alike."""

from __future__ import annotations

from temporalio.service import RPCError, RPCStatusCode

from ge_core.config import TemporalSettings
from ge_worker.activities import JobActivities

HOST_QUEUE = "ge-runs-local-test"
LOCAL = "local-djb"


class RecordingClient:
    """Records starts and signals; every workflow it is asked about is gone."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.signalled: list[str] = []

    async def start_workflow(self, _workflow: str, _arg: object, **kwargs: object):
        self.started.append(str(kwargs["id"]))

    def get_workflow_handle(self, workflow_id: str) -> _Handle:
        return _Handle(self, workflow_id)


class _Handle:
    def __init__(self, client: RecordingClient, workflow_id: str) -> None:
        self._client = client
        self._id = workflow_id

    async def signal(self, _name: str) -> None:
        self._client.signalled.append(self._id)

    async def describe(self) -> None:
        raise RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")


def _activities(service, client: RecordingClient) -> JobActivities:
    return JobActivities(service, client, TemporalSettings(), host_queue=HOST_QUEUE)  # type: ignore[arg-type]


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


async def test_a_row_change_wakes_only_this_deployments_dispatcher() -> None:
    from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
    from ge_core.config import Settings

    client = RecordingClient()
    temporal = Settings(deployment_name=LOCAL).job_temporal

    await TemporalDatasetWorkflowClient(temporal, client=client).wake_dispatcher()  # type: ignore[arg-type]

    assert client.signalled == [f"job-dispatcher.{LOCAL}"]
