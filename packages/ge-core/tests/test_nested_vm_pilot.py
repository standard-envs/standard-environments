"""The VMX compatibility pilot runs independently of normal Batch scheduling."""

import hashlib
import subprocess
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from google.api_core.exceptions import InvalidArgument

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.gcp_batch import nested_vm_pilot as pilot
from ge_core.gcp_batch.client import BatchJobRequest, BatchJobView, GoogleBatchClient

TRIAL = UUID("adde3303-2027-42c8-a427-41be78b86379")
IMAGE = "registry.example.org/pilot@sha256:" + "a" * 64
BOOT = "projects/pilot/global/images/batch-vmx-1"
NETWORK = "global/networks/test"
SUBNET = "regions/us-central1/subnetworks/pilot"


BASE = hashlib.sha256(b"base").hexdigest()
ARGS = [
    "--project",
    "pilot",
    "--region",
    "us-central1",
    "--boot-image",
    "batch-vmx-1",
    "--runner",
    IMAGE,
    "--base-sha256",
    BASE,
    "--cas",
    "pilot-cas",
    "--network",
    NETWORK,
    "--subnetwork",
    SUBNET,
    "--deadline",
    "300",
    "--service-account",
    "probe@pilot.iam.gserviceaccount.com",
]


def request(grade: bool) -> BatchJobRequest:
    """Build the operator's requests for one trial."""
    return pilot.request(pilot.parse(ARGS), TRIAL, grade)


def test_isolated_batch_jobs() -> None:
    """Only the probe gets KVM and neither phase gets host mounts or public IP."""
    client = GoogleBatchClient.__new__(GoogleBatchClient)
    probe = request(False)
    grader = request(True)
    for req in (probe, grader):
        job = client._build(req)
        allocation = job.allocation_policy
        policy = allocation.instances[0].policy
        assert policy.machine_type == "n2-standard-4"
        assert policy.boot_disk.image == BOOT
        assert policy.boot_disk.type_ == "pd-balanced"
        assert policy.boot_disk.size_gb == 50
        (nic,) = allocation.network.network_interfaces
        assert (nic.network, nic.subnetwork) == (NETWORK, SUBNET)
        assert nic.no_external_ip_address
        (group,) = job.task_groups
        assert group.task_count == 1
        assert group.task_spec.max_run_duration == timedelta(seconds=300)
        runner = group.task_spec.runnables[-1].container
        assert not runner.volumes
        assert runner.image_uri == IMAGE
        assert "--privileged" not in runner.options
        assert ("/dev/kvm" in runner.options) == (req is probe)
    assert probe.job_id != grader.job_id
    assert probe.plain_env["PILOT_STAGE"] == "probe"
    assert grader.plain_env["PILOT_STAGE"] == "grade"
    assert (
        grader.plain_env["PILOT_TRIAL"] == probe.plain_env["PILOT_TRIAL"] == TRIAL.hex
    )
    assert probe.plain_env["PILOT_BASE"] == BASE
    assert "PILOT_BASE" not in grader.plain_env


@pytest.mark.parametrize(
    "shape",
    [
        "e2-medium",
        "t2a-standard-4",
        "n2d-standard-4",
        "n2-standard-1",
        "n2-highcpu-3",
        "n2-highmem-1000",
        "n2-standard-4+nvidia-tesla-t4:1",
    ],
)
def test_refuse_non_pilot_shapes(shape: str) -> None:
    """Reject unsupported shapes before preview or submission."""
    with pytest.raises(ValueError, match="N2"):
        pilot.request(pilot.parse([*ARGS, "--machine", shape]), TRIAL, False)


async def test_license_and_predecessor() -> None:
    """An unlicensed image or a failed probe cannot start a grader."""
    client = AsyncMock(spec=GoogleBatchClient)
    args = pilot.parse(ARGS)
    images = Mock()
    images.get.return_value.licenses = ["projects/other/global/licenses/enable-vmx"]
    with pytest.raises(ValueError, match="enable-vmx"):
        await pilot.submit(args, TRIAL, False, client, images)
    images.get.return_value.licenses = [
        "https://www.googleapis.com/compute/v1/projects/vm-options/global/licenses/enable-vmx"
    ]
    client.get_job.return_value = BatchJobView(request(False).job_id, "uid", "FAILED")
    with pytest.raises(RuntimeError, match="FAILED"):
        await pilot.submit(args, TRIAL, True, client, images)
    client.get_job.return_value = BatchJobView(
        request(False).job_id, "uid", "SUCCEEDED"
    )
    client.create_job.side_effect = InvalidArgument("Batch rejected device policy")
    with pytest.raises(RuntimeError, match="Batch rejected device policy"):
        await pilot.submit(args, TRIAL, True, client, images)


@pytest.mark.parametrize("device_gid", [0, 108])
def test_unprivileged_kvm_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device_gid: int
) -> None:
    """QEMU opens only the disposable overlay with KVM and no emulated NIC."""
    base = tmp_path / "root.raw"
    base.write_bytes(b"base")
    base.chmod(0o444)
    monkeypatch.setattr(pilot, "BASE", base)
    monkeypatch.setattr(pilot, "KVM", tmp_path / "absent")
    with pytest.raises(RuntimeError, match="/dev/kvm"):
        pilot.boot(TRIAL, BASE)
    device = Mock(spec=Path)
    device.is_char_device.return_value = True
    device.stat.return_value.st_gid = device_gid
    monkeypatch.setattr(pilot, "KVM", device)
    with pytest.raises(ValueError, match="base"):
        pilot.boot(TRIAL, "0" * 64)
    monkeypatch.setattr(pilot.os, "chown", Mock())
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=b"console"))
    monkeypatch.setattr(pilot.subprocess, "run", run)
    assert pilot.boot(TRIAL, BASE) == b"console"
    create, launch = run.call_args_list
    for command in (create, launch):
        assert command.kwargs["user"] != 0
        assert command.kwargs["group"] == device_gid
        assert command.kwargs["extra_groups"] == []
        assert command.kwargs["env"] == {}
        assert command.kwargs["check"]
    assert create.args[0][1:-1] == [
        "create",
        "-f",
        "qcow2",
        "-F",
        "raw",
        "-b",
        str(base),
    ]
    overlay = create.args[0][-1]
    args = launch.args[0]
    assert args[args.index("-drive") + 1] == f"file={overlay},if=virtio,format=qcow2"
    assert str(base) not in args and not Path(overlay).parent.exists()
    assert args[args.index("-accel") + 1] == "kvm"
    assert args[args.index("-nic") + 1] == "none"
    assert args[args.index("-monitor") + 1] == "none"
    assert "-nodefaults" in args
    assert not {"-net", "-netdev", "-virtfs", "-fsdev", "-vnc"}.intersection(args)
    assert TRIAL.hex in args[args.index("-append") + 1]


@pytest.mark.parametrize(
    "fault",
    [
        "",
        "extra-nic",
        "no-lo",
        "no-local-route",
        "169.254.169.254",
        "10.0.2.2",
        "1.1.1.1",
        "bad-read",
    ],
)
def test_guest_isolation_proof(tmp_path: Path, fault: str) -> None:
    """Guest init checks routes, interfaces and trial readback before proof."""
    net = tmp_path / "sys/class/net"
    net.mkdir(parents=True)
    if fault != "no-lo":
        (net / "lo").mkdir()
    if fault in {"extra-nic", "no-lo"}:
        (net / "eth0").mkdir()

    init = Path(__file__).resolve().parents[3] / "scripts/nested-vm-init.sh"
    guest = init.read_text().replace("/bin/busybox", "busybox")
    guest = guest.replace("/sys", "./sys").replace("/trial", "./trial")
    applets = """
busybox() {
    case "$*" in
        "mount "*|"ip link "*|"ip addr "*|"poweroff -f") return 0 ;;
        "ip route get 127.0.0.1") [ "$FAULT" != no-local-route ] ;;
        "ip route get "*) [ "$4" = "$FAULT" ] ;;
        "cat "*) if [ "$FAULT" = bad-read ]; then echo stale; else cat "$2"; fi ;;
        *) exit 2 ;;
    esac
}
"""
    result = subprocess.run(
        ["sh", "-c", applets + guest, "init", TRIAL.hex],
        cwd=tmp_path,
        env={"FAULT": fault},
        capture_output=True,
        text=True,
        timeout=1,
    )
    if fault:
        assert result.returncode == 1, result
        assert "isolation.txt" not in result.stdout
    else:
        assert result.returncode == 0, result
        assert (tmp_path / "trial").read_text() == f"{TRIAL.hex}\n"
        assert result.stdout.splitlines() == [
            f"isolation.txt {TRIAL.hex} loopback-only overlay-ok"
        ]


async def test_declared_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the exact trial's isolation record survives a CAS round trip."""
    payload = f"isolation.txt {TRIAL.hex} loopback-only overlay-ok".encode()
    store = LocalFileStorage(tmp_path)
    console = Mock(return_value=b"boot log\r\n" + payload + b"\r\n")
    monkeypatch.setattr(pilot, "boot", console)
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    assert await pilot.phase(store, TRIAL, "probe", BASE) == digest
    assert await store.get_bytes(digest) == payload
    console.return_value = b"boot failed"
    assert await pilot.phase(LocalFileStorage(tmp_path), TRIAL, "grade", "") == digest
    with pytest.raises(FileNotFoundError):
        await pilot.phase(store, uuid4(), "grade", "")
    with pytest.raises(RuntimeError, match="isolation"):
        await pilot.phase(store, uuid4(), "probe", BASE)
    for corrupt in (b"wrong trial", payload + b"!"):
        store._path_for(digest).write_bytes(corrupt)
        with pytest.raises(RuntimeError, match="artifact"):
            await pilot.phase(store, TRIAL, "grade", "")
