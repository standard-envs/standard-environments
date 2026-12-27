"""Thin, typed edges over the Google clients the Batch lane touches.

Protocols so the adapter is testable with in-memory fakes; the Google
implementations are the only code that imports the SDKs. Every call is
wrapped in `asyncio.to_thread` because the SDK clients are synchronous.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import lzma
import re
import zlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from google.api_core import retry as api_retry
from google.api_core.exceptions import AlreadyExists, NotFound
from google.cloud import batch_v1, secretmanager

from ge_core.gcp_batch.gpus import attached_shape, gpu_of, machine_of
from ge_core.gcp_batch.manifest import COMPRESSED_PREFIX
from ge_core.gcp_batch.metadata_guard import RUNNER_SLICE
from ge_core.gcp_batch.transport import compute_rest_transport

#: The runner's working root, identical on the VM host and in its container.
WORK_DIR = "/work"
#: 454: the VM's identity token is the runner's alone. Bridged (agent) containers
#: lose TCP to the metadata address; DNS lives there too, so port 53 stays open.
_METADATA_RULE = "DOCKER-USER -d 169.254.169.254 -p tcp ! --dport 53 -j DROP"
#: Waits for dockerd's chain, adds the rule once, and fails the task if it never can.
#: No shell variable: Batch substitutes them before the shell runs.
METADATA_GUARD = (
    "for attempt in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do "
    f"iptables -C {_METADATA_RULE} 2>/dev/null && exit 0; "
    f"iptables -I {_METADATA_RULE} 2>/dev/null && exit 0; "
    "sleep 2; done; "
    "echo 'ge: the metadata guard could not be installed' >&2; exit 1"
)

#: Reset systemd's start-rate counter before each Docker restart so back-to-back
#: boot steps never trip Debian's `docker.service` StartLimitBurst=3.
_DOCKER_RESTART = (
    "(systemctl reset-failed docker.service docker.socket || true) && "
    "systemctl restart docker"
)

#: Debian's current CA bundle before dockerd's first pull (deb12u1 still trusted G3).
#: Best effort: failing closed would fail every phase in a mirror outage, and a skip
#: keeps the image's bundle. Unpinned like GPU_HOST_SETUP's apt: the image's own
#: packages already trust Debian's signing keys, and a pin would freeze the bundle.
HOST_CA_REFRESH = (
    "apt-get -o DPkg::Lock::Timeout=300 update -qq && "
    "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -y "
    "--only-upgrade --no-install-recommends ca-certificates && "
    f"{_DOCKER_RESTART} "
    "|| echo 'ge: the host CA refresh was skipped' >&2; exit 0"
)

#: NVIDIA Container Toolkit for the host's dockerd, pinned (released 2026-08-13).
NVIDIA_TOOLKIT_VERSION = "1.20.0-1"
_TOOLKIT_PACKAGES = " ".join(
    f"{name}={NVIDIA_TOOLKIT_VERSION}"
    for name in (
        "nvidia-container-toolkit",
        "nvidia-container-toolkit-base",
        "libnvidia-container-tools",
        "libnvidia-container1",
    )
)
_TOOLKIT_KEYRING = "/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg"
_TOOLKIT_KEY = "/root/nvidia-container-toolkit.gpgkey"
#: SHA-256 of NVIDIA's apt signing key file (fingerprint C95B321B...DDCAE044F796ECB0),
#: read 2026-10-03: the trust root is pinned here, not taken from the download.
NVIDIA_TOOLKIT_KEY_SHA256 = (
    "c880576d6cf75a48e5027a871bac70fd0421ab07d2b55f30877b21f1c87959c9"
)
#: Fails the task unless the downloaded key is byte-for-byte the pinned one.
TOOLKIT_KEY_CHECK = (
    f"echo '{NVIDIA_TOOLKIT_KEY_SHA256}  {_TOOLKIT_KEY}' | sha256sum -c -"
)
#: Batch installs the driver; Harbor's Docker environment finds the GPU through
#: dockerd's `nvidia` runtime, registered here before any task container starts.
#: Batch sets no PATH, which nvidia-container-cli needs. No `$`: Batch expands it.
GPU_HOST_SETUP = (
    "set -e; export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin; "
    "nvidia-smi -L; "
    "if ! command -v nvidia-ctk >/dev/null 2>&1; then "
    "curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey "
    f"-o {_TOOLKIT_KEY}; {TOOLKIT_KEY_CHECK}; "
    f"gpg --dearmor --yes -o {_TOOLKIT_KEYRING} {_TOOLKIT_KEY}; "
    f"echo 'deb [arch=amd64 signed-by={_TOOLKIT_KEYRING}] "
    "https://nvidia.github.io/libnvidia-container/stable/deb/amd64 /' "
    "> /etc/apt/sources.list.d/nvidia-container-toolkit.list; "
    "apt-get -o DPkg::Lock::Timeout=300 update; "
    "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -y "
    f"--no-install-recommends {_TOOLKIT_PACKAGES}; fi; "
    f"nvidia-ctk runtime configure --runtime=docker; {_DOCKER_RESTART}; "
    "docker info --format '{{json .Runtimes}}' | grep -q nvidia; "
    "nvidia-container-cli info"
)

#: Batch job states as strings, so callers never import the SDK enum.
QUEUED = "QUEUED"
SCHEDULED = "SCHEDULED"
RUNNING = "RUNNING"
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"
DELETION_IN_PROGRESS = "DELETION_IN_PROGRESS"
CANCELLATION_IN_PROGRESS = "CANCELLATION_IN_PROGRESS"
CANCELLED = "CANCELLED"
TERMINAL_STATES = frozenset({SUCCEEDED, FAILED, CANCELLED})
LIVE_STATES = frozenset({QUEUED, SCHEDULED, RUNNING, CANCELLATION_IN_PROGRESS})
#: Names the user a job runs for (#1796), so Google billing can group VM spend by it.
USER_LABEL = "ge-user"
#: Names the billing organization a job runs for (STA-65), for Google billing reports.
ORGANIZATION_LABEL = "ge-organization"
#: The ASCII part of Google's label-value rule; sign-in ids (UUIDs) meet it.
# Review finding shown invalid: Google also allows international lowercase letters,
# but Batch refuses a whole job over a label it rejects and no test reaches Google,
# so only a CLI-made id outside ASCII goes unlabelled.
_LABEL_VALUE = re.compile(r"[a-z0-9_-]{1,63}")
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BatchEvent:
    type: str
    time: datetime
    description: str


def event_times(view: BatchJobView) -> tuple[datetime | None, datetime | None]:
    """When *view*'s status events first say the job ran, and first say it ended;
    a CANCELLED job ends when cancellation began."""
    running_at = ended_at = cancelling_at = None
    for event in view.events:
        if running_at is None and "to RUNNING" in event.description:
            running_at = event.time
        elif (
            cancelling_at is None
            and f"to {CANCELLATION_IN_PROGRESS}" in event.description
        ):
            cancelling_at = event.time
        elif ended_at is None and any(
            f"to {s}" in event.description for s in TERMINAL_STATES
        ):
            ended_at = event.time
            if "to CANCELLED" in event.description and cancelling_at is not None:
                ended_at = cancelling_at
    return running_at, ended_at


async def billed_start(
    view: BatchJobView, read: Callable[[str], Awaitable[datetime | None]]
) -> datetime | None:
    """When Google began billing the machine of *view*, a job that ran, by *read*
    (`BatchClient.machine_started`); None when that is not known."""
    if view.task_group is None:
        return None
    try:
        return await read(view.task_group)
    except Exception as exc:  # noqa: BLE001 -- the caller keeps the time Batch gave
        logger.warning("machine start unreadable for %s: %s", view.name, exc)
        return None


@dataclass(frozen=True, slots=True)
class BatchMachine:
    """What Google says a job's machine is, as far as its price goes."""

    #: As `attached_shape` spells it, with a GPU that is not part of the type.
    machine_type: str
    region: str | None
    provisioning_model: str
    #: None when Google names no size.
    boot_disk_gib: int | None
    external_ip: bool


@dataclass(frozen=True, slots=True)
class BatchJobView:
    """What the adapter needs from a Batch job, and nothing else."""

    name: str
    uid: str
    state: str
    labels: dict[str, str] = field(default_factory=dict)
    create_time: datetime | None = None
    events: tuple[BatchEvent, ...] = ()
    #: The Batch location the job lives in (R27); derived from `name` by the client.
    region: str | None = None
    #: The last time Batch changed the job; for one in an end state, about its end.
    update_time: datetime | None = None
    #: None while Google names no machine type, as for a template's job not yet running.
    machine: BatchMachine | None = None

    task_group: str | None = None

    def last_description(self) -> str | None:
        return self.events[-1].description if self.events else None


@dataclass(frozen=True, slots=True)
class BatchJobRequest:
    """One Batch job to submit: its container, its VM, and its one-shot deadline."""

    job_id: str
    image: str
    args: Sequence[str]
    secret_env: dict[str, str]
    """env name -> Secret Manager version resource name."""
    plain_env: dict[str, str]
    boot_image: str
    boot_disk_gb: int
    provisioning_model: str
    service_account: str
    machine_type: str
    max_run_seconds: int
    labels: dict[str, str]
    #: The Batch location (`projects/{p}/locations/{region}`) this job is created in.
    region: str
    #: The `User.user_id` the job runs for, written as `USER_LABEL` on the job and VMs
    #: only when it matches `_LABEL_VALUE`; otherwise the job carries no user.
    # Review finding shown invalid: every caller passes keywords, so placing this field
    # before `network` moves no argument any caller sends.
    user_id: str | None = None
    #: Billing `Organization.organization_id`, written as `ORGANIZATION_LABEL` when it
    #: matches `_LABEL_VALUE`; otherwise omitted so Batch never refuses the job.
    organization_id: str | None = None
    network: str | None = None
    subnetwork: str | None = None
    #: The VM takes a temporary public address instead of leaving through Cloud NAT.
    external_ip: bool = False
    #: Pin placement to one zone. Pinning alone never consumes a reservation.
    zone: str | None = None
    #: Bare reservation name to bind exactly; `zone` must be the hold's zone.
    reservation: str | None = None
    #: Trusted launchers can reuse a lane image for another packaged runner module.
    entrypoint: str | None = None
    #: Pub/Sub topic that receives this job's state changes; None sends none.
    notification_topic: str | None = None
    #: `docker run` options; the default host network keeps the VM's token (454).
    container_options: str = "--network host"
    #: Host paths bound into the container; None binds the Docker socket and `/work`.
    container_volumes: Sequence[str] | None = None
    #: Harbor and Batch plugin runners launch containers over the Docker socket and
    #: isolate workload traffic in a separate cgroup slice.
    isolate_workload_metadata: bool = False
    team_operator: bool = False


#: Batch's task exit code when the Spot VM was preempted.
PREEMPTION_EXIT_CODE = 50001
#: How a task's status event names the machine the task was given.
_TASK_MACHINE = re.compile(r"\bzones/([a-z0-9-]+)/instances/(\d+)")
SPOT_PREEMPTION_RETRIES = 2


@dataclass(frozen=True, slots=True)
class PreemptedSlice:
    """One Spot task execution ended by preemption (exit 50001)."""

    running_at: datetime | None
    ended_at: datetime | None


@dataclass(frozen=True, slots=True)
class TaskPreemptions:
    """Preempted slices and final execution state from a Spot task's events."""

    preempted_slices: tuple[PreemptedSlice, ...] = ()
    final_preempted: bool = False
    final_running_at: datetime | None = None


def parse_task_preemptions(events: Sequence[Any]) -> TaskPreemptions:
    """Split a Batch task's status events into exit-50001 slices and its final run."""
    slices: list[PreemptedSlice] = []
    cur_running_at: datetime | None = None
    last_was_preemption = False
    states = batch_v1.TaskStatus.State
    for event in events:
        when = getattr(event, "event_time", None)
        stamp = (
            when.replace(tzinfo=UTC)
            if isinstance(when, datetime) and when.tzinfo is None
            else when
            if isinstance(when, datetime)
            else None
        )
        desc = getattr(event, "description", "") or ""
        state = getattr(event, "task_state", None)
        execution = getattr(event, "task_execution", None)
        exit_code = getattr(execution, "exit_code", 0) or 0
        if exit_code == PREEMPTION_EXIT_CODE:
            if not last_was_preemption:
                slices.append(PreemptedSlice(cur_running_at, stamp))
                cur_running_at = None
                last_was_preemption = True
        elif "to ASSIGNED" in desc or state == states.ASSIGNED:
            last_was_preemption = False
        elif "to RUNNING" in desc or state == states.RUNNING:
            if cur_running_at is None:
                cur_running_at = stamp
            last_was_preemption = False
        elif "to SUCCEEDED" in desc or state == states.SUCCEEDED or exit_code:
            last_was_preemption = False
    if last_was_preemption:
        final = slices.pop()
        return TaskPreemptions(tuple(slices), True, final.running_at)
    if slices:
        return TaskPreemptions(tuple(slices), False, cur_running_at)
    return TaskPreemptions()


class BatchJobExists(Exception):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


class BatchJobMissing(Exception):
    pass


class SecretVersionMissing(NotFound):
    """Secret or version does not exist in Secret Manager."""


@runtime_checkable
class BatchClient(Protocol):
    async def create_job(self, request: BatchJobRequest) -> BatchJobView: ...

    async def get_job(self, name: str) -> BatchJobView: ...

    async def spot_preempted(self, name: str) -> bool:
        """Read the one failed Spot task for its structured exit code."""
        ...

    async def task_preemptions(self, name: str) -> TaskPreemptions | None:
        """Read task 0 of *name* for exit-50001 slices; None if task is gone."""
        ...

    async def machine_started(self, name: str) -> datetime | None:
        """When Google began billing the machine of task group *name*; None if it
        does not say."""
        ...

    async def cancel_job(self, name: str) -> None: ...

    async def delete_job(self, name: str) -> None: ...

    async def list_jobs(
        self, label_filter: str, *, regions: Sequence[str]
    ) -> list[BatchJobView]:
        """The union over every region given, each view tagged with its region."""
        ...


@dataclass(frozen=True, slots=True)
class ReservationHold:
    name: str
    zone: str
    machine_type: str
    #: When Compute created it; set only when `find()` recovers one a crash
    #: left behind, so the caller can restore its true acquisition time (fpFEU).
    created_at: datetime | None = None


@runtime_checkable
class ReservationClient(Protocol):
    """One-VM on-demand reservations: a 15 s answer instead of a blind wait."""

    async def find(self, name: str) -> ReservationHold | None: ...

    async def reserve(
        self, name: str, *, zone: str, machine_type: str
    ) -> ReservationHold | None: ...

    async def release(self, name: str, *, zone: str) -> None: ...

    async def in_use_count(self, name: str, *, zone: str) -> int:
        """VMs currently consuming the hold; 0 once it no longer exists."""
        ...

    async def list_reservations(self, prefix: str) -> list[tuple[str, str]]: ...


@runtime_checkable
class SecretClient(Protocol):
    async def ensure_secret(
        self,
        secret_id: str,
        payload: bytes,
        *,
        accessor: str | None,
        labels: dict[str, str],
        allow_version_add: bool = False,
        existing_version: str | None = None,
    ) -> str:
        """Ensure *secret_id* has this payload and return its version, an old one only
        if exactly equal. *accessor* may read it beside the worker, None nobody else."""
        ...

    async def read_secret_version(self, name: str) -> bytes:
        """Read one secret version payload by resource name."""
        ...

    async def resolve_secret_version(self, name: str) -> tuple[str, bytes]:
        """Read one secret version and return `(concrete_version_name, payload)`."""
        ...

    async def promote_secret(
        self, secret_id: str, payload: bytes, *, expected_prior: bytes
    ) -> str:
        """Add *payload* onto existing *secret_id* from *expected_prior* or reuse
        equal latest; never creates a missing secret or edits IAM policy."""
        ...

    async def delete_secret(self, secret_id: str) -> None: ...

    async def list_secret_ids(self, prefix: str) -> list[str]: ...


def _event(raw: Any) -> BatchEvent:
    when = raw.event_time
    stamp = (
        when.replace(tzinfo=UTC)
        if isinstance(when, datetime) and when.tzinfo is None
        else when
    )
    return BatchEvent(type=str(raw.type_), time=stamp, description=str(raw.description))


def _parse_gce_timestamp(raw: str) -> datetime | None:
    """Compute's RFC3339 `creationTimestamp` string, or None if unparseable."""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def region_of(job_name: str) -> str | None:
    """`projects/{p}/locations/{region}/jobs/{id}` -> region, else None."""
    parts = job_name.split("/")
    if len(parts) >= 4 and parts[2] == "locations":
        return parts[3]
    return None


def _time(job: Any, name: str) -> datetime | None:
    """The job's time field *name* with a zone, or None when Batch left it empty."""
    value = getattr(job, name, None)
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _machine(job: Any) -> BatchMachine | None:
    """The machine *job* got, by its status; before that names one, the one its own
    allocation policy asks for."""
    allocation = job.allocation_policy
    # Google takes one policy for a job (`Only instances[0] is supported now`).
    asked = allocation.instances[0].policy if allocation.instances else None
    got = next((i for g in job.status.task_groups.values() for i in g.instances), None)
    named = [m for m in (got, asked) if m]
    machine_type = next((m.machine_type for m in named if m.machine_type), None)
    if machine_type is None:
        return None
    # Google attaches the policy's accelerators to every VM, whatever type it names.
    if asked and asked.accelerators and gpu_of(machine_type) is None:
        gpu = asked.accelerators[0]
        machine_type = attached_shape(machine_type, gpu.type_, gpu.count)
    model = next((m.provisioning_model for m in named if m.provisioning_model), None)
    models = batch_v1.AllocationPolicy.ProvisioningModel
    if model == models.PREEMPTIBLE:  # the older name of what Google now runs as spot
        model = models.SPOT
    # Any entry gives the region: Google takes one region, or zones of one, per job.
    where = next(iter(allocation.location.allowed_locations), None)
    kind, _, place = (where or "").rpartition("/")
    networks = allocation.network.network_interfaces
    return BatchMachine(
        machine_type=machine_type,
        region=(place.rpartition("-")[0] if kind.endswith("zones") else place)
        or region_of(str(job.name)),
        # One this library does not know yet comes as its bare number.
        provisioning_model=str(getattr(model, "name", model or "STANDARD")),
        boot_disk_gib=next(
            (m.boot_disk.size_gb for m in named if m.boot_disk.size_gb), None
        ),
        external_ip=not networks or not networks[0].no_external_ip_address,
    )


def _view(job: Any) -> BatchJobView:
    state = batch_v1.JobStatus.State(job.status.state).name
    name = str(job.name)
    return BatchJobView(
        name=name,
        uid=str(job.uid),
        state=state,
        labels=dict(job.labels),
        create_time=_time(job, "create_time"),
        events=tuple(_event(e) for e in job.status.status_events),
        region=region_of(name),
        update_time=_time(job, "update_time"),
        task_group=job.task_groups[0].name
        if getattr(job, "task_groups", None)
        else None,
        machine=_machine(job),
    )


class GoogleBatchClient:
    def __init__(self, *, project: str, region: str, credentials: Any) -> None:
        """Batch jobs in `project`, submitted as the worker (`worker_credentials`)."""
        # `region` is only the default for callers that name none (KTD2).
        self._project = project
        self._default_region = region
        self._credentials = credentials
        self._client = batch_v1.BatchServiceClient(credentials=credentials)

    async def close(self) -> None:
        await asyncio.to_thread(self._client.transport.close)

    def _parent(self, region: str | None) -> str:
        return f"projects/{self._project}/locations/{region or self._default_region}"

    def _build(self, request: BatchJobRequest) -> batch_v1.Job:
        """The Batch job for `request`: one container on one VM, using the request's
        own Docker options and volumes when it gives them."""
        labels = dict(request.labels)
        for label_name, value, kind in (
            (USER_LABEL, request.user_id, "user"),
            (ORGANIZATION_LABEL, request.organization_id, "organization"),
        ):
            if value is not None and _LABEL_VALUE.fullmatch(value):
                labels[label_name] = value
            elif value is not None:
                # Batch refuses a job over a rejected label, so invalid ids are omitted.
                logger.warning(
                    "%s carries no %s: its %s id is outside the ASCII label pattern",
                    request.job_id,
                    label_name,
                    kind,
                )
        container = batch_v1.Runnable.Container(
            image_uri=request.image,
            commands=list(request.args),
            entrypoint=request.entrypoint or "",
            # The VM's Docker daemon is the Harbor provider; the runner drives
            # it over the socket and never runs privileged itself. `/work` is
            # bind-mounted at the same path on host and container because the
            # daemon resolves Harbor's log-dir bind mounts on the host.
            volumes=[
                "/var/run/docker.sock:/var/run/docker.sock",
                f"{WORK_DIR}:{WORK_DIR}",
            ]
            if request.container_volumes is None
            else list(request.container_volumes),
            # 454: the host network is outside DOCKER-USER; the runner keeps the token.
            options=(
                f"{request.container_options} --cgroup-parent={RUNNER_SLICE}"
                if request.isolate_workload_metadata
                else request.container_options
            ),
        )
        refresh = batch_v1.Runnable(
            script=batch_v1.Runnable.Script(text=HOST_CA_REFRESH)
        )
        guard = batch_v1.Runnable(script=batch_v1.Runnable.Script(text=METADATA_GUARD))
        runnable = batch_v1.Runnable(container=container)
        gpu = gpu_of(request.machine_type)
        runnables = [refresh]
        if gpu is not None:
            # Before the guard: registering the NVIDIA runtime restarts dockerd.
            setup = batch_v1.Runnable.Script(text=GPU_HOST_SETUP)
            runnables.append(batch_v1.Runnable(script=setup))
        if request.isolate_workload_metadata:
            script = (
                Path(__file__)
                .with_name("metadata_guard.py")
                .read_text(encoding="utf-8")
            )
            runnables.append(
                batch_v1.Runnable(script=batch_v1.Runnable.Script(text=script))
            )
        # Install the bridge rule after the host guard's required Docker restart.
        runnables.extend((guard, runnable))
        environment = batch_v1.Environment(
            variables=dict(request.plain_env),
            secret_variables=dict(request.secret_env),
        )
        spot = request.provisioning_model == "SPOT" and not request.team_operator
        task = batch_v1.TaskSpec(
            runnables=runnables,
            environment=environment,
            max_run_duration={"seconds": request.max_run_seconds},
            # Spot: rerun only after VM preemption (Batch exit 50001); an
            # ordinary Harbor failure is never retried on either model.
            max_retry_count=SPOT_PREEMPTION_RETRIES if spot else 0,
            lifecycle_policies=(
                [
                    batch_v1.LifecyclePolicy(
                        action=batch_v1.LifecyclePolicy.Action.RETRY_TASK,
                        action_condition=batch_v1.LifecyclePolicy.ActionCondition(
                            exit_codes=[PREEMPTION_EXIT_CODE]
                        ),
                    )
                ]
                if spot
                else []
            ),
        )
        group = batch_v1.TaskGroup(task_spec=task, task_count=1, parallelism=1)
        # Inline policy, not a template: machine type, spot, and boot image are
        # per job (a template silently pins the machine type).
        policy = batch_v1.AllocationPolicy.InstancePolicy(
            machine_type=machine_of(request.machine_type),
            provisioning_model=getattr(
                batch_v1.AllocationPolicy.ProvisioningModel, request.provisioning_model
            ),
            boot_disk=batch_v1.AllocationPolicy.Disk(
                image=request.boot_image,
                size_gb=request.boot_disk_gb,
                type_="pd-balanced",
            ),
        )
        if request.reservation:
            # Exact binding (KTD1): the hold is inserted with
            # `specific_reservation_required`, so only a job naming it consumes it.
            policy.reservation = request.reservation
        if gpu is not None and gpu.offering.attached:
            policy.accelerators = [
                batch_v1.AllocationPolicy.Accelerator(
                    type_=gpu.offering.accelerator, count=gpu.gpus
                )
            ]
        instance = batch_v1.AllocationPolicy.InstancePolicyOrTemplate(
            policy=policy, install_gpu_drivers=gpu is not None
        )
        allocation = batch_v1.AllocationPolicy(
            instances=[instance],
            service_account=batch_v1.ServiceAccount(email=request.service_account),
            labels=labels,
        )
        if request.zone:
            allocation.location = batch_v1.AllocationPolicy.LocationPolicy(
                allowed_locations=[f"zones/{request.zone}"]
            )
        if request.network and request.subnetwork:
            allocation.network = batch_v1.AllocationPolicy.NetworkPolicy(
                network_interfaces=[
                    batch_v1.AllocationPolicy.NetworkInterface(
                        network=request.network,
                        subnetwork=request.subnetwork,
                        no_external_ip_address=not request.external_ip,
                    )
                ]
            )
        return batch_v1.Job(
            task_groups=[group],
            allocation_policy=allocation,
            labels=labels,
            logs_policy=batch_v1.LogsPolicy(
                destination=batch_v1.LogsPolicy.Destination.CLOUD_LOGGING
            ),
            notifications=[
                batch_v1.JobNotification(
                    pubsub_topic=request.notification_topic,
                    message=batch_v1.JobNotification.Message(
                        type_=batch_v1.JobNotification.Type.JOB_STATE_CHANGED
                    ),
                )
            ]
            if request.notification_topic
            else [],
        )

    async def create_job(self, request: BatchJobRequest) -> BatchJobView:
        job = self._build(request)
        parent = self._parent(request.region)

        def _run() -> Any:
            try:
                return self._client.create_job(
                    batch_v1.CreateJobRequest(
                        parent=parent, job_id=request.job_id, job=job
                    )
                )
            except AlreadyExists as exc:
                raise BatchJobExists(f"{parent}/jobs/{request.job_id}") from exc

        return _view(await asyncio.to_thread(_run))

    async def get_job(self, name: str) -> BatchJobView:
        def _run() -> Any:
            try:
                return self._client.get_job(name=name)
            except NotFound as exc:
                raise BatchJobMissing(name) from exc

        return _view(await asyncio.to_thread(_run))

    async def spot_preempted(self, name: str) -> bool:
        """Only a task status event, not free-form job text, identifies exit 50001."""
        try:
            task = await asyncio.to_thread(
                self._client.get_task, name=f"{name}/tasks/0"
            )
        except NotFound:
            return False
        return any(
            event.task_execution.exit_code == PREEMPTION_EXIT_CODE
            for event in task.status.status_events
        )

    async def task_preemptions(self, name: str) -> TaskPreemptions | None:
        """Parse exit-50001 slices from task 0 of *name*; None when missing."""
        try:
            task = await asyncio.to_thread(
                self._client.get_task, name=f"{name}/tasks/0"
            )
        except NotFound:
            return None
        return parse_task_preemptions(task.status.status_events)

    async def machine_started(self, name: str) -> datetime | None:
        """The end of the machine's create, about a minute before the job is RUNNING.
        Compute keeps that operation for days after the machine is deleted."""

        def _run() -> datetime | None:
            """Read the task for its first machine, then that machine's create."""
            try:
                task = self._client.get_task(name=f"{name}/tasks/0")
            except NotFound:
                return None
            events = task.status.status_events
            # Review finding shown invalid: a preempted task reruns on another machine,
            # but `event_times` takes the first RUNNING, and the first machine is its.
            named = (_TASK_MACHINE.search(event.description or "") for event in events)
            machine = next((found for found in named if found is not None), None)
            if machine is None:
                return None
            zone, instance = machine.groups()
            from google.cloud import compute_v1

            transport = partial(compute_rest_transport, compute_v1.ZoneOperationsClient)
            with compute_v1.ZoneOperationsClient(
                credentials=self._credentials, transport=transport
            ) as operations:
                created = operations.list(
                    compute_v1.ListZoneOperationsRequest(
                        project=self._project,
                        zone=zone,
                        filter=f'(targetId = {instance}) (operationType = "insert")',
                    ),
                    # The client's own is 600 s of retries, and a run's look waits here.
                    retry=None,
                    timeout=60.0,
                )
                ends = (_parse_gce_timestamp(create.end_time) for create in created)
                return next((end for end in ends if end is not None), None)

        return await asyncio.to_thread(_run)

    async def cancel_job(self, name: str) -> None:
        def _run() -> None:
            try:
                self._client.cancel_job(name=name)
            except NotFound as exc:
                raise BatchJobMissing(name) from exc

        await asyncio.to_thread(_run)

    async def delete_job(self, name: str) -> None:
        def _run() -> None:
            try:
                self._client.delete_job(name=name)
            except NotFound:
                return

        await asyncio.to_thread(_run)

    async def list_jobs(
        self, label_filter: str, *, regions: Sequence[str]
    ) -> list[BatchJobView]:
        """List matching jobs across *regions* concurrently, in region order."""

        def _list_region(region: str) -> list[BatchJobView]:
            """Fetch every matching job page in one *region*."""
            request = batch_v1.ListJobsRequest(
                parent=self._parent(region), filter=label_filter
            )
            return [_view(job) for job in self._client.list_jobs(request=request)]

        tasks = [
            asyncio.create_task(asyncio.to_thread(_list_region, region))
            for region in regions
        ]
        try:
            pages = await asyncio.gather(*tasks)
        except BaseException:
            # The other regions finish before the first error to occur is raised.
            await asyncio.wait(tasks)
            raise
        return [view for page in pages for view in page]


def read_secret_version(version: str) -> str:
    """Fetch a role payload inside the VM without exposing it to Batch agent logging."""
    client = secretmanager.SecretManagerServiceClient()
    try:
        response = client.access_secret_version(name=version)
        data = response.payload.data
        # Only a plain team's payload is compressed (`SecretPayload.stored`).
        if data.startswith(COMPRESSED_PREFIX):
            data = lzma.decompress(data)
        # A secret stored before 2026-12-24 is packed by zlib.
        elif data.startswith(b"x\xda"):
            data = zlib.decompress(data)
        return data.decode("utf-8")
    finally:
        client.transport.close()


#: Secret Manager answered 503 once while a run's secret was written (2026-11-09,
#: analysis 9ae5fcd9), failing a launch that had not started; each call is repeatable.
_SECRET_RETRY = api_retry.Retry(
    predicate=api_retry.if_transient_error, initial=1.0, maximum=8.0, timeout=60.0
)


class GoogleSecretClient:
    def __init__(self, *, project: str, credentials: Any, worker_email: str) -> None:
        """Per-job secrets in `project`, owned by the worker account `worker_email`."""
        self._project = project
        self._worker_email = worker_email
        self._client = secretmanager.SecretManagerServiceClient(credentials=credentials)

    async def close(self) -> None:
        await asyncio.to_thread(self._client.transport.close)

    async def ensure_secret(
        self,
        secret_id: str,
        payload: bytes,
        *,
        accessor: str | None,
        labels: dict[str, str],
        allow_version_add: bool = False,
        existing_version: str | None = None,
    ) -> str:
        """Ensure exact payloads, or grant access to one existing version in place."""
        parent = f"projects/{self._project}"
        name = f"{parent}/secrets/{secret_id}"

        def _run() -> str:
            """Check a held version before changing IAM, without recreating it."""
            if existing_version is not None:
                prefix = f"{name}/versions/"
                if (
                    not existing_version.startswith(prefix)
                    or not existing_version.removeprefix(prefix).isdigit()
                ):
                    raise ValueError("expected a concrete version of the held secret")
                held = self._client.access_secret_version(
                    request={"name": existing_version}
                )
                if not hmac.compare_digest(bytes(held.payload.data), payload):
                    raise ValueError(f"secret {secret_id} payload conflicts")
            else:
                with contextlib.suppress(AlreadyExists):
                    self._client.create_secret(
                        parent=parent,
                        secret_id=secret_id,
                        secret=secretmanager.Secret(
                            replication=secretmanager.Replication(
                                automatic=secretmanager.Replication.Automatic()
                            ),
                            labels=labels,
                        ),
                    )
            policy = self._client.get_iam_policy(request={"resource": name})
            members = {
                f"serviceAccount:{email}"
                for email in (accessor, self._worker_email)
                if email is not None
            }
            role = "roles/secretmanager.secretAccessor"
            binding = next((b for b in policy.bindings if b.role == role), None)
            changed = False
            if binding is None:
                policy.bindings.add(role=role, members=sorted(members))
                changed = True
            elif missing := sorted(members - set(binding.members)):
                binding.members.extend(missing)
                changed = True
            if existing_version is None and allow_version_add and accessor is not None:
                role = "roles/secretmanager.secretVersionAdder"
                member = f"serviceAccount:{accessor}"
                binding = next((b for b in policy.bindings if b.role == role), None)
                if binding is None:
                    policy.bindings.add(role=role, members=[member])
                    changed = True
                elif member not in binding.members:
                    binding.members.append(member)
                    changed = True
            if changed:
                self._client.set_iam_policy(
                    request={"resource": name, "policy": policy}
                )
            if existing_version is not None:
                return existing_version
            latest_name = f"{name}/versions/latest"
            try:
                latest = self._client.access_secret_version(
                    request={"name": latest_name}
                )
            except NotFound:
                latest = None
            if latest is not None:
                if not hmac.compare_digest(bytes(latest.payload.data), payload):
                    raise ValueError(f"secret {secret_id} payload conflicts")
                return str(latest.name)
            version = self._client.add_secret_version(
                parent=name, payload=secretmanager.SecretPayload(data=payload)
            )
            return str(version.name)

        # Retried whole, not per call: create tolerates AlreadyExists, the policy is
        # re-read so its etag is fresh, and an equal latest payload is reused, so a
        # pass after a 503 that had written finds that version; a payload that
        # differs conflicts with or without the retry.
        try:
            return await asyncio.to_thread(_SECRET_RETRY(_run))
        except NotFound as exc:
            if existing_version is None:
                raise
            raise SecretVersionMissing(existing_version) from exc

    async def resolve_secret_version(self, name: str) -> tuple[str, bytes]:
        """Read one version as the worker and return `(version_name, payload)`."""

        def _run() -> tuple[str, bytes]:
            """Access *name* and map `NotFound` to `SecretVersionMissing`."""
            try:
                result = self._client.access_secret_version(request={"name": name})
            except NotFound as exc:
                raise SecretVersionMissing(name) from exc
            return str(result.name), bytes(result.payload.data)

        return await asyncio.to_thread(_SECRET_RETRY(_run))

    async def read_secret_version(self, name: str) -> bytes:
        """Read one version payload as the worker via `resolve_secret_version`."""
        _, data = await self.resolve_secret_version(name)
        return data

    async def promote_secret(
        self, secret_id: str, payload: bytes, *, expected_prior: bytes
    ) -> str:
        """Promote an existing job secret from *expected_prior* to *payload* without
        recreating deleted secrets or modifying IAM policy."""
        name = f"projects/{self._project}/secrets/{secret_id}"
        latest_name = f"{name}/versions/latest"

        def _run() -> str:
            """Verify latest matches *payload* or *expected_prior*, then add version."""
            try:
                latest = self._client.access_secret_version(
                    request={"name": latest_name}
                )
            except NotFound as exc:
                raise SecretVersionMissing(secret_id) from exc
            current = bytes(latest.payload.data)
            if hmac.compare_digest(current, payload):
                return str(latest.name)
            if not hmac.compare_digest(current, expected_prior):
                raise ValueError(f"secret {secret_id} payload conflicts")
            version = self._client.add_secret_version(
                parent=name, payload=secretmanager.SecretPayload(data=payload)
            )
            return str(version.name)

        return await asyncio.to_thread(_SECRET_RETRY(_run))

    async def delete_secret(self, secret_id: str) -> None:
        name = f"projects/{self._project}/secrets/{secret_id}"

        def _run() -> None:
            try:
                self._client.delete_secret(name=name)
            except NotFound:
                return

        await asyncio.to_thread(_SECRET_RETRY(_run))

    async def list_secret_ids(self, prefix: str) -> list[str]:
        """List secret ids starting with *prefix*, filtering server-side first."""

        def _run() -> list[str]:
            """Query Secret Manager with a substring filter and confirm the prefix."""
            request: dict[str, str] = {"parent": f"projects/{self._project}"}
            if prefix:
                request["filter"] = f'name:"{prefix}"'
            ids: list[str] = []
            for secret in self._client.list_secrets(request=request):
                secret_id = str(secret.name).rsplit("/", 1)[-1]
                if secret_id.startswith(prefix):
                    ids.append(secret_id)
            return ids

        return await asyncio.to_thread(_SECRET_RETRY(_run))


def _held_shape(properties: Any) -> str:
    """A recovered hold's shape, its attached accelerator spelled back on, so a
    crash between reserve and create never recreates the VM without its GPU."""
    machine_type = str(properties.machine_type)
    if gpu_of(machine_type) is not None:
        return machine_type  # a G2 type implies its L4s, listed or not
    for accelerator in properties.guest_accelerators or []:
        # Compute may answer a full or partial URL; the shape names the bare type.
        name = str(accelerator.accelerator_type).rsplit("/", 1)[-1]
        return attached_shape(machine_type, name, accelerator.accelerator_count)
    return machine_type


#: Compute's stockout markers in a failed reservation insert.
_NO_CAPACITY_MARKS = (
    "ZONE_RESOURCE_POOL_EXHAUSTED",
    "RESOURCE_POOL_EXHAUSTED",
    "STOCKOUT",
)


class GoogleReservationClient:
    def __init__(self, *, project: str, credentials: Any) -> None:
        """Compute reservations in `project`, made as the worker."""
        from google.cloud import compute_v1

        self._project = project
        self._compute = compute_v1
        self._client = compute_v1.ReservationsClient(
            credentials=credentials,
            transport=partial(compute_rest_transport, compute_v1.ReservationsClient),
        )

    async def close(self) -> None:
        await asyncio.to_thread(self._client.transport.close)

    async def find(self, name: str) -> ReservationHold | None:
        """The reservation of that name in any zone (crash recovery), or None."""
        pages = await asyncio.to_thread(
            self._client.aggregated_list, project=self._project
        )
        for scope, scoped in pages:
            for r in scoped.reservations or []:
                if r.name == name:
                    return ReservationHold(
                        name=name,
                        zone=scope.rsplit("/", 1)[-1],
                        machine_type=_held_shape(
                            r.specific_reservation.instance_properties
                        ),
                        # fpFEU: Compute's own timestamp, not the moment we noticed it.
                        created_at=_parse_gce_timestamp(r.creation_timestamp),
                    )
        return None

    async def reserve(
        self, name: str, *, zone: str, machine_type: str
    ) -> ReservationHold | None:
        c = self._compute
        properties = c.AllocationSpecificSKUAllocationReservedInstanceProperties(
            machine_type=machine_of(machine_type)
        )
        gpu = gpu_of(machine_type)
        if gpu is not None and gpu.offering.attached:
            # The hold must match the VM Batch binds to it, accelerators included.
            properties.guest_accelerators = [
                c.AcceleratorConfig(
                    accelerator_type=gpu.offering.accelerator,
                    accelerator_count=gpu.gpus,
                )
            ]
        reservation = c.Reservation(
            name=name,
            specific_reservation=c.AllocationSpecificSKUReservation(
                count=1, instance_properties=properties
            ),
            # Exclusive: a foreign VM in the zone cannot consume the hold (KTD1).
            specific_reservation_required=True,
        )
        try:
            op = await asyncio.to_thread(
                self._client.insert,
                project=self._project,
                zone=zone,
                reservation_resource=reservation,
            )
            await asyncio.to_thread(op.result, timeout=120)
        except Exception as exc:  # noqa: BLE001 -- stockout is an answer, not a fault
            text = str(exc)
            if any(mark in text for mark in _NO_CAPACITY_MARKS):
                return None
            if "already exists" in text.lower():
                return await self.find(name)  # adopt what a crash left behind
            raise
        return ReservationHold(name=name, zone=zone, machine_type=machine_type)

    async def release(self, name: str, *, zone: str) -> None:
        from google.api_core.exceptions import NotFound

        try:
            op = await asyncio.to_thread(
                self._client.delete, project=self._project, zone=zone, reservation=name
            )
            await asyncio.to_thread(op.result, timeout=120)
        except NotFound:
            return

    async def in_use_count(self, name: str, *, zone: str) -> int:
        try:
            reservation = await asyncio.to_thread(
                self._client.get, project=self._project, zone=zone, reservation=name
            )
        except NotFound:
            return 0
        return int(reservation.specific_reservation.in_use_count)

    async def list_reservations(self, prefix: str) -> list[tuple[str, str]]:
        """List `(name, zone)` reservations matching *prefix*, filtered server-side."""
        found: list[tuple[str, str]] = []
        kwargs: dict[str, Any] = {"project": self._project}
        if prefix:
            safe = re.sub(r"([.^$*+?()[\]{}|\\])", r"\\\1", prefix)
            kwargs["filter"] = f'name eq "^{safe}.*"'
        request = self._compute.AggregatedListReservationsRequest(**kwargs)
        pages = await asyncio.to_thread(self._client.aggregated_list, request=request)
        for scope, scoped in pages:
            for reservation in scoped.reservations or []:
                if reservation.name.startswith(prefix):
                    found.append((reservation.name, scope.rsplit("/", 1)[-1]))
        return found
