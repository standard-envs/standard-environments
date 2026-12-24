"""Start, read and cancel plugin runs as GCP Batch jobs, behind the same calls
`CloudRunJobs` offers, so a plugin whose `lane` is `gcpbatch` runs on a whole VM."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Protocol, cast
from uuid import uuid4

from ge_core.adapters.cloud_run_jobs import (
    ExecutionState,
    ExecutionView,
    JobShape,
    LaunchRecorder,
)
from ge_core.config import RunnerEnvironment
from ge_core.gcp_batch.client import (
    BatchClient,
    BatchJobMissing,
    BatchJobRequest,
    BatchJobView,
    billed_start,
    event_times,
)
from ge_core.gcp_batch.shape import sized_for

logger = logging.getLogger(__name__)
#: Every plugin-run Batch job's id starts here; the event route and reconcile key on it.
#: Not `ge-plugin-` alone: the Cloud Run job itself is named `ge-plugin-run`.
JOB_PREFIX = "ge-plugin-batch-"
#: The label a plugin-run Batch job carries, so a listing finds only these.
LABEL = "ge-plugin-run"
#: The run's own image, set on a Batch job so `plugin_exec` runs each role in a
#: container of it on the VM's dockerd instead of Cloud Run's `sandbox do`.
SANDBOX_IMAGE_ENV = "GE_PLUGIN_SANDBOX_IMAGE"


class ImageSource(Protocol):
    """Where a release records its plugin-run image (the Cloud Run job's template)."""

    async def image(self) -> str:
        """The image the current release set."""
        ...


if TYPE_CHECKING:
    from ge_core.run_plugins import ResourcesSpec


@dataclass(frozen=True, slots=True)
class BatchPluginShape:
    """What every plugin-run Batch job gets that a release does not set; its type and
    disk are the trial lane's own, and a declared need is sized within its family."""

    project: str
    region: str
    service_account: str
    machine_type: str
    boot_image: str
    boot_disk_gb: int
    network: str | None = None
    subnetwork: str | None = None
    external_ip: bool = False
    #: The topic whose `PLUGIN_BATCH_EVENTS` route wakes the run on each state change.
    events_topic: str | None = None


class BatchPluginJobs:
    """Plugin runs as Batch jobs: `run`, `get`, `executions`, `cancel`, `launched`."""

    def __init__(
        self, *, batch: BatchClient, images: ImageSource, shape: BatchPluginShape
    ) -> None:
        """Jobs created through *batch*, running the image *images* names."""
        self._batch, self._images, self._shape = batch, images, shape
        self._prefix = (
            f"projects/{shape.project}/locations/{shape.region}/jobs/{JOB_PREFIX}"
        )
        self._name = re.compile(re.escape(self._prefix) + r"[a-z0-9]{1,40}")

    async def run(
        self,
        env: Mapping[str, str],
        *,
        timeout_seconds: int,
        record: LaunchRecorder,
        resources: ResourcesSpec | None = None,
        user_id: str | None = None,
        organization_id: str | None = None,
    ) -> str:
        """Record launch and create a Batch job for *user_id* and *organization_id*;
        a failed record never blocks launch."""
        job_id = f"{JOB_PREFIX}{uuid4().hex}"
        machine = self.machine_type(resources)
        try:
            s = self._shape
            await record(
                JobShape(
                    job_id,
                    s.region,
                    None,
                    None,
                    lane=RunnerEnvironment.GCPBATCH.value,
                    machine_type=machine,
                    boot_disk_gib=s.boot_disk_gb,
                    external_ip=s.external_ip,
                )  # fmt: skip
            )
        except Exception:  # noqa: BLE001 -- the usage books never refuse a launch
            logger.warning("usage record failed for %s", job_id, exc_info=True)
        s, image = self._shape, await self._images.image()
        view = await self._batch.create_job(
            BatchJobRequest(
                job_id=job_id,
                image=image,
                args=(),
                secret_env={},
                plain_env={**env, SANDBOX_IMAGE_ENV: image},
                boot_image=s.boot_image,
                boot_disk_gb=s.boot_disk_gb,
                provisioning_model="STANDARD",
                service_account=s.service_account,
                machine_type=machine,
                max_run_seconds=timeout_seconds,
                labels={LABEL: "true"},
                region=s.region,
                user_id=user_id,
                organization_id=organization_id,
                network=s.network,
                subnetwork=s.subnetwork,
                external_ip=s.external_ip,
                notification_topic=s.events_topic,
                isolate_workload_metadata=True,
            )
        )
        return view.name

    def machine_type(self, resources: ResourcesSpec | None) -> str:
        """The lane's type, or the cheapest one in its family holding *resources*;
        a need the family cannot hold is refused, as a task's is."""
        base = self._shape.machine_type
        if resources is None or not (resources.cpus or resources.memory_mb):
            return base
        sized = sized_for(base, resources.cpus, resources.memory_mb, at_once=1)
        if sized is None:
            raise ValueError(
                f"the plugin needs {resources.cpus} vCPUs, {resources.memory_mb} MiB; "
                f"no {base.split('-')[0]} machine type holds that"
            )
        return sized

    def owns(self, name: str) -> bool:
        """Whether *name* is one of these plugin-run Batch jobs."""
        return self._name.fullmatch(name) is not None

    def _job(self, name: str) -> str:
        """*name* when it is one of these plugin-run jobs; anything else is refused."""
        if not self.owns(name):
            raise ValueError(f"{name!r} is not a plugin-run Batch job")
        return name

    async def get(self, name: str) -> ExecutionView | None:
        """Job *name* as it stands, started when Google began billing its machine; None
        when Batch no longer has it."""
        job = await self._read(name)
        if job is None:
            return None
        view = _view(job)
        if view.start_time is None:
            return view
        # Review finding shown invalid: no timer calls this; a run's workflow looks once
        # per wake (`PluginRunWorkflow`), and the recurring look is `executions`.
        started = await billed_start(job, self._batch.machine_started)
        return replace(view, start_time=started or view.start_time)

    async def _read(self, name: str) -> BatchJobView | None:
        """Batch's own answer for job *name*, or None when it no longer has it."""
        try:
            return await self._batch.get_job(self._job(name))
        except BatchJobMissing:
            return None

    async def executions(self, wanted: Collection[str]) -> dict[str, ExecutionView]:
        """The *wanted* jobs, each read by name, concurrently, started when Batch says
        they ran. A job Batch no longer has is absent; any other failed read raises."""
        names = list(dict.fromkeys(wanted))
        # Review note: LaneJobs, the only caller, sends only names `owns` accepts, so
        # `_job` refuses none. A failed read fails the look, as a failed list did, since
        # the poll counts an absent execution as ended and wakes its run.
        jobs = await asyncio.gather(*(self._read(name) for name in names))
        return {
            name: _view(job)
            for name, job in zip(names, jobs, strict=True)
            if job is not None
        }

    async def cancel(self, name: str) -> None:
        """Stop job *name*; one Batch no longer has counts as stopped."""
        try:
            await self._batch.cancel_job(self._job(name))
        except BatchJobMissing:
            return

    async def launched(self, attempt_key: str) -> str | None:
        """The Batch job whose id is *attempt_key*, recorded before the create call, or
        None once Batch no longer has it."""
        # Review (PR 3581): the attempt row records its region, but `get`, `cancel` and
        # every poll accept only this deployment's region (`owns`), so a job found in
        # another region could not be stopped either.
        name = self._prefix + attempt_key.removeprefix(JOB_PREFIX)
        return name if self.owns(name) and await self._read(name) is not None else None


def _view(job: BatchJobView) -> ExecutionView:
    """One job's state in the terms a plugin run reads."""
    start, end = event_times(job)
    state = {
        "SUCCEEDED": ExecutionState.SUCCEEDED,
        "FAILED": ExecutionState.FAILED,
        "CANCELLED": ExecutionState.CANCELLED,
    }.get(job.state, ExecutionState.RUNNING)
    message = job.last_description() if state is ExecutionState.FAILED else None
    return ExecutionView(job.name, state, message, start, end)


class _LaneJobs(Protocol):
    """One lane's plugin-run jobs: the calls a run and the reconcile make."""

    async def run(
        self, env: Mapping[str, str], *, timeout_seconds: int, record: LaunchRecorder
    ) -> str:
        """Start one execution; its name."""
        ...

    async def get(self, name: str) -> ExecutionView | None:
        """One execution as it stands."""
        ...

    async def executions(self, wanted: Collection[str]) -> dict[str, ExecutionView]:
        """The *wanted* executions the lane still has."""
        ...

    async def cancel(self, name: str) -> None:
        """Stop one execution."""
        ...


class LaneJobs:
    """Plugin runs on the lane each plugin names (`plugin.toml` `lane`): Cloud Run by
    default, Batch for a whole VM; a name is sent back to the lane that made it."""

    def __init__(self, cloud_run: Any, batch: BatchPluginJobs | None = None) -> None:
        """The Cloud Run job and, when this deployment has one, the Batch lane."""
        self._cloud_run, self._batch = cloud_run, batch

    def _lane_of(self, name: str) -> _LaneJobs:
        """The lane that made *name*: the Batch lane's own job names, else Cloud Run."""
        if self._batch is not None and self._batch.owns(name):
            return self._batch
        return cast(_LaneJobs, self._cloud_run)

    async def shape(self) -> JobShape:
        """The Cloud Run job's shape (the usage backfill prices those executions)."""
        return cast(JobShape, await self._cloud_run.shape())

    async def run(
        self,
        env: Mapping[str, str],
        *,
        timeout_seconds: int,
        record: LaunchRecorder,
        lane: str = "cloud-run",
        resources: ResourcesSpec | None = None,
        user_id: str | None = None,
        organization_id: str | None = None,
    ) -> str:
        """Start one execution on *lane*, a Batch one on the VM *resources* need, for
        *user_id* and *organization_id*; a Batch run with no Batch lane is refused."""
        if lane == "gcpbatch":
            if self._batch is None:
                raise RuntimeError("this deployment has no Batch lane for plugin runs")
            return await self._batch.run(
                env,
                timeout_seconds=timeout_seconds,
                record=record,
                resources=resources,
                user_id=user_id,
                organization_id=organization_id,
            )
        # A Cloud Run `:run` takes no labels, so executions carry no user or org label.
        target = cast(_LaneJobs, self._cloud_run)
        return await target.run(env, timeout_seconds=timeout_seconds, record=record)

    async def get(self, name: str) -> ExecutionView | None:
        """*name* as its lane reads it."""
        return await self._lane_of(name).get(name)

    async def cancel(self, name: str) -> None:
        """Stop *name* on its lane."""
        await self._lane_of(name).cancel(name)

    async def launched(self, attempt_key: str) -> str | None:
        """The execution launched under *attempt_key*: a Batch job id is asked of the
        Batch lane, any other key of Cloud Run."""
        if attempt_key.startswith(JOB_PREFIX):
            return await self._batch.launched(attempt_key) if self._batch else None
        return cast(str | None, await self._cloud_run.launched(attempt_key))

    async def executions(self, wanted: Collection[str]) -> dict[str, ExecutionView]:
        """The *wanted* executions, each read from the lane that made it."""
        found: dict[str, ExecutionView] = {}
        batch = {name for name in wanted if self._lane_of(name) is self._batch}
        if batch and self._batch is not None:
            found |= await self._batch.executions(batch)
        if rest := set(wanted) - batch:
            found |= await self._cloud_run.executions(rest)
        return found
