"""Plugin runs as Batch jobs: the same four calls `CloudRunJobs` offers, over FakeBatch,
with the image read from the recorded Cloud Run job template (2026-10-11)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ge_core.adapters.batch_plugin_jobs import (
    JOB_PREFIX,
    LABEL,
    SANDBOX_IMAGE_ENV,
    BatchPluginJobs,
    BatchPluginShape,
    LaneJobs,
)
from ge_core.adapters.cloud_run_jobs import ExecutionState, JobShape
from ge_core.gcp_batch.client import (
    CANCELLATION_IN_PROGRESS,
    CANCELLED,
    HOST_CA_REFRESH,
    METADATA_GUARD,
    RUNNING,
    BatchJobMissing,
    GoogleBatchClient,
)
from ge_core.gcp_batch.testing import PROJECT, REGION, FakeBatch
from ge_core.run_plugins import ResourcesSpec

TEMPLATE = Path(__file__).parent / "fixtures" / "cloud_run_jobs" / "job-get.json"
IMAGE = json.loads(TEMPLATE.read_text())["body"]["template"]["template"]["containers"][
    0
]["image"]
SHAPE = BatchPluginShape(
    project=PROJECT,
    region=REGION,
    service_account="ge-plugin-run@proj.iam.gserviceaccount.com",
    machine_type="e2-standard-4",
    boot_image="batch-cos",
    boot_disk_gb=50,
    events_topic="projects/proj/topics/ge-plugin-batch-events",
)

RAN = datetime(2026, 12, 22, 20, 40, 56, tzinfo=UTC)


class _Images:
    """The release's image, as the Cloud Run job's recorded template names it."""

    async def image(self) -> str:
        """The recorded template's image."""
        return str(IMAGE)


def _jobs(batch: FakeBatch) -> BatchPluginJobs:
    """The adapter over *batch*."""
    return BatchPluginJobs(batch=batch, images=_Images(), shape=SHAPE)


async def test_run_creates_a_labelled_job_with_the_order_and_event_topic() -> None:
    """One job runs the release's image with the order as env and the run's timeout."""
    batch, recorded = FakeBatch(), []

    async def record(shape: JobShape) -> None:
        recorded.append(shape)

    name = await _jobs(batch).run(
        {"GE_PLUGIN_ORDER": "{}"}, timeout_seconds=5400, record=record
    )

    (request,) = batch.requests
    assert name == batch._name(request.job_id)
    assert request.job_id.startswith(JOB_PREFIX)
    assert request.image == IMAGE
    # The image rides along so `plugin_exec` runs each role in a container of it.
    assert request.plain_env == {"GE_PLUGIN_ORDER": "{}", SANDBOX_IMAGE_ENV: IMAGE}
    assert request.max_run_seconds == 5400
    assert request.labels == {LABEL: "true"}
    assert request.notification_topic == SHAPE.events_topic
    assert [(shape.job, shape.region) for shape in recorded] == [
        (request.job_id, REGION)
    ]


async def test_a_failed_usage_record_never_refuses_the_launch() -> None:
    """The usage books are logged on failure; the job is still created."""

    async def record(shape: JobShape) -> None:
        raise RuntimeError("books down")

    batch = FakeBatch()
    await _jobs(batch).run({}, timeout_seconds=60, record=record)
    assert len(batch.requests) == 1


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("QUEUED", ExecutionState.RUNNING),
        ("RUNNING", ExecutionState.RUNNING),
        ("SUCCEEDED", ExecutionState.SUCCEEDED),
        ("FAILED", ExecutionState.FAILED),
        ("CANCELLED", ExecutionState.CANCELLED),
    ],
)
async def test_get_maps_each_batch_state(state: str, expected: ExecutionState) -> None:
    """A job not yet ended reads as running; an ended one keeps its outcome."""
    batch = FakeBatch()
    jobs = _jobs(batch)
    name = await jobs.run({}, timeout_seconds=60, record=_ignore)
    if state != "QUEUED":
        batch.set_state(name, state)
    view = await jobs.get(name)
    assert view is not None and view.state is expected


async def test_get_ends_a_cancelled_job_at_cancellation_in_progress() -> None:
    """Batch stops the VM before CANCELLED; the plugin run ends at cancellation."""
    batch = FakeBatch()
    jobs = _jobs(batch)
    name = await jobs.run({}, timeout_seconds=60, record=_ignore)
    t0 = datetime(2026, 12, 22, 20, 40, tzinfo=UTC)
    batch.set_state(name, RUNNING, at=t0)
    batch.set_state(name, CANCELLATION_IN_PROGRESS, at=t0 + timedelta(seconds=60))
    view = await jobs.get(name)
    assert view is not None and view.completion_time is None
    batch.set_state(name, CANCELLED, at=t0 + timedelta(seconds=130))
    view = await jobs.get(name)
    assert view is not None
    assert view.completion_time == t0 + timedelta(seconds=60)


async def test_a_failed_job_carries_batchs_last_description() -> None:
    """The run shows Batch's own reason, as Cloud Run's failure message is shown."""
    batch = FakeBatch()
    jobs = _jobs(batch)
    name = await jobs.run({}, timeout_seconds=60, record=_ignore)
    batch.set_state(name, "FAILED", description="Job failed: exit code 1")
    view = await jobs.get(name)
    assert view is not None and view.message == "Job failed: exit code 1"


async def test_a_job_batch_no_longer_has_reads_as_gone_and_cancels_as_stopped() -> None:
    """A deleted job is None to `get` and already stopped to `cancel`."""
    batch = FakeBatch()
    jobs = _jobs(batch)
    gone = f"projects/{PROJECT}/locations/{REGION}/jobs/{JOB_PREFIX}abc123"
    assert await jobs.get(gone) is None
    # The real client raises this for a job Batch no longer has (`cancel_job`).
    batch.cancel_error = BatchJobMissing(gone)
    await jobs.cancel(gone)


async def test_cancel_stops_the_job() -> None:
    """`cancel` asks Batch to stop the named job."""
    batch = FakeBatch()
    jobs = _jobs(batch)
    name = await jobs.run({}, timeout_seconds=60, record=_ignore)
    await jobs.cancel(name)
    assert batch.cancelled == [name]


async def test_executions_read_each_wanted_job_by_name() -> None:
    """The look reads each wanted job by name and never lists every job with the
    plugin-run label; a job Batch no longer has is absent."""
    batch = FakeBatch()
    jobs = _jobs(batch)
    first = await jobs.run({}, timeout_seconds=60, record=_ignore)
    await jobs.run({}, timeout_seconds=60, record=_ignore)
    gone = await jobs.run({}, timeout_seconds=60, record=_ignore)
    del batch.jobs[gone]
    batch.got.clear()
    found = await jobs.executions([first, gone])
    assert list(found) == [first]
    assert batch.listed_filters == []
    assert sorted(batch.got) == sorted([first, gone])
    assert await jobs.executions([]) == {}
    assert len(batch.got) == 2


async def test_executions_read_the_wanted_jobs_at_once() -> None:
    """The reads for one plugin-lane look overlap, as the trial lane's do."""
    batch = FakeBatch()
    jobs = _jobs(batch)
    names = [await jobs.run({}, timeout_seconds=60, record=_ignore) for _ in range(2)]
    batch.yield_on_get, batch.most_gets_in_flight = True, 0
    assert len(await jobs.executions(names)) == 2
    assert batch.most_gets_in_flight == 2


async def test_a_job_wanted_twice_costs_one_read() -> None:
    """The plugin lane reads each wanted job once, as the trial lane does."""
    batch = FakeBatch()
    jobs = _jobs(batch)
    name = await jobs.run({}, timeout_seconds=60, record=_ignore)
    batch.got.clear()
    assert list(await jobs.executions([name, name])) == [name]
    assert batch.got == [name]


async def test_a_failed_read_other_than_missing_fails_the_look() -> None:
    """Only a job Batch no longer has is absent; any other failed read raises, as a
    failed listing did."""
    batch = FakeBatch()
    jobs = _jobs(batch)
    first = await jobs.run({}, timeout_seconds=60, record=_ignore)
    batch.fail_get = True
    with pytest.raises(RuntimeError, match="api down"):
        await jobs.executions([first])


@pytest.mark.parametrize(
    "name",
    [
        f"projects/{PROJECT}/locations/{REGION}/jobs/ge-0000-agent",
        f"projects/other/locations/{REGION}/jobs/{JOB_PREFIX}abc",
        f"projects/{PROJECT}/locations/{REGION}/jobs/{JOB_PREFIX}abc/../x",
    ],
)
async def test_a_name_outside_the_plugin_jobs_is_refused(name: str) -> None:
    """`get` and `cancel` never reach a trial's job or another project's."""
    jobs = _jobs(FakeBatch())
    with pytest.raises(ValueError):
        await jobs.get(name)
    with pytest.raises(ValueError):
        await jobs.cancel(name)


async def _ignore(shape: JobShape) -> None:
    """A launch recorder that keeps nothing."""


class _CloudRun:
    """The Cloud Run lane as `LaneJobs` calls it: records what reached it."""

    def __init__(self) -> None:
        """Nothing run, read or cancelled yet."""
        self.runs: list[dict[str, str]] = []
        self.read: list[str] = []
        self.cancelled: list[str] = []
        self.listed: list[set[str]] = []
        self.asked: list[str] = []

    async def run(self, env, *, timeout_seconds, record):  # noqa: ANN001, ANN201
        """One Cloud Run execution's name."""
        self.runs.append(dict(env))
        return "projects/p/locations/us-east1/jobs/ge-plugin-run/executions/x-1"

    async def get(self, name: str):  # noqa: ANN201
        """Nothing it knows."""
        self.read.append(name)

    async def cancel(self, name: str) -> None:
        """Record the cancel."""
        self.cancelled.append(name)

    async def executions(self, wanted):  # noqa: ANN001, ANN201
        """Nothing listed."""
        self.listed.append(set(wanted))
        return {}

    async def launched(self, attempt_key):  # noqa: ANN001, ANN201
        """Nothing marked with *attempt_key*."""
        self.asked.append(attempt_key)


async def test_lane_jobs_runs_each_plugin_on_its_lane_and_routes_names_back() -> None:
    """A `gcpbatch` plugin starts a Batch job and the rest a Cloud Run execution; every
    later read, cancel and listing reaches the lane that made the name."""
    cloud_run, batch = _CloudRun(), FakeBatch()
    lanes = LaneJobs(cloud_run, _jobs(batch))

    on_run = await lanes.run({}, timeout_seconds=60, record=_ignore)
    on_batch = await lanes.run({}, timeout_seconds=60, record=_ignore, lane="gcpbatch")

    assert len(cloud_run.runs) == 1 and len(batch.requests) == 1
    assert (await lanes.get(on_batch)) is not None
    await lanes.get(on_run)
    assert cloud_run.read == [on_run]
    await lanes.cancel(on_batch)
    await lanes.cancel(on_run)
    assert batch.cancelled == [on_batch] and cloud_run.cancelled == [on_run]
    found = await lanes.executions([on_run, on_batch])
    assert list(found) == [on_batch] and cloud_run.listed == [{on_run}]
    # Production's Cloud Run job is `ge-plugin-run`: its executions stay on Cloud Run.
    assert on_run.split("/jobs/")[1].startswith("ge-plugin-run/")


async def test_launched_finds_a_batch_job_by_the_key_it_was_recorded_under() -> None:
    """STA-456: a Batch attempt key is the job id made before the create, so a lost
    launch is that job while Batch has it; any other key goes to Cloud Run."""
    cloud_run, batch, shapes = _CloudRun(), FakeBatch(), []

    async def record(shape: JobShape) -> None:
        """Keep the shape the launch was filed with."""
        shapes.append(shape)

    lanes = LaneJobs(cloud_run, _jobs(batch))
    name = await lanes.run({}, timeout_seconds=60, record=record, lane="gcpbatch")

    assert await lanes.launched(shapes[0].job) == name
    assert await lanes.launched(f"{JOB_PREFIX}0f0f0f") is None
    assert await lanes.launched("plugin_run:a1") is None
    assert cloud_run.asked == ["plugin_run:a1"]


async def test_a_batch_run_without_a_batch_lane_is_refused() -> None:
    """A deployment with no Batch lane says so instead of starting it on Cloud Run."""
    with pytest.raises(RuntimeError, match="no Batch lane"):
        await LaneJobs(_CloudRun()).run(
            {}, timeout_seconds=60, record=_ignore, lane="gcpbatch"
        )


async def test_the_usage_record_names_the_batch_lane_machine_and_disk() -> None:
    """A Batch VM is priced from its machine type and disk, never as Cloud Run."""
    recorded: list[JobShape] = []

    async def record(shape: JobShape) -> None:
        """Keep the shape the adapter records."""
        recorded.append(shape)

    await _jobs(FakeBatch()).run({}, timeout_seconds=60, record=record)
    (shape,) = recorded
    assert (shape.lane, shape.machine_type, shape.boot_disk_gib) == (
        "gcpbatch",
        "e2-standard-4",
        50,
    )


async def test_the_usage_record_names_the_vms_public_address() -> None:
    """The record carries the shape's address setting, the one the job request gets."""
    recorded: list[JobShape] = []

    async def record(shape: JobShape) -> None:
        """Keep the shape the adapter records."""
        recorded.append(shape)

    for external_ip in (False, True):
        jobs = BatchPluginJobs(
            batch=FakeBatch(),
            images=_Images(),
            shape=replace(SHAPE, external_ip=external_ip),
        )
        await jobs.run({}, timeout_seconds=60, record=record)
    assert [shape.external_ip for shape in recorded] == [False, True]


async def test_an_undeclared_plugin_runs_on_the_lanes_own_floor() -> None:
    """With no `[resources]`, a plugin gets the trial lane's `machine_type`, as an
    unsized task does."""
    batch = FakeBatch()
    await _jobs(batch).run({}, timeout_seconds=60, record=_ignore)
    assert [r.machine_type for r in batch.requests] == ["e2-standard-4"]


async def test_a_declared_need_sizes_the_vm_in_the_lanes_family() -> None:
    """Declared CPUs and memory pick the cheapest type in the lane's family that holds
    them with the host reserve (`sized_for`), and the usage record names that type."""
    batch, recorded = FakeBatch(), []

    async def record(shape: JobShape) -> None:
        """Keep the shape the adapter records."""
        recorded.append(shape)

    need = ResourcesSpec(cpus=8, memory_mb=16384)
    await _jobs(batch).run({}, timeout_seconds=60, record=record, resources=need)
    assert [r.machine_type for r in batch.requests] == ["e2-standard-8"]
    assert [shape.machine_type for shape in recorded] == ["e2-standard-8"]


async def test_lane_jobs_hands_the_declared_need_to_the_batch_lane() -> None:
    """`LaneJobs` passes a plugin's `[resources]` through to the Batch lane."""
    batch = FakeBatch()
    lanes = LaneJobs(_CloudRun(), _jobs(batch))
    need = ResourcesSpec(cpus=8, memory_mb=16384)
    await lanes.run(
        {}, timeout_seconds=60, record=_ignore, lane="gcpbatch", resources=need
    )
    assert [r.machine_type for r in batch.requests] == ["e2-standard-8"]


async def test_lane_jobs_hands_the_user_to_the_batch_lane_alone() -> None:
    """#1796: a Batch job is labelled with its user; a Cloud Run run takes no labels."""
    cloud_run, batch = _CloudRun(), FakeBatch()
    lanes = LaneJobs(cloud_run, _jobs(batch))
    user = "6f1c2a9e-0d4b-4c51-9a63-2f0e7b1d8c44"
    await lanes.run({}, timeout_seconds=60, record=_ignore, user_id=user)
    await lanes.run(
        {}, timeout_seconds=60, record=_ignore, lane="gcpbatch", user_id=user
    )
    assert len(cloud_run.runs) == 1
    assert [request.user_id for request in batch.requests] == [user]


async def test_plugin_batch_request_isolates_workload_metadata() -> None:
    """Plugin Batch jobs bind the Docker socket, so they install the host guard."""
    batch = FakeBatch()
    await _jobs(batch).run({}, timeout_seconds=60, record=_ignore)
    (request,) = batch.requests
    assert request.isolate_workload_metadata is True

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    runnables = client._build(request).task_groups[0].task_spec.runnables
    refresh, host_guard, bridge_guard, runner = runnables
    assert refresh.script.text == HOST_CA_REFRESH
    assert "cgroup2fs" in host_guard.script.text
    assert "ip6tables" in host_guard.script.text
    assert not host_guard.ignore_exit_status
    assert bridge_guard.script.text == METADATA_GUARD
    assert "--network host" in runner.container.options
    assert "--cgroup-parent=gerunner.slice" in runner.container.options
    assert "/var/run/docker.sock:/var/run/docker.sock" in runner.container.volumes


async def test_run_uses_another_projects_batch_inputs() -> None:
    """A plugin Batch request carries the other project's image and VM inputs."""
    shape = replace(
        SHAPE,
        project="other-proj-123",
        region="us-central1",
        service_account="plugin@other-proj-123.iam.gserviceaccount.com",
        network="other-network",
        subnetwork="other-subnet",
        events_topic="projects/other-proj-123/topics/plugin-events",
    )
    image = "us-central1-docker.pkg.dev/other-proj-123/ge/plugin:stable"

    class Images:
        """Return the independent deployment's image."""

        async def image(self) -> str:
            """Return the release image."""
            return image

    batch = FakeBatch()
    jobs = BatchPluginJobs(batch=batch, images=Images(), shape=shape)
    await jobs.run({"GE_PLUGIN_ORDER": "fixture"}, timeout_seconds=60, record=_ignore)
    (request,) = batch.requests
    assert request.image == image
    assert request.plain_env == {"GE_PLUGIN_ORDER": "fixture", SANDBOX_IMAGE_ENV: image}
    assert request.region == "us-central1"
    assert request.service_account == "plugin@other-proj-123.iam.gserviceaccount.com"
    assert request.network == "other-network"
    assert request.subnetwork == "other-subnet"
    assert request.notification_topic == "projects/other-proj-123/topics/plugin-events"
    assert jobs.owns(
        "projects/other-proj-123/locations/us-central1/jobs/" + request.job_id
    )


@pytest.mark.parametrize("state", ["RUNNING", "SUCCEEDED"])
async def test_a_job_that_ran_started_when_its_machine_did(state: str) -> None:
    """The boot is billed too, and is still known once the machine is gone."""
    batch = FakeBatch()
    jobs = _jobs(batch)
    name = await jobs.run({}, timeout_seconds=60, record=_ignore)
    batch.set_state(name, "RUNNING", at=RAN)
    batch.set_state(name, state, at=RAN + timedelta(minutes=5))
    view = await jobs.get(name)
    assert view is not None and view.start_time == RAN  # Google does not say
    batch.machine_starts[name] = RAN - timedelta(seconds=88)
    view = await jobs.get(name)
    assert view is not None and view.start_time == RAN - timedelta(seconds=88)


async def test_the_recurring_look_asks_for_no_machine() -> None:
    """It repeats for as long as a job runs, and a machine's start never changes."""
    batch = FakeBatch()
    jobs = _jobs(batch)
    name = await jobs.run({}, timeout_seconds=60, record=_ignore)
    batch.set_state(name, "RUNNING", at=RAN)
    found = await jobs.executions([name])
    assert found[name].start_time == RAN
    assert batch.machine_reads == []


async def test_a_job_that_never_ran_has_no_start() -> None:
    """Its machine is not asked for, so the run closes as never started."""
    batch = FakeBatch()
    jobs = _jobs(batch)
    name = await jobs.run({}, timeout_seconds=60, record=_ignore)
    batch.set_state(name, "FAILED", at=RAN)
    view = await jobs.get(name)
    assert view is not None and view.start_time is None
    assert batch.machine_reads == []
