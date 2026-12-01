"""GPU tasks on GCP Batch: the smallest declared GPU that fits, never a CPU VM.

The fixture is worldauditbench-threejs's own task.toml (87 tasks, each `gpus = 1`,
`gpu_types = ["T4", "L4"]`); Harbor's Docker environment wires the GPU in the VM.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from ge_core.adapters.gcp_batch_runner import (
    GcpBatchRefused,
    GcpBatchRunner,
    gpu_reasons,
    preflight_reasons,
)
from ge_core.gcp_batch.client import (
    GPU_HOST_SETUP,
    HOST_CA_REFRESH,
    METADATA_GUARD,
    BatchJobRequest,
    GoogleBatchClient,
    GoogleReservationClient,
)
from ge_core.gcp_batch.gpus import (
    GLOBAL_GPUS_METRIC,
    GPU_OFFERINGS,
    GpuRequest,
    GpuUnavailable,
    gpu_of,
    gpu_shapes,
    machine_of,
    task_gpu_requests,
)
from ge_core.gcp_batch.handle import GcpBatchHandle
from ge_core.gcp_batch.machine_types import (
    MachineShape,
    machine_shape,
    machine_vcpus,
    quota_metric_for,
)
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.placement import (
    CapacityClient,
    PlacementCandidate,
    PlacementConfigError,
    binding_metric,
    declared_fallback,
    eligible_candidates,
    phase_placement,
    phase_shapes,
)
from ge_core.gcp_batch.testing import (
    REGION,
    FakeReservations,
    Harness,
    batch_settings,
)
from ge_core.ports.runner import RunStatus

FIXTURES = Path(__file__).parent / "fixtures" / "worldauditbench_threejs"
TASK_TOML = (FIXTURES / "task.toml").read_text()
T4 = "n1-standard-4+nvidia-tesla-t4:1"
L4 = "g2-standard-4"
A100 = "a2-ultragpu-1g"
A100_GPUS = {"agent": {"count": 1, "types": ["A100-80GB"]}}
A100_40GB = "a2-highgpu-1g"
#: What admission writes for a worldauditbench task (`JobSubmission.sandbox_gpus`).
WORLD_GPUS = {"agent": {"count": 1, "types": ["T4", "L4"]}}


# --- the registry: declared types -> shapes -----------------------------------


def test_task_toml_declares_agent_gpus_only() -> None:
    """The world sidecar needs the GPU; the verifier declares `gpus = 0`."""
    assert task_gpu_requests(TASK_TOML) == {
        "agent": GpuRequest(count=1, types=("T4", "L4"))
    }


def test_a_cpu_task_declares_no_gpus() -> None:
    cpu = TASK_TOML.replace("gpus = 1\n", "gpus = 0\n")
    assert task_gpu_requests(cpu) == {}


def test_shapes_follow_the_tasks_type_order() -> None:
    """T4 on the smallest N1 that keeps today's 4 vCPUs, then L4 on G2."""
    assert gpu_shapes(GpuRequest(count=1, types=("T4", "L4")), vcpus=4) == [T4, L4]
    assert gpu_shapes(GpuRequest(count=1, types=("L4", "T4")), vcpus=4) == [L4, T4]


def test_no_declared_types_means_t4_then_l4_and_never_an_a100() -> None:
    """An A100 is used only when a task names it, even as a later fallback."""
    assert gpu_shapes(GpuRequest(count=1), vcpus=4) == [T4, L4]
    assert gpu_shapes(GpuRequest(count=8), vcpus=4) == ["g2-standard-96"]
    with pytest.raises(GpuUnavailable, match="1 x T4/L4 with 33 vCPUs"):
        gpu_shapes(GpuRequest(count=1), vcpus=33)


def test_unregistered_types_are_skipped_and_none_left_refuses() -> None:
    assert gpu_shapes(GpuRequest(count=1, types=("H100", "l4")), vcpus=4) == [L4]
    with pytest.raises(GpuUnavailable, match="H100"):
        gpu_shapes(GpuRequest(count=1, types=("H100",)), vcpus=4)


def test_gpu_count_and_vcpus_pick_the_smallest_machine_that_holds_them() -> None:
    assert gpu_shapes(GpuRequest(count=2, types=("L4",)), vcpus=4) == ["g2-standard-24"]
    assert gpu_shapes(GpuRequest(count=1, types=("T4",)), vcpus=6) == [
        "n1-standard-8+nvidia-tesla-t4:1"
    ]


def test_shapes_read_back_their_gpus() -> None:
    t4, l4 = gpu_of(T4), gpu_of(L4)
    assert t4 is not None and (t4.gpu_type, t4.gpus) == ("T4", 1)
    assert l4 is not None and (l4.gpu_type, l4.gpus) == ("L4", 1)
    assert gpu_of("n2-standard-4") is None
    assert machine_of(T4) == "n1-standard-4" and machine_of(L4) == L4


@pytest.mark.parametrize("name", ["A100-80GB", "a100-80gb", "nvidia-a100-80gb"])
def test_a100_80gb_matches_its_names(name: str) -> None:
    """A100-80GB, a100-80gb and nvidia-a100-80gb select a2-ultragpu-1g."""
    assert gpu_shapes(GpuRequest(count=1, types=(name,)), vcpus=4) == [A100]


@pytest.mark.parametrize("name", ["A100", "a100", "nvidia-tesla-a100"])
def test_bare_a100_is_not_the_80gb_offering(name: str) -> None:
    """The bare name A100 is the 40GB offering on a2-highgpu, never a2-ultragpu."""
    assert gpu_shapes(GpuRequest(count=1, types=(name,)), vcpus=4) == [A100_40GB]


def test_a100_takes_the_smallest_a2_type_that_holds_it() -> None:
    """12 vCPUs come with each A100 up to 8 GPUs; 16 take a2-megagpu-16g's 96."""
    for count in (2, 4, 8):
        assert gpu_shapes(GpuRequest(count=count, types=("A100",)), vcpus=4) == [
            f"a2-highgpu-{count}g"
        ]
    assert gpu_shapes(GpuRequest(count=16, types=("A100",)), vcpus=96) == [
        "a2-megagpu-16g"
    ]
    with pytest.raises(GpuUnavailable, match="1 x A100 with 13 vCPUs"):
        gpu_shapes(GpuRequest(count=1, types=("A100",)), vcpus=13)
    with pytest.raises(GpuUnavailable, match="16 x A100 with 97 vCPUs"):
        gpu_shapes(GpuRequest(count=16, types=("A100",)), vcpus=97)


def test_a100_reads_back_its_shape_size_quota_and_zones() -> None:
    """a2-highgpu sizes as GCP describes them, on the A100 rows and selling zones."""
    gpu = gpu_of("a2-highgpu-4g")
    assert gpu is not None and (gpu.gpu_type, gpu.gpus) == ("A100", 4)
    assert gpu.quota_metric("STANDARD") == "NVIDIA_A100_GPUS"
    assert gpu.quota_metric("SPOT") == "PREEMPTIBLE_NVIDIA_A100_GPUS"
    assert machine_vcpus("a2-highgpu-8g") == 96
    assert machine_shape(A100_40GB) == MachineShape(12, 87040)
    assert machine_shape("a2-highgpu-8g") == MachineShape(96, 696320)
    assert machine_shape(A100) == MachineShape(12, 174080)
    mega = gpu_of("a2-megagpu-16g")
    assert mega is not None and (mega.gpu_type, mega.gpus) == ("A100", 16)
    assert machine_shape("a2-megagpu-16g") == MachineShape(96, 1392640)
    assert gpu.offering.zones == (
        "us-central1-a",
        "us-central1-b",
        "us-central1-c",
        "us-central1-f",
        "us-east1-b",
        "us-west1-b",
        "us-west3-b",
        "us-west4-b",
    )


def test_no_registry_row_can_change_the_shared_type_zones() -> None:
    """Every row's `type_zones` is read-only, so the default all rows share stays
    empty and no row's write moves another row's zones."""
    for offering in GPU_OFFERINGS.values():
        with pytest.raises(TypeError):
            offering.type_zones["a2-highgpu-1g"] = ()  # type: ignore[index]
    assert not any(GPU_OFFERINGS[n].type_zones for n in ("T4", "L4", "A100-80GB"))


def test_a100_80gb_reads_back_its_shape_quota_and_zones() -> None:
    """A100-80GB reads back its shape, quota metrics and five zones."""
    gpu = gpu_of(A100)
    assert gpu is not None
    assert (gpu.gpu_type, gpu.gpus, gpu.offering.attached) == ("A100-80GB", 1, False)
    assert gpu.offering.accelerator == "nvidia-a100-80gb"
    assert gpu.quota_metric("STANDARD") == "NVIDIA_A100_80GB_GPUS"
    assert gpu.quota_metric("SPOT") == "PREEMPTIBLE_NVIDIA_A100_80GB_GPUS"
    assert gpu.offering.zones == (
        "us-central1-a",
        "us-central1-c",
        "us-east4-c",
        "us-east5-a",
        "us-east5-b",
    )
    assert gpu_of("a2-ultragpu-2g") is not None and gpu_of("a2-ultragpu-2g").gpus == 2
    assert gpu_shapes(GpuRequest(count=2, types=("A100-80GB",)), vcpus=4) == [
        "a2-ultragpu-2g"
    ]
    assert gpu_shapes(GpuRequest(count=4, types=("A100-80GB",)), vcpus=4) == [
        "a2-ultragpu-4g"
    ]
    assert gpu_shapes(GpuRequest(count=8, types=("A100-80GB",)), vcpus=4) == [
        "a2-ultragpu-8g"
    ]


def test_four_vcpus_place_on_a2_ultragpu_1g() -> None:
    """1 x A100-80GB is 12 vCPUs. A task that asks for 4 takes that shape."""
    assert machine_vcpus(A100) == 12
    assert machine_vcpus("a2-ultragpu-2g") == 24
    assert machine_vcpus("a2-ultragpu-4g") == 48
    assert machine_vcpus("a2-ultragpu-8g") == 96
    assert quota_metric_for(A100) is None
    assert gpu_shapes(GpuRequest(count=1, types=("A100-80GB",)), vcpus=4) == [A100]
    assert gpu_shapes(GpuRequest(count=1, types=("A100-80GB",)), vcpus=12) == [A100]
    settings, requested = phase_placement(_settings(), {"gpus": A100_GPUS})
    assert requested is None
    assert settings.machine_type == A100
    with pytest.raises(GpuUnavailable, match="13 vCPUs"):
        gpu_shapes(GpuRequest(count=1, types=("A100-80GB",)), vcpus=13)


def test_a2_ultragpu_rejects_a_non_ascii_digit() -> None:
    """A superscript digit is not an A2 count. It is a bad machine type."""
    with pytest.raises(PlacementConfigError, match="no numeric vCPU suffix"):
        machine_vcpus("a2-ultragpu-\u00b2g")


def test_a2_ultragpu_rejects_an_unregistered_count() -> None:
    """a2-ultragpu-3g is not a registered A100-80GB shape."""
    assert gpu_of("a2-ultragpu-3g") is None
    with pytest.raises(PlacementConfigError, match="no numeric vCPU suffix"):
        machine_vcpus("a2-ultragpu-3g")


def test_a_superscript_accelerator_count_is_a_placement_config_error() -> None:
    """A superscript attached count is PlacementConfigError, not ValueError."""
    settings = batch_settings(
        machine_type="n2-standard-4",
        fallback_machine_type=None,
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                machine_types=["n1-standard-4+nvidia-tesla-t4:\u00b2"],
            )
        ],
    )
    with pytest.raises(PlacementConfigError, match="no GPU count"):
        declared_fallback(settings, None, 1)


def test_a_malformed_accelerator_is_a_placement_config_error() -> None:
    """An unregistered accelerator is PlacementConfigError."""
    settings = batch_settings(
        machine_type="n2-standard-4",
        fallback_machine_type=None,
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                machine_types=["n1-standard-4+nvidia-nope:1"],
            )
        ],
    )
    with pytest.raises(PlacementConfigError, match="unregistered"):
        declared_fallback(settings, None, 1)


async def test_binding_metric_skips_a_region_that_does_not_sell_a100() -> None:
    """us-east1 does not sell A100-80GB, so its CPUS row is not binding."""
    settings, _ = phase_placement(_settings(), {"gpus": A100_GPUS})
    capacity = _GpuCapacity()
    capacity.region["CPUS"] = (4.0, 4.0)
    verdict = await binding_metric(settings, capacity, requested_machine_type=A100)
    assert verdict.metric is None


# --- the Batch job spec ----------------------------------------------------------


def _request(machine_type: str) -> BatchJobRequest:
    """A job request as `_job_request` builds it for one phase."""
    return BatchJobRequest(
        job_id="ge-x-agent",
        image="host/ge/runner@sha256:" + "a" * 64,
        args=["--phase", "agent"],
        secret_env={},
        plain_env={"GE_RUNNER_IMAGE": "host/ge/runner@sha256:" + "a" * 64},
        boot_image="projects/batch-custom-image/global/images/family/batch-debian-12-official",
        boot_disk_gb=50,
        provisioning_model="STANDARD",
        service_account="sa@p.iam.gserviceaccount.com",
        machine_type=machine_type,
        max_run_seconds=60,
        labels={},
        region=REGION,
    )


def _build(machine_type: str) -> Any:
    """The `batch_v1.Job` the client sends for `machine_type`."""
    client = GoogleBatchClient.__new__(GoogleBatchClient)
    return client._build(_request(machine_type))


@pytest.mark.parametrize("machine_type", ["n2-standard-4", T4])
@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
def test_harbor_batch_installs_the_host_output_guard_before_the_runner(
    tmp_path, machine_type, phase
) -> None:
    """Socket-binding launches place their trusted runner outside the guarded slice."""
    harness = Harness(tmp_path)
    request = harness.runner._job_request(
        uuid4(),
        phase,
        secret_version="fixture",
        machine_type=machine_type,
        boot_image=harness.settings.boot_image,
        provisioning_model="STANDARD",
    )
    client = GoogleBatchClient.__new__(GoogleBatchClient)
    runnables = client._build(request).task_groups[0].task_spec.runnables
    before = (
        [HOST_CA_REFRESH] if machine_type != T4 else [HOST_CA_REFRESH, GPU_HOST_SETUP]
    )
    *setup, host_guard, bridge_guard, runner = runnables
    assert [step.script.text for step in setup] == before
    assert host_guard.script.text.startswith("#!/usr/bin/python3\n")
    assert "$" not in host_guard.script.text
    assert "cgroup2fs" in host_guard.script.text
    assert "ip6tables" in host_guard.script.text
    assert not host_guard.ignore_exit_status
    assert bridge_guard.script.text == METADATA_GUARD
    assert "--network host" in runner.container.options
    assert "--cgroup-parent=gerunner.slice" in runner.container.options
    assert (
        "--cgroup-parent"
        not in _build(machine_type)
        .task_groups[0]
        .task_spec.runnables[-1]
        .container.options
    )


def test_t4_job_attaches_the_accelerator_and_installs_drivers() -> None:
    job = _build(T4)
    instance = job.allocation_policy.instances[0]
    assert instance.install_gpu_drivers is True
    assert instance.policy.machine_type == "n1-standard-4"
    [accelerator] = instance.policy.accelerators
    assert (accelerator.type_, accelerator.count) == ("nvidia-tesla-t4", 1)
    refresh, setup, guard, runner = job.task_groups[0].task_spec.runnables
    # The CA refresh and the toolkit restart dockerd, so both run before the guard.
    assert (
        refresh.script.text == HOST_CA_REFRESH and setup.script.text == GPU_HOST_SETUP
    )
    assert guard.script.text == METADATA_GUARD
    assert runner.container.image_uri.startswith("host/ge/runner")


def test_l4_job_names_the_g2_type_and_no_accelerator_block() -> None:
    job = _build(L4)
    instance = job.allocation_policy.instances[0]
    assert instance.install_gpu_drivers is True
    assert instance.policy.machine_type == "g2-standard-4"
    assert list(instance.policy.accelerators) == []
    assert len(job.task_groups[0].task_spec.runnables) == 4


def test_a100_job_names_the_a2_type_and_no_accelerator_block() -> None:
    """An A100 job names a2-ultragpu-1g and attaches no accelerator block."""
    job = _build(A100)
    instance = job.allocation_policy.instances[0]
    assert instance.install_gpu_drivers is True
    assert instance.policy.machine_type == A100
    assert list(instance.policy.accelerators) == []
    assert len(job.task_groups[0].task_spec.runnables) == 4


def test_cpu_job_refreshes_the_host_ca_bundle_then_guards_metadata() -> None:
    """A CPU job attaches no GPU and runs the CA refresh, then the metadata guard."""
    job = _build("n2-standard-4")
    instance = job.allocation_policy.instances[0]
    assert instance.install_gpu_drivers is False
    assert list(instance.policy.accelerators) == []
    refresh, guard, _runner = job.task_groups[0].task_spec.runnables
    assert refresh.script.text == HOST_CA_REFRESH
    assert guard.script.text == METADATA_GUARD


def test_every_job_refreshes_the_host_ca_bundle_before_dockerd_pulls() -> None:
    """Google's Batch image 20261016 ships ca-certificates deb12u1, which trusts emSign
    ECC Root CA - G3, and dockerd sends the registry token over TLS: refresh first."""
    for machine_type in ("n2-standard-4", T4, L4):
        first = _build(machine_type).task_groups[0].task_spec.runnables[0]
        assert first.script.text == HOST_CA_REFRESH
    assert "$" not in HOST_CA_REFRESH  # Batch expands `$` before the shell runs
    script = HOST_CA_REFRESH
    install = script.index("--only-upgrade --no-install-recommends ca-certificates")
    assert (
        script.index("update -qq") < install < script.index("systemctl restart docker")
    )


@pytest.mark.parametrize(("apt_exit", "restarted"), [(0, True), (100, False)])
def test_the_host_ca_refresh_restarts_dockerd_after_an_install_and_never_fails(
    tmp_path: Path, apt_exit: int, restarted: bool
) -> None:
    """A mirror outage keeps the image's bundle and the task runs on; a refresh that
    installed restarts dockerd so its pulls read the new bundle."""
    import subprocess

    calls = tmp_path / "calls"
    for tool, code in (("apt-get", apt_exit), ("systemctl", 0)):
        stub = tmp_path / tool
        stub.write_text(f'#!/bin/sh\necho {tool} "$@" >> {calls}\nexit {code}\n')
        stub.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    result = subprocess.run(
        ["sh", "-c", HOST_CA_REFRESH], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0
    assert ("systemctl restart docker" in calls.read_text()) is restarted
    assert ("host CA refresh was skipped" in result.stderr) is (not restarted)


def test_boot_docker_restarts_reset_start_limit_before_every_restart(
    tmp_path: Path,
) -> None:
    """Every boot step that restarts docker clears systemd's start-rate burst first."""
    import subprocess

    state = tmp_path / "burst"
    state.write_text("2")  # boot + one prior start: a restart without reset fails
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "reset-failed" ] && [ "$2" = "docker.service" ]'
        ' && [ "$3" = "docker.socket" ]; then\n'
        f"  echo 0 > {state}\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "restart" ] && [ "$2" = "docker" ]; then\n'
        f"  read -r n < {state}\n"
        "  if [ $n -ge 2 ]; then\n"
        "    echo 'start of the service was attempted too often' >&2\n"
        "    exit 1\n"
        "  fi\n"
        f"  echo $((n + 1)) > {state}\n"
        "  exit 0\n"
        "fi\n"
        "exit 1\n"
    )
    systemctl.chmod(0o755)
    for name, body in (
        ("apt-get", "#!/bin/sh\nexit 0\n"),
        ("nvidia-smi", "#!/bin/sh\nexit 0\n"),
        ("nvidia-ctk", "#!/bin/sh\nexit 0\n"),
        ("docker", "#!/bin/sh\necho '{\"nvidia\":{}}'\n"),
        ("nvidia-container-cli", "#!/bin/sh\nexit 0\n"),
    ):
        stub = tmp_path / name
        stub.write_text(body)
        stub.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}

    # HOST_CA_REFRESH resets the burst counter so its restart succeeds cleanly.
    ca_res = subprocess.run(
        ["sh", "-c", HOST_CA_REFRESH], env=env, capture_output=True, text=True
    )
    assert ca_res.returncode == 0
    assert "host CA refresh was skipped" not in ca_res.stderr

    # With burst back at the limit, GPU_HOST_SETUP also resets before restarting.
    state.write_text("2")
    gpu_script = GPU_HOST_SETUP.replace(
        "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        f"export PATH={tmp_path}:/usr/bin:/bin",
    )
    gpu_res = subprocess.run(
        ["sh", "-c", gpu_script], env=env, capture_output=True, text=True
    )
    assert gpu_res.returncode == 0, gpu_res.stderr


def test_gpu_host_setup_pins_the_toolkit_and_hides_from_batch_substitution() -> None:
    assert "$" not in GPU_HOST_SETUP  # Batch expands `$` before the shell runs
    assert "nvidia-container-toolkit=1.20.0-1" in GPU_HOST_SETUP
    assert GPU_HOST_SETUP.startswith("set -e; export PATH=")
    assert "; nvidia-smi -L;" in GPU_HOST_SETUP
    # Harbor's Docker environment declares GPUs only when dockerd lists `nvidia`.
    assert "nvidia-ctk runtime configure --runtime=docker" in GPU_HOST_SETUP
    assert GPU_HOST_SETUP.rstrip().endswith("nvidia-container-cli info")


def test_gpu_host_setup_exports_a_path_before_nvidia_container_cli() -> None:
    """Batch runs the script with no PATH; nvidia-container-cli needs it exported
    (js-wt09, 2026-10-29: `detection error: environment variable PATH not found`)."""
    import subprocess

    export = next(
        s.strip()
        for s in GPU_HOST_SETUP.split(";")
        if s.strip().startswith("export PATH=")
    )
    assert GPU_HOST_SETUP.index(export) < GPU_HOST_SETUP.index("nvidia-container-cli")
    out = subprocess.run(
        ["env", "-i", "/bin/bash", "-c", f"{export}; printenv PATH"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "/usr/bin" in out and "/usr/sbin" in out


def test_the_toolkit_key_is_pinned_before_apt_trusts_it(tmp_path: Path) -> None:
    """Codex security review (PR 641): a swapped signing key must fail the task,
    so packages are only ever verified against the key GE pinned."""
    import hashlib
    import subprocess

    from ge_core.gcp_batch.client import (
        _TOOLKIT_KEY,
        NVIDIA_TOOLKIT_KEY_SHA256,
        TOOLKIT_KEY_CHECK,
    )

    real = FIXTURES.parent / "nvidia" / "libnvidia-container.gpgkey"
    assert hashlib.sha256(real.read_bytes()).hexdigest() == NVIDIA_TOOLKIT_KEY_SHA256
    # The check sits between the download and the keyring apt reads.
    download = GPU_HOST_SETUP.index("libnvidia-container/gpgkey")
    check = GPU_HOST_SETUP.index(TOOLKIT_KEY_CHECK)
    assert download < check < GPU_HOST_SETUP.index("gpg --dearmor")
    key = tmp_path / "key"
    script = "set -e; " + TOOLKIT_KEY_CHECK.replace(_TOOLKIT_KEY, str(key))
    key.write_bytes(real.read_bytes())
    assert subprocess.run(["sh", "-c", script], capture_output=True).returncode == 0
    key.write_bytes(real.read_bytes() + b"\n-----BEGIN PGP PUBLIC KEY BLOCK-----\n")
    assert subprocess.run(["sh", "-c", script], capture_output=True).returncode != 0


# --- reservations ---------------------------------------------------------------


class _Ops:
    """A Compute long-running operation that finished."""

    def result(self, timeout: float) -> None:
        """Nothing to wait for."""


class _Reservations:
    """Captures the reservation a `GoogleReservationClient` inserts."""

    def __init__(self) -> None:
        self.inserted: Any = None

    def insert(self, *, project: str, zone: str, reservation_resource: Any) -> _Ops:
        """Record the insert."""
        self.inserted = reservation_resource
        return _Ops()

    def aggregated_list(self, *, project: str) -> list[tuple[str, Any]]:
        """Every zone's reservations: just the one inserted."""
        return [("zones/us-east1-b", SimpleNamespace(reservations=[self.inserted]))]


async def test_t4_hold_carries_its_accelerator_and_recovers_with_it() -> None:
    """A crash between reserve and create must not recreate the VM without its GPU."""
    from google.cloud import compute_v1

    client = GoogleReservationClient.__new__(GoogleReservationClient)
    client._project = "proj"
    client._compute = compute_v1
    client._client = _Reservations()  # type: ignore[assignment]
    hold = await client.reserve("r1", zone="us-east1-b", machine_type=T4)
    assert hold is not None and hold.machine_type == T4
    inserted = client._client.inserted  # type: ignore[attr-defined]
    properties = inserted.specific_reservation.instance_properties
    assert properties.machine_type == "n1-standard-4"
    [accelerator] = properties.guest_accelerators
    assert accelerator.accelerator_type == "nvidia-tesla-t4"
    assert accelerator.accelerator_count == 1
    found = await client.find("r1")
    assert found is not None and found.machine_type == T4


def test_a_recovered_g2_hold_keeps_its_plain_shape() -> None:
    """Compute may list a G2 hold's implied L4s; the shape stays `g2-standard-4`."""
    from ge_core.gcp_batch.client import _held_shape

    l4 = SimpleNamespace(accelerator_type="nvidia-l4", accelerator_count=1)
    properties = SimpleNamespace(machine_type=L4, guest_accelerators=[l4])
    assert _held_shape(properties) == L4
    assert gpu_of(_held_shape(properties)) is not None


def test_a_recovered_t4_hold_named_by_url_keeps_its_bare_accelerator() -> None:
    """Review (PR 641): Compute may list a hold's accelerator as a URL."""
    from ge_core.gcp_batch.client import _held_shape

    url = "projects/p/zones/us-east1-b/acceleratorTypes/nvidia-tesla-t4"
    t4 = SimpleNamespace(accelerator_type=url, accelerator_count=1)
    properties = SimpleNamespace(machine_type="n1-standard-4", guest_accelerators=[t4])
    assert _held_shape(properties) == T4


# --- placement: quota and zones ---------------------------------------------------


class _GpuCapacity(CapacityClient):
    """Production-shaped quota rows: one GPU per region, `GPUS_ALL_REGIONS` set."""

    def __init__(self, *, global_gpus: float = 8.0) -> None:
        self.region: dict[str, tuple[float, float]] = {
            "CPUS": (24.0, 0.0),
            "N2_CPUS": (24.0, 0.0),
            "INSTANCES": (24.0, 0.0),
            "SSD_TOTAL_GB": (500.0, 0.0),
            "NVIDIA_T4_GPUS": (1.0, 0.0),
            "NVIDIA_L4_GPUS": (1.0, 0.0),
            "PREEMPTIBLE_NVIDIA_T4_GPUS": (1.0, 0.0),
            "PREEMPTIBLE_NVIDIA_L4_GPUS": (1.0, 0.0),
        }
        self.project = {
            "CPUS_ALL_REGIONS": (128.0, 3.0),
            GLOBAL_GPUS_METRIC: (global_gpus, 0.0),
        }
        #: (zone, shape) pairs the zone does not sell.
        self.not_offered: set[tuple[str, str]] = set()

    async def region_quotas(self, region: str) -> dict[str, tuple[float, float]]:
        """Every region reads the same rows."""
        return dict(self.region)

    async def region_quota(
        self, region: str, metric: str
    ) -> tuple[float, float] | None:
        """One row."""
        return self.region.get(metric)

    async def machine_type_offered(self, zone: str, machine_type: str) -> bool:
        """Offered unless listed."""
        return (zone, machine_type) not in self.not_offered

    async def project_quotas(self) -> dict[str, tuple[float, float]]:
        """The project-wide rows."""
        return dict(self.project)


def _settings() -> Any:
    """The estate's home region with its CPU types, as `.env` configures it."""
    return batch_settings(
        machine_type="n2-standard-4",
        fallback_machine_type="c2d-standard-4",
        zones=["us-east1-b", "us-east1-c", "us-east1-d"],
    )


async def test_gpus_all_regions_at_zero_places_nothing_and_names_the_quota() -> None:
    """Live 2026-10-02: regional T4/L4 rows are 1, the project-wide cap is 0."""
    settings, _ = phase_placement(_settings(), {"gpus": WORLD_GPUS})
    capacity = _GpuCapacity(global_gpus=0.0)
    for shape in (T4, L4):
        assert (
            await eligible_candidates(
                settings, capacity, machine_type=shape, vm_count=1
            )
            == []
        )
    verdict = await binding_metric(settings, capacity, requested_machine_type=None)
    assert verdict.metric == GLOBAL_GPUS_METRIC and verdict.limit == 0.0


async def test_regional_gpu_quota_binds_the_wave() -> None:
    settings, _ = phase_placement(_settings(), {"gpus": WORLD_GPUS})
    capacity = _GpuCapacity()
    [fit] = await eligible_candidates(settings, capacity, machine_type=T4, vm_count=3)
    assert fit.available_vm_count == 1
    assert fit.pacing is not None and fit.pacing.metric == "NVIDIA_T4_GPUS"
    capacity.region["NVIDIA_T4_GPUS"] = (1.0, 1.0)
    assert (
        await eligible_candidates(settings, capacity, machine_type=T4, vm_count=1) == []
    )


async def test_g2_draws_no_cpu_quota_row() -> None:
    """GCP sells G2 on GPU quota alone; an exhausted CPUS row must not block it."""
    settings, _ = phase_placement(_settings(), {"gpus": WORLD_GPUS})
    capacity = _GpuCapacity()
    capacity.region["CPUS"] = (24.0, 24.0)
    [fit] = await eligible_candidates(settings, capacity, machine_type=L4, vm_count=1)
    assert fit.machine_type == L4
    assert (
        await eligible_candidates(settings, capacity, machine_type=T4, vm_count=1) == []
    )


async def test_zones_without_the_accelerator_are_dropped() -> None:
    settings, _ = phase_placement(_settings(), {"gpus": WORLD_GPUS})
    capacity = _GpuCapacity()
    capacity.not_offered = {("us-east1-b", T4), ("us-east1-c", T4)}
    [fit] = await eligible_candidates(settings, capacity, machine_type=T4, vm_count=1)
    assert fit.zones == ["us-east1-d"]


def test_gpu_phase_tries_only_gpu_shapes_never_the_cpu_types() -> None:
    settings, requested = phase_placement(_settings(), {"gpus": WORLD_GPUS})
    assert requested is None
    assert [c.machine_types for c in settings.placements] == [[T4, L4]]
    assert settings.fallback_machine_type is None


def test_a_group_decided_gpu_shape_leads_and_never_sizes_a_cpu_phase() -> None:
    kwargs = {"gpus": WORLD_GPUS, "machine_type": L4}
    settings, _ = phase_placement(_settings(), kwargs)
    assert settings.placements[0].machine_types == [L4, T4]
    cpu, requested = phase_placement(_settings(), kwargs, "grader")
    assert requested is None
    assert cpu.placements[0].machine_types == ["n2-standard-4", "c2d-standard-4"]


@pytest.mark.parametrize(
    ("gpu_type", "family"), [("A100", "highgpu"), ("A100-80GB", "ultragpu")]
)
def test_a_group_decided_a2_host_does_not_size_a_smaller_gpu_grader(
    gpu_type: str, family: str
) -> None:
    """A 2-GPU agent's 24 vCPUs fit no 1-GPU A2, so the grader sizes from the estate
    type and the agent keeps the group's host."""
    host = f"a2-{family}-2g"
    kwargs = {
        "gpus": {
            "agent": {"count": 2, "types": [gpu_type]},
            "grader": {"count": 1, "types": [gpu_type]},
        },
        "machine_type": host,
        "placement_machine_type": host,
    }
    assert phase_shapes(_settings(), kwargs, "agent") == [host]
    assert phase_shapes(_settings(), kwargs, "grader") == [f"a2-{family}-1g"]
    assert gpu_reasons(_settings(), kwargs) == []


def _wide_settings() -> Any:
    """Home us-east1 plus the regions that sell a2-ultragpu, each with its zones."""
    rows = (
        ("us-east1", ["us-east1-b", "us-east1-c", "us-east1-d"], None),
        (
            "us-central1",
            ["us-central1-a", "us-central1-b", "us-central1-c", "us-central1-f"],
            "ge-batch-subnet-us-central1",
        ),
        (
            "us-east4",
            ["us-east4-a", "us-east4-b", "us-east4-c"],
            "ge-batch-subnet-us-east4",
        ),
        (
            "us-east5",
            ["us-east5-a", "us-east5-b", "us-east5-c"],
            "ge-batch-subnet-us-east5",
        ),
    )
    return batch_settings(
        machine_type="n2-standard-4",
        fallback_machine_type="c2d-standard-4",
        placements=[
            PlacementCandidate(
                region=region,
                zones=zones,
                subnetwork=subnetwork,
                machine_types=["n2-standard-4"],
            )
            for region, zones, subnetwork in rows
        ],
    )


def test_a100_region_level_candidate_takes_zones_in_that_region() -> None:
    """A candidate with no zones is region-level. It keeps the A2 zones there."""
    settings = batch_settings(
        machine_type="n2-standard-4",
        fallback_machine_type=None,
        placements=[
            PlacementCandidate(
                region="us-east4",
                zones=[],
                subnetwork="ge-batch-subnet-us-east4",
                machine_types=["n2-standard-4"],
            ),
            PlacementCandidate(
                region="us-east1",
                zones=[],
                machine_types=["n2-standard-4"],
            ),
        ],
    )
    placed, _ = phase_placement(settings, {"gpus": A100_GPUS})
    assert [(c.region, c.zones) for c in placed.placements] == [
        ("us-east4", ["us-east4-c"]),
        ("us-east1", []),
    ]


def test_a100_phase_keeps_only_zones_that_sell_a2_ultragpu() -> None:
    """An A100 phase keeps each index and only zones that sell a2-ultragpu."""
    settings, _ = phase_placement(_wide_settings(), {"gpus": A100_GPUS})
    assert [c.machine_types for c in settings.placements] == [[A100]] * 4
    assert [(c.region, c.zones) for c in settings.placements] == [
        ("us-east1", ["us-east1-b", "us-east1-c", "us-east1-d"]),
        ("us-central1", ["us-central1-a", "us-central1-c"]),
        ("us-east4", ["us-east4-c"]),
        ("us-east5", ["us-east5-a", "us-east5-b"]),
    ]
    home, _ = phase_placement(_settings(), {"gpus": A100_GPUS})
    assert home.machine_type == A100
    assert [c.region for c in home.placements] == ["us-east1"]
    with pytest.raises(PlacementConfigError, match="no configured region"):
        declared_fallback(home, None, 1)


async def test_a100_keeps_a_later_regions_declared_index() -> None:
    """us-east1 stays at 0. The A100 candidate remains index 1, on n2."""
    settings = batch_settings(
        machine_type="e2-standard-4",
        fallback_machine_type=None,
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b", "us-east1-c", "us-east1-d"],
                machine_types=["e2-standard-4"],
            ),
            PlacementCandidate(
                region="us-east4",
                zones=["us-east4-a", "us-east4-b", "us-east4-c"],
                subnetwork="ge-batch-subnet-us-east4",
                machine_types=["n2-standard-4"],
            ),
        ],
    )
    placed, _ = phase_placement(settings, {"gpus": A100_GPUS})
    assert [c.region for c in placed.placements] == ["us-east1", "us-east4"]
    capacity = _GpuCapacity()
    capacity.region["NVIDIA_A100_80GB_GPUS"] = (1.0, 0.0)
    fits = await eligible_candidates(
        placed, capacity, machine_type=A100, vm_count=1, cpu_settings=settings
    )
    assert [(fit.index, fit.region) for fit in fits] == [(1, "us-east4")]
    fallback = declared_fallback(placed, A100, 1)
    assert (fallback.index, fallback.region) == (1, "us-east4")


def test_declared_fallback_uses_a_later_shape_the_region_sells() -> None:
    """us-east1 does not sell A100-80GB. A following L4 still places there."""
    settings = batch_settings(
        machine_type="e2-standard-4",
        fallback_machine_type=None,
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b", "us-east1-c", "us-east1-d"],
                machine_types=["e2-standard-4"],
            )
        ],
    )
    placed, _ = phase_placement(
        settings,
        {"gpus": {"agent": {"count": 1, "types": ["A100-80GB", "L4"]}}},
    )
    chosen = declared_fallback(placed, None, 1)
    assert (chosen.region, chosen.machine_type) == ("us-east1", L4)


async def test_no_capacity_client_skips_a_region_that_does_not_sell_a100() -> None:
    """No capacity client still omits a region that does not sell A100-80GB."""
    settings, _ = phase_placement(_wide_settings(), {"gpus": A100_GPUS})
    runner = GcpBatchRunner.__new__(GcpBatchRunner)
    found = await runner._eligible(
        SimpleNamespace(capacity=None), [A100], settings=settings
    )
    regions = [settings.placements[i].region for i in found[A100]]
    assert "us-east1" not in regions
    assert "us-central1" in regions
    assert "us-east4" in regions


def test_runner_placement_settings_narrow_a100_zones() -> None:
    """The runner drops zones that do not sell A100-80GB and keeps each index."""
    runner = GcpBatchRunner.__new__(GcpBatchRunner)
    runner._settings = _wide_settings()
    typed = SimpleNamespace(gpu_shapes={"agent": [A100]}, phase=BatchPhase.AGENT)
    placed = runner._placement_settings(typed)
    expected, _ = phase_placement(_wide_settings(), {"gpus": A100_GPUS})
    assert [(c.region, c.zones) for c in placed.placements] == [
        (c.region, c.zones) for c in expected.placements
    ]
    assert placed.placements[1].zones == ["us-central1-a", "us-central1-c"]


def test_a100_40gb_phase_keeps_only_zones_that_sell_a2_highgpu() -> None:
    """us-east1-b sells a2-highgpu, so the home region places an A100 itself."""
    gpus = {"agent": {"count": 1, "types": ["A100"]}}
    settings, _ = phase_placement(_wide_settings(), {"gpus": gpus})
    assert [(c.region, c.zones) for c in settings.placements] == [
        ("us-east1", ["us-east1-b"]),
        (
            "us-central1",
            ["us-central1-a", "us-central1-b", "us-central1-c", "us-central1-f"],
        ),
        ("us-east4", ["us-east4-a", "us-east4-b", "us-east4-c"]),
        ("us-east5", ["us-east5-a", "us-east5-b", "us-east5-c"]),
    ]
    chosen = declared_fallback(settings, None, 1)
    assert (chosen.region, chosen.machine_type) == ("us-east1", A100_40GB)


def test_a100_then_l4_keeps_every_zone() -> None:
    """L4 is unrestricted, so an A100-then-L4 phase keeps every zone."""
    before = _wide_settings()
    settings, _ = phase_placement(
        before,
        {"gpus": {"agent": {"count": 1, "types": ["A100-80GB", "L4"]}}},
    )
    assert [(c.region, c.zones) for c in settings.placements] == [
        (c.region, c.zones) for c in before.placements
    ]


def test_t4_and_l4_phases_keep_every_zone() -> None:
    """T4 and L4 are unrestricted, so a phase keeps every configured zone."""
    before = _wide_settings()
    settings, _ = phase_placement(before, {"gpus": WORLD_GPUS})
    assert [(c.region, c.zones) for c in settings.placements] == [
        (c.region, c.zones) for c in before.placements
    ]
    assert [c.machine_types for c in settings.placements] == [[T4, L4]] * 4


async def test_a100_places_on_its_gpu_quota_not_cpus() -> None:
    """An exhausted CPUS row does not block A2. The A100-80GB row does."""
    settings, _ = phase_placement(_wide_settings(), {"gpus": A100_GPUS})
    capacity = _GpuCapacity()
    capacity.region["CPUS"] = (24.0, 24.0)
    capacity.region["NVIDIA_A100_80GB_GPUS"] = (1.0, 0.0)
    fits = await eligible_candidates(settings, capacity, machine_type=A100, vm_count=3)
    assert [fit.region for fit in fits] == ["us-central1", "us-east4", "us-east5"]
    assert fits[0].zones == ["us-central1-a", "us-central1-c"]
    assert all(fit.available_vm_count == 1 for fit in fits)
    assert all(
        fit.pacing is not None and fit.pacing.metric == "NVIDIA_A100_80GB_GPUS"
        for fit in fits
    )
    capacity.region["NVIDIA_A100_80GB_GPUS"] = (0.0, 0.0)
    assert (
        await eligible_candidates(settings, capacity, machine_type=A100, vm_count=1)
        == []
    )


async def test_an_8_gpu_a100_takes_8_of_its_region_row_and_the_project_cap() -> None:
    """`a2-highgpu-8g` counts as 8 GPUs on both quota rows, never 1."""
    gpus = {"agent": {"count": 8, "types": ["A100"]}}
    settings, _ = phase_placement(_wide_settings(), {"gpus": gpus})
    capacity = _GpuCapacity(global_gpus=8.0)
    capacity.region["NVIDIA_A100_GPUS"] = (8.0, 0.0)
    shape = "a2-highgpu-8g"
    fits = await eligible_candidates(settings, capacity, machine_type=shape, vm_count=2)
    assert [fit.region for fit in fits] == ["us-east1", "us-central1"]
    assert all(fit.available_vm_count == 1 for fit in fits)
    capacity.region["NVIDIA_A100_GPUS"] = (8.0, 1.0)
    assert (
        await eligible_candidates(settings, capacity, machine_type=shape, vm_count=1)
        == []
    )
    capacity.region["NVIDIA_A100_GPUS"] = (8.0, 0.0)
    capacity.project[GLOBAL_GPUS_METRIC] = (8.0, 1.0)
    assert (
        await eligible_candidates(settings, capacity, machine_type=shape, vm_count=1)
        == []
    )


async def test_a_16_gpu_a100_places_only_where_a2_megagpu_16g_sells() -> None:
    """16 A100s skip us-east1-b (a2-highgpu only) and a listed us-central1-d that
    sells neither, then take 16 of the us-central1 region row and the project row."""
    gpus = {"agent": {"count": 16, "types": ["A100"]}}
    wide = _wide_settings()
    listed = [
        c.model_copy(update={"zones": [*c.zones, "us-central1-d"]})
        if c.region == "us-central1"
        else c
        for c in wide.placements
    ]
    settings, _ = phase_placement(
        wide.model_copy(update={"placements": listed}), {"gpus": gpus}
    )
    shape = "a2-megagpu-16g"
    chosen = declared_fallback(settings, None, 1)
    assert (chosen.region, chosen.machine_type) == ("us-central1", shape)
    assert chosen.zones == [
        "us-central1-a",
        "us-central1-b",
        "us-central1-c",
        "us-central1-f",
    ]
    capacity = _GpuCapacity(global_gpus=32.0)
    capacity.region["NVIDIA_A100_GPUS"] = (16.0, 0.0)
    fits = await eligible_candidates(settings, capacity, machine_type=shape, vm_count=2)
    assert [(fit.region, fit.available_vm_count) for fit in fits] == [
        ("us-central1", 1)
    ]
    capacity.region["NVIDIA_A100_GPUS"] = (16.0, 1.0)
    assert (
        await eligible_candidates(settings, capacity, machine_type=shape, vm_count=1)
        == []
    )
    capacity.region["NVIDIA_A100_GPUS"] = (16.0, 0.0)
    capacity.project[GLOBAL_GPUS_METRIC] = (32.0, 17.0)
    assert (
        await eligible_candidates(settings, capacity, machine_type=shape, vm_count=1)
        == []
    )


def test_cpu_jobs_place_exactly_as_before() -> None:
    settings = _settings()
    assert phase_placement(settings, {}) == (settings, None)
    assert phase_placement(settings, {"machine_type": "n2-standard-8"}) == (
        settings,
        "n2-standard-8",
    )


def test_unplaceable_gpus_are_refused_at_submit() -> None:
    kwargs = {"gpus": {"agent": {"count": 1, "types": ["H100"]}}}
    with pytest.raises(PlacementConfigError, match="H100"):
        phase_placement(_settings(), kwargs)
    reasons = preflight_reasons(
        _settings(),
        task_cas=None,
        environment_kwargs={"project_id": "proj", "region": REGION, **kwargs},
    )
    assert any("agent phase GPUs" in r and "H100" in r for r in reasons)


# --- the runner, end to end -------------------------------------------------------


def _gpu_harness(tmp_path: Path, available: set[tuple[str, str]]) -> Harness:
    """Reserve-first in us-east1, as production runs it."""
    h = Harness(
        tmp_path,
        settings=batch_settings(
            reserve_first=True,
            machine_type="n2-standard-4",
            fallback_machine_type="c2d-standard-4",
            zones=["us-east1-b", "us-east1-c"],
        ),
    )
    h.reservations = FakeReservations(available)  # type: ignore[attr-defined]
    h.batch.reservations = h.reservations  # type: ignore[attr-defined]
    return h


def _typed(handle: Any) -> GcpBatchHandle:
    """The typed handle behind a `RunHandle`."""
    return GcpBatchHandle.model_validate_json(handle.external_ref)


async def test_gpu_job_launches_on_the_first_declared_type(tmp_path: Path) -> None:
    h = _gpu_harness(tmp_path, {("us-east1-b", T4), ("us-east1-b", L4)})
    handle = await h.launch(h.spec(gpus=WORLD_GPUS))
    [request] = h.batch.requests
    assert request.machine_type == T4 and request.zone == "us-east1-b"
    typed = _typed(handle)
    assert typed.gpu_shapes == {"agent": [T4, L4]}
    assert typed.machine_type == "n2-standard-4"  # the CPU grader's type


async def test_t4_stocked_out_falls_to_l4_never_to_a_cpu_type(tmp_path: Path) -> None:
    h = _gpu_harness(
        tmp_path,
        {("us-east1-b", L4), ("us-east1-b", "n2-standard-4")},
    )
    await h.launch(h.spec(gpus=WORLD_GPUS))
    [request] = h.batch.requests
    assert request.machine_type == L4
    tried = {shape for _, _, shape in h.reservations.attempts}  # type: ignore[attr-defined]
    assert tried <= {T4, L4}


async def test_no_gpu_capacity_fails_promptly_naming_the_gpus(tmp_path: Path) -> None:
    h = _gpu_harness(tmp_path, {("us-east1-b", "n2-standard-4")})
    assert h.capacity is not None
    h.capacity.project = {GLOBAL_GPUS_METRIC: (0.0, 0.0)}
    handle = await h.launch(h.spec(gpus=WORLD_GPUS))
    assert h.batch.requests == []
    assert handle.status is RunStatus.FAILED
    assert handle.error is not None
    assert GLOBAL_GPUS_METRIC in handle.error
    assert "T4/L4 GPUs in the allowed zones" in handle.error


async def test_a_recovered_hold_without_its_gpu_is_refused(tmp_path: Path) -> None:
    """Fail closed: a GPU phase never creates a Batch job on a CPU shape."""
    h = _gpu_harness(tmp_path, set())
    spec = h.spec(gpus=WORLD_GPUS)
    handle = await h.runner.submit(spec)
    from ge_core.adapters.gcp_batch_runner import _reservation_name

    name = _reservation_name(spec.job_id, BatchPhase.AGENT, 0)
    h.reservations.held[name] = ("us-east1-b", "n1-standard-4")  # type: ignore[attr-defined]
    handle = await h.runner.status(handle)
    assert h.batch.requests == []
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "gpu_shape_mismatch"
    assert name in h.reservations.released  # type: ignore[attr-defined]


async def test_unplaceable_gpus_never_reach_batch(tmp_path: Path) -> None:
    h = _gpu_harness(tmp_path, {("us-east1-b", T4)})
    with pytest.raises(GcpBatchRefused, match="H100"):
        await h.runner.submit(h.spec(gpus={"agent": {"count": 1, "types": ["H100"]}}))
    assert h.batch.requests == []


async def test_cpu_job_handle_is_unchanged(tmp_path: Path) -> None:
    h = _gpu_harness(tmp_path, {("us-east1-b", "n2-standard-4")})
    handle = await h.launch(h.spec())
    [request] = h.batch.requests
    assert request.machine_type == "n2-standard-4"
    assert _typed(handle).gpu_shapes == {}


def test_request_round_trips_through_the_job_row_shape() -> None:
    """Admission dumps each request as JSON; the runner parses the same shape."""
    dumped = {
        phase: request.model_dump(mode="json")
        for phase, request in task_gpu_requests(TASK_TOML).items()
    }
    assert dumped == WORLD_GPUS
