"""Two stacks on one database (the owner's localhost and prod) each act only on
their own job rows: dispatcher, sweeps and host-lane admission alike."""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import ActivityEnvironment
from test_durability import FakeRunner, make_service

from ge_api.db.tables import JobSubmission
from ge_core.config import TemporalSettings
from ge_core.ports.runner import RunStatus
from ge_worker import store
from ge_worker.activities import JobActivities
from ge_worker.settings import WorkerSettings
from ge_worker.testing import bind_all, make_admissible, run_id_for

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


async def _two_rows(session, service) -> tuple[JobSubmission, JobSubmission]:
    """One row this service's deployment owns and one `prod` row, both unowned."""
    mine = await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    theirs = await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    mine.deployment = LOCAL
    theirs.deployment = "prod"
    await session.commit()
    return mine, theirs


def _activities(service, client: RecordingClient) -> JobActivities:
    return JobActivities(service, client, TemporalSettings(), host_queue=HOST_QUEUE)  # type: ignore[arg-type]


async def test_the_start_pass_starts_only_this_deployments_rows(session, users) -> None:
    service = make_service(
        session, FakeRunner(), WorkerSettings(), deployment_name=LOCAL
    )
    mine, _theirs = await _two_rows(session, service)
    client = RecordingClient()

    started = await ActivityEnvironment().run(
        _activities(service, client).start_workflows
    )

    assert started == 1
    assert client.started == [f"job-{mine.job_id}"]


async def test_orphan_reconcile_never_releases_another_deployments_row(
    session, users
) -> None:
    """A local Temporal server has never heard of a hosted workflow; an unscoped
    sweep would clear every hosted owner and the hosted dispatcher restarts them."""
    service = make_service(
        session, FakeRunner(), WorkerSettings(), deployment_name=LOCAL
    )
    mine, theirs = await _two_rows(session, service)
    for row in (mine, theirs):
        row.workflow_run_id = run_id_for(row.job_id)
    await session.commit()

    released = await _activities(service, RecordingClient()).reconcile_orphans()

    await session.refresh(mine)
    await session.refresh(theirs)
    assert released == 1
    assert mine.workflow_run_id is None
    assert theirs.workflow_run_id == run_id_for(theirs.job_id)


async def test_cancellations_are_delivered_only_to_this_deployments_rows(
    session, users
) -> None:
    service = make_service(
        session, FakeRunner(), WorkerSettings(), deployment_name=LOCAL
    )
    mine, theirs = await _two_rows(session, service)
    now = datetime.now(UTC)
    for row in (mine, theirs):
        row.workflow_run_id = run_id_for(row.job_id)
        row.cancel_requested_at = now
    await session.commit()
    client = RecordingClient()

    woken = await ActivityEnvironment().run(
        _activities(service, client).deliver_cancellations
    )

    assert woken == 1
    assert client.signalled == [f"job-{mine.job_id}"]


async def test_admission_claims_only_this_deployments_waiting_rows(
    session, users
) -> None:
    service = make_service(
        session, FakeRunner(), WorkerSettings(), deployment_name=LOCAL
    )
    mine, theirs = await _two_rows(session, service)
    await make_admissible(session)
    await session.commit()

    admitted = await service.admit()

    assert admitted == [mine.job_id]
    await session.refresh(theirs)
    assert theirs.status is RunStatus.PENDING


async def test_host_lane_capacity_counts_only_this_deployments_running_rows(
    session, users
) -> None:
    """A `prod` docker row running elsewhere holds none of this stack's slots."""
    service = make_service(
        session,
        FakeRunner(),
        WorkerSettings(max_running_jobs=1),
        deployment_name=LOCAL,
    )
    mine, theirs = await _two_rows(session, service)
    theirs.status = RunStatus.RUNNING
    theirs.workflow_run_id = run_id_for(theirs.job_id)
    await make_admissible(session)
    await session.commit()

    assert await service.admit() == [mine.job_id]


async def test_the_vm_count_stays_global_while_the_host_count_is_scoped(
    session, users
) -> None:
    service = make_service(
        session, FakeRunner(), WorkerSettings(), deployment_name=LOCAL
    )
    mine, theirs = await _two_rows(session, service)
    for row in (mine, theirs):
        row.status = RunStatus.RUNNING
        row.environment = "gcpbatch"
    await session.commit()

    assert await store.running_count(session, environments=["gcpbatch"]) == 2
    assert (
        await store.running_count(session, environments=["gcpbatch"], deployment=LOCAL)
        == 1
    )


async def test_the_test_driver_binds_only_what_the_start_pass_would(
    session, users
) -> None:
    service = make_service(
        session, FakeRunner(), WorkerSettings(), deployment_name=LOCAL
    )
    mine, _theirs = await _two_rows(session, service)

    assert list(await bind_all(service)) == [mine.job_id]


async def test_a_row_written_without_a_deployment_takes_the_stack_default(
    session, users
) -> None:
    job = await make_service(session, FakeRunner(), WorkerSettings()).submit(
        session, {"jobs": []}, submitted_by="dev-contributor"
    )
    await session.commit()

    stored = await session.scalar(
        sa.select(JobSubmission.deployment).where(JobSubmission.job_id == job.job_id)
    )
    assert stored == "local"


async def test_image_build_recovery_touches_only_this_deployments_rows(
    session, users, tmp_path
) -> None:
    """A build's progress tree is on the disk of the stack that ran it."""
    from ge_worker.image_build import recover_terminal_image_build_progress

    now = datetime.now(UTC)
    rows = {}
    for name in (LOCAL, "prod"):
        rows[name] = JobSubmission(
            kind="image_build",
            submitted_by="dev-contributor",
            status=RunStatus.FAILED,
            environment="docker",
            harbor_job_config={},
            output_dir=str(tmp_path / name / "missing-progress"),
            available_at=now,
            finished_at=now,
            deployment=name,
        )
        session.add(rows[name])
    await session.commit()

    await recover_terminal_image_build_progress(
        session, watcher=object(), retry_in_seconds=60, deployment=LOCAL
    )  # type: ignore[arg-type]

    assert rows[LOCAL].available_at > now
    assert rows["prod"].available_at == now


async def test_a_workflow_for_another_deployments_row_never_binds_it(
    session, users
) -> None:
    """A job workflow delivered to the wrong stack must not run with its runner."""
    service = make_service(
        session, FakeRunner(), WorkerSettings(), deployment_name=LOCAL
    )
    _mine, theirs = await _two_rows(session, service)

    assert await service.bind(theirs.job_id, run_id_for(theirs.job_id)) is False

    await session.refresh(theirs)
    assert theirs.workflow_run_id is None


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
